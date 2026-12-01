import json
import logging
import shlex
from enum import StrEnum
from pathlib import Path
from typing import Any

from fastapi import HTTPException
from frikanalen_django_api_client.models import RoleEnum
from pydantic import BaseModel, Field, ValidationError, model_validator

from app.api.hooks.schema.request import HookRequest
from app.media.ffprobe_schema import FfprobeOutput
from app.runner import Task

logger = logging.getLogger(__name__)


class UploadKind(StrEnum):
    VIDEO = "video"
    PROGRAM_IMAGE = "program_image"


class UploadMetaData(BaseModel):
    video_id: str = Field(..., alias="videoID")
    orig_file_name: str = Field(..., alias="origFileName")
    # Sent by clients from before uploads were authorized by the uploader's
    # own credentials. Accepted so they keep working, and otherwise ignored.
    upload_token: str | None = Field(None, alias="uploadToken")
    upload_kind: UploadKind = Field(UploadKind.VIDEO, alias="uploadKind")
    # RoleEnum comes from the generated client: the roles django-api will
    # accept are the roles worth accepting an upload for, so an unknown one
    # is refused at the hook rather than after the file has been stored.
    image_role: RoleEnum | None = Field(None, alias="imageRole")

    @model_validator(mode="after")
    def image_upload_has_a_role(self):
        if not self.video_id.isdigit():
            raise ValueError("videoID must be numeric")
        if self.upload_kind == UploadKind.PROGRAM_IMAGE and self.image_role is None:
            raise ValueError("imageRole is required for a programme image")
        if self.upload_kind == UploadKind.VIDEO and self.image_role is not None:
            raise ValueError("imageRole is only valid for a programme image")
        return self


def get_upload_metadata(hook: HookRequest) -> UploadMetaData:
    try:
        return UploadMetaData(**hook.event.upload.meta_data.model_dump())
    except ValidationError as e:
        errors = e.errors(include_context=False)
        logger.error("Metadata validation error: %s", errors)
        raise HTTPException(status_code=422, detail=errors) from e
    except AttributeError as e:
        logger.error("Metadata validation error: %s", e)
        raise HTTPException(status_code=422, detail="Missing required fields") from e


class MetadataExtractor:
    """Class to handle metadata extraction and compliance checking."""

    async def _run_ffprobe(self, filepath: Path) -> str:
        stdout, _ = await Task(
            f"ffprobe -v quiet -show_format -show_streams -of json {shlex.quote(str(filepath))}",
        ).execute()
        return stdout

    async def do_probe(self, filepath: Path) -> FfprobeOutput:
        metadata, _ = await self.probe_with_report(filepath)
        return metadata

    async def probe_with_report(self, filepath: Path) -> tuple[FfprobeOutput, dict[str, Any]]:
        """The parsed probe, and ffprobe's own report exactly as it printed it.

        Both, because they serve different readers. The model is what ingest
        reasons with, and it keeps only the fields it declares. The report is
        what django-api records as the video's media metadata, and that has
        to be everything ffprobe said -- colour, side data, tags -- or a
        question nobody has thought of yet means probing the archive again.
        """
        logger.info("Probing file: %s", filepath)
        if not filepath.exists():
            raise FileNotFoundError(f"File {filepath} does not exist")
        data = await self._run_ffprobe(filepath)
        logger.debug("Validating ffprobe output against JSON Schema: %s", data)
        return FfprobeOutput.model_validate_json(data), json.loads(data)

    async def assert_compliance(self, upload_file: Path) -> FfprobeOutput:
        """Refuse an upload that does not meet the rules a member is told about.

        These are raised, not asserted: `python -O` deletes an `assert`, and a
        gate that a runtime flag can remove is the wrong shape for the only
        thing standing between an unusable file and the archive. The messages
        are load-bearing -- they reach the uploader as the detail of a
        NOT_COMPLIANT report -- so they are unchanged.
        """
        metadata = await self.do_probe(upload_file)
        if metadata.format.nb_streams <= 0:
            raise ComplianceError("File has no streams")
        if metadata.format.duration is None:
            raise ComplianceError("File metadata does not contain duration")
        if float(metadata.format.duration) <= 5:
            raise ComplianceError("File duration must be greater than 5 seconds")
        assert_has_picture(metadata)
        return metadata


#: Shown to the uploader as the NOT_COMPLIANT detail, like the rules above.
NO_PICTURE = "File has no video stream; audio-only files are not accepted"


def has_moving_picture(metadata: FfprobeOutput) -> bool:
    """Whether the file carries video, not just a picture riding along.

    An mp3 or m4a with cover art probes as a `video` stream too -- a single
    PNG or JPEG flagged `attached_pic` -- so codec_type alone would wave a
    podcast through, and the ladder would then fail on it much later.
    """
    for stream in metadata.streams or []:
        if stream.codec_type != "video":
            continue
        if stream.disposition is not None and stream.disposition.attached_pic:
            continue
        return True
    return False


def assert_has_picture(metadata: FfprobeOutput) -> None:
    """Refuse a source with nothing to put on air: Frikanalen is television."""
    if not has_moving_picture(metadata):
        raise ComplianceError(NO_PICTURE)


class ComplianceError(Exception):
    """Custom exception for compliance errors."""

    pass
