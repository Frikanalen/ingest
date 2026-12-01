"""Carrying out a plan.

The plan says what; this says how. Kept apart from the chores because deciding
and doing have very different testability: one is arithmetic over observed
state, the other moves gigabytes between hosts.

The source file is fetched once, for any plan holding an action that says it
needs one, and read from the archive rather than from anything the plan carried
-- so a directory this same plan has already swapped out is reflected. A plan
with no actions fetches nothing, which matters because that is exactly the case
where there may be no original to fetch; so does a plan made only of actions
about media the archive already holds, which is what keeps retiring a preview
from costing a transfer the size of the video.
"""

from dataclasses import replace
from logging import getLogger
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory

from frikanalen_django_api_client.models import VideoFileVariantEnum

from app.api.hooks.metadata import MetadataExtractor, assert_has_picture
from app.archive_store import ArchiveSession
from app.converge.actions import Action, ProduceFormat, RefreshMetadata, RetirePreview, WriteHlsPlaylists
from app.converge.chores import ORIGINAL_DIR, Plan
from app.django_client.service import DjangoApiService
from app.formats import DASH_PREVIEW, HLS
from app.media import hls
from app.media.comand_template import DEFAULT_ENCODER, Encoder
from app.media.produce import FormatProducer, SourceMedia
from app.media.segmentation import segmentation_for
from app.runner import ProgressCallback
from app.util.file_name_utils import derived_file_location

logger = getLogger(__name__)

#: The frame rate field is thousandths of a frame per second, so 25fps is
#: 25000 and 59.94 is 59940.
FRAME_RATE_SCALE = 1000


def _needs_loudness(actions) -> bool:
    """Whether anything in the plan reads the source's loudness.

    A refresh that asks for it, because django-api has none; or a format,
    because the ladder's two-pass loudnorm needs the full measurement (range,
    threshold, offset), of which django-api keeps only integrated and true
    peak. A thumbnail needs neither, but telling the formats apart here would
    duplicate what the templates know, and a format is a full decode anyway.
    """
    return any(
        isinstance(action, ProduceFormat) or (isinstance(action, RefreshMetadata) and "loudness" in action.fields)
        for action in actions
    )


class SourceUnavailable(RuntimeError):
    """The plan needs the original and the archive does not have exactly one."""


class Applier:
    """Executes a plan for one video against the archive and django-api."""

    def __init__(
        self,
        archive: ArchiveSession,
        django_api: DjangoApiService,
        work_dir: Path | None = None,
        encoder: Encoder = DEFAULT_ENCODER,
    ):
        self.archive = archive
        self.django_api = django_api
        self.work_dir = work_dir
        self.producer = FormatProducer(archive, django_api, encoder)

    async def apply(
        self,
        plan: Plan,
        on_progress: ProgressCallback | None = None,
        source: SourceMedia | None = None,
    ) -> None:
        """Carry out `plan`, fetching the original only if something needs it.

        `source` is for the caller that already has the original locally: an
        upload still sitting where tusd left it, probed and measured on the way
        in. Passing it is what keeps that path from pulling back off the
        archive the gigabytes it has just finished putting there -- and from
        measuring the same file's loudness twice.
        """
        with TemporaryDirectory(dir=self.work_dir, prefix=f"apply-{plan.video_id}-") as scratch:
            # Once, up front, for any plan that has an action needing it. Most
            # do -- they derive something from the source file -- but not all:
            # retiring a preview is about media the archive already holds, and
            # a plan that is only that must not pull down an original nothing
            # will read. A plan with no actions fetches nothing either, which
            # is the case where there may well be no original to fetch.
            if source is None and any(action.needs_source for action in plan.actions):
                source = await self._fetch_source(
                    plan.video_id,
                    Path(scratch),
                    measure=_needs_loudness(plan.actions),
                    require_picture=any(isinstance(action, ProduceFormat) for action in plan.actions),
                )

            for action in plan.actions:
                logger.info("video %s: %s", plan.video_id, action.describe())
                await self._apply(action, plan.video_id, source, Path(scratch), on_progress)

    async def _fetch_source(
        self, video_id: str, scratch: Path, measure: bool = True, require_picture: bool = False
    ) -> SourceMedia:
        """Bring the original down and learn everything the formats need from it.

        Read from the archive rather than from anything the plan carried, so
        that a rename earlier in the same plan is already reflected. One fetch
        serves the probe, the loudness measurement and every format.

        `measure` says whether anything in the plan will read the loudness.
        It is a decode of the whole audio track, so a plan that only records
        what a probe says -- the bulk of a metadata refill -- skips it.
        """
        from app.media.loudness.measure import measure_loudness

        original_dir = PurePosixPath(video_id) / ORIGINAL_DIR
        files = [entry for entry in await self.archive.list_dir(original_dir) if not entry.is_dir]

        if len(files) != 1:
            raise SourceUnavailable(f"{original_dir} holds {len(files)} files, expected exactly one")

        local = scratch / files[0].name
        await self.archive.get(files[0].path, local)

        metadata, report = await MetadataExtractor().probe_with_report(local)
        # The same rule an upload is held to, for a plan that would build
        # formats from this file. Archived originals predate the rule, and an
        # audio-only one would otherwise get as far as the thumbnail or ladder
        # encoder and fail there as a transcode error -- which reads as
        # something to retry rather than something to refuse. A metadata-only
        # plan still records what such a file is.
        if require_picture:
            assert_has_picture(metadata)
        source = SourceMedia.probed(video_id, local, metadata, probe_report=report)
        if measure and source.has_audio:
            source = replace(source, loudness=await measure_loudness(local))
        return source

    async def _apply(
        self,
        action: Action,
        video_id: str,
        source: SourceMedia | None,
        scratch: Path,
        on_progress: ProgressCallback | None,
    ) -> None:
        match action:
            case ProduceFormat(
                file_format=file_format, replacing=replacing, drives_progress=drives_progress, row_id=row_id
            ):
                assert source is not None, "produce needs the original"
                if replacing is not None:
                    # Swapped, not overwritten: a new revision can emit a
                    # different set of files, and the old ones would otherwise
                    # sit beside the new output forever.
                    await self.archive.trash(replacing)
                await self.producer.produce(
                    source,
                    file_format,
                    scratch,
                    on_progress=on_progress if drives_progress else None,
                    row_id=row_id,
                )

            case RefreshMetadata(fields=fields, original_file_id=file_id):
                assert source is not None, "refreshing metadata needs the original"
                await self._refresh(fields, video_id, file_id, source)

            case RetirePreview(directory=directory):
                await self._retire_preview(video_id, directory)

            case WriteHlsPlaylists():
                await self._write_hls(action, scratch)

            case _:
                raise NotImplementedError(f"no way to apply {action!r}")

    async def _write_hls(self, action: WriteHlsPlaylists, scratch: Path) -> None:
        """Translate the archived ladder manifest into playlists, publish them, register them.

        Read from the archive rather than from anything the plan carried, so a
        ladder this same plan has just rebuilt is the one translated.
        """
        video_id = action.video_id
        dash_dir = PurePosixPath(video_id) / str(VideoFileVariantEnum.DASH)
        manifests = [
            entry for entry in await self.archive.list_dir(dash_dir) if not entry.is_dir and entry.name.endswith(".mpd")
        ]
        if len(manifests) != 1:
            raise hls.UnsupportedManifest(f"{dash_dir} holds {len(manifests)} manifests, expected exactly one")

        work = scratch / str(HLS)
        work.mkdir()
        local_manifest = scratch / manifests[0].name
        await self.archive.get(manifests[0].path, local_manifest)
        playlists = hls.playlists_from_manifest(local_manifest.read_text())

        for name, text in playlists.items():
            (work / name).write_text(text)

        if action.replacing is not None:
            await self.archive.trash(action.replacing)

        # Master last, as a manifest is published last: until it lands there is
        # nothing a player could be handed that names a playlist still missing.
        for name in sorted(playlists, key=lambda name: name == hls.MASTER_PLAYLIST):
            await self.archive.put(work / name, derived_file_location(video_id, str(HLS), work / name))

        destination = derived_file_location(video_id, str(HLS), work / hls.MASTER_PLAYLIST)
        if action.row_id is not None:
            await self.django_api.update_video_file(
                action.row_id, filename=str(destination), profile_revision=action.to_revision
            )
        else:
            await self.django_api.create_video_file(
                filename=str(destination),
                file_format=HLS,
                video_id=video_id,
                profile_revision=action.to_revision,
            )

    async def _retire_preview(self, video_id: str, directory: PurePosixPath) -> None:
        """Destroy the preview, then drop the rows that named it.

        Archive first, matching every other removal in this codebase: reversed,
        a failure between the two would destroy the record of media it then
        failed to remove. This way a run interrupted anywhere in here is
        finished by the retry -- the delete is idempotent on the far side, and
        the rows are read back rather than carried in the plan, because the
        preview may have been registered by this same plan minutes ago and its
        id could not have been known when the plan was made.
        """
        deleted = await self.archive.delete_variant(DASH_PREVIEW, video_id)
        logger.info(
            "video %s: %s",
            video_id,
            f"removed {directory}" if deleted else f"{directory} was already gone",
        )

        registered = await self.django_api.get_files_for_video(video_id)
        for row in registered.results or []:
            if row.variant == DASH_PREVIEW:
                logger.info("Unregistering videofile %s: the preview it names has been retired", row.id)
                await self.django_api.delete_video_file(row.id)

    async def _refresh(self, fields: tuple[str, ...], video_id: str, file_id: int, source: SourceMedia) -> None:
        if "duration" in fields:
            await self.django_api.set_video_duration(video_id, source.metadata.format.duration)

        if "framerate" in fields:
            rate = segmentation_for(source.metadata).frame_rate
            await self.django_api.set_video_framerate(video_id, round(rate * FRAME_RATE_SCALE))

        if "media" in fields:
            if source.probe_report is None:
                # Only a caller that handed in a source it probed itself gets
                # here, and recording the parsed model instead would record
                # less than ffprobe said under a version that promises all of
                # it. Leaving the column empty means the next pass asks again.
                logger.warning("video %s: no ffprobe report to hand; media metadata left unrecorded", video_id)
            else:
                await self.django_api.set_media_metadata(video_id, source.probe_report)

        if "loudness" in fields:
            if source.loudness is None:
                # Nothing to write: the track is silent, or loudnorm reported a
                # figure that is not finite. Said out loud because the column is
                # left exactly as it was found, and NULL there cannot be told
                # apart from never having measured at all -- which is why
                # refresh_metadata will not ask for the original again on that
                # basis alone. Without this line the whole round trip -- fetch,
                # probe, decode -- looks like it succeeded.
                logger.warning(
                    "video %s: the original has no measurable loudness; leaving it unrecorded",
                    video_id,
                )
            else:
                await self.django_api.set_video_file_loudness(file_id, source.loudness)
