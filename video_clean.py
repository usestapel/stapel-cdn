"""A video without what it says about its author: the stored original is the
upload's first picture and sound tracks, copied packet by packet into a new
container by ffmpeg.

Gone with the old container: coordinates and every other tag, XMP, chapters,
subtitle, data and timecode tracks, and in H.264 the SEI messages. Kept: the
packets, rotation and colour. Not reached: SEI of other codecs, and what is seen
or heard in the video.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import shutil
import subprocess
import tempfile

from .conf import cdn_settings

logger = logging.getLogger(__name__)

#: ffmpeg's container by extension; any other one is written as Matroska's or
#: MP4's relative by ffmpeg's own choice.
MUXERS = {
    ".mp4": "mp4", ".m4v": "mp4", ".mov": "mov", ".webm": "webm", ".mkv": "matroska",
    ".avi": "avi", ".3gp": "3gp",
}
_FASTSTART = {"mp4", "mov", "3gp"}
#: What an upload may be read as. A playlist names other files: never one.
DEMUXERS = "mov,mp4,m4a,3gp,3g2,mj2,matroska,webm,avi,flv,mpegts,mpeg,ogg,asf"


class VideoUnreadable(ValueError):
    """ffmpeg cannot read the upload as a video."""


class VideoToolBusy(RuntimeError):
    """The time was up or the disk was full. The same upload may pass later."""


class VideoToolMissing(RuntimeError):
    """No ffmpeg here."""


def available() -> bool:
    from .probes import ffmpeg_available, ffprobe_available

    return ffmpeg_available() and ffprobe_available()


def _run(argv, timeout) -> subprocess.CompletedProcess:
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, never a shell
            argv, capture_output=True, timeout=timeout, check=False, stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired as exc:
        raise VideoToolBusy(f"not done after {timeout} s") from exc
    except FileNotFoundError as exc:
        raise VideoToolMissing(argv[0]) from exc
    except OSError as exc:
        raise VideoToolBusy(str(exc)) from exc
    said = (done.stderr or b"").decode("utf-8", "replace").strip()[-400:]
    if done.returncode < 0 or "No space left on device" in said:
        raise VideoToolBusy(said or f"stopped by signal {-done.returncode}")
    if done.returncode:
        raise VideoUnreadable(said)
    return done


def _codec(path: str, timeout) -> str:
    done = _run([
        "ffprobe", "-v", "error", "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS,
        "-select_streams", "V:0", "-show_entries", "stream=codec_name", "-of", "json", path,
    ], timeout)
    streams = json.loads(done.stdout or b"{}").get("streams") or []
    if not streams:
        raise VideoUnreadable("no picture track")
    return streams[0].get("codec_name") or ""


def timeout_seconds() -> float:
    try:
        value = float(cdn_settings.VIDEO_CLEAN_TIMEOUT)
    except (TypeError, ValueError):
        return 120.0
    return value if value > 0 else 120.0


def write_clean(source: str, target: str, extension: str) -> None:
    """Write the clean twin of ``source`` to ``target``."""
    timeout, muxer = timeout_seconds(), MUXERS.get(extension.lower())
    codec = _codec(source, timeout)
    argv = [
        "ffmpeg", "-v", "error", "-nostdin", "-y",
        "-protocol_whitelist", "file", "-format_whitelist", DEMUXERS, "-i", source,
        # V: a cover picture is no picture track.
        "-map", "0:V:0", "-map", "0:a:0?", "-map_metadata", "-1", "-map_chapters", "-1",
        "-c", "copy", "-fflags", "+bitexact",
    ]
    if codec == "h264":
        argv += ["-bsf:v", "filter_units=remove_types=6"]
    if muxer in _FASTSTART:
        argv += ["-write_tmcd", "0", "-movflags", "+faststart"]
    if muxer:
        argv += ["-f", muxer]
    _run([*argv, target], timeout)
    if _codec(target, timeout) != codec:
        raise VideoUnreadable("the copy is another video")


class clean_upload:  # noqa: N801 - a context manager
    """``with clean_upload(file, ".mp4") as clean:`` the clean twin of an upload as
    a file to store, gone afterwards. None where there is no ffmpeg and
    ``VIDEO_REQUIRE_CLEAN`` is off."""

    def __init__(self, uploaded, extension: str):
        self.uploaded, self.extension = uploaded, extension
        self.directory = self.opened = None

    def __enter__(self):
        from django.core.files import File

        if not available():
            if cdn_settings.VIDEO_REQUIRE_CLEAN is True:
                raise VideoToolMissing("ffmpeg")
            return None
        try:
            self.directory = tempfile.mkdtemp(prefix="cdn-video-", dir=self._room())
            source = os.path.join(self.directory, "source")
            try:
                source = self.uploaded.temporary_file_path()
            except AttributeError:
                with open(source, "wb") as out:
                    for chunk in self.uploaded.chunks():
                        out.write(chunk)
                self.uploaded.seek(0)
            target = os.path.join(self.directory, "clean")
            write_clean(source, target, self.extension)
            self.opened = open(target, "rb")  # noqa: SIM115 - closed in __exit__
        except OSError as exc:
            self.__exit__()
            if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                raise VideoToolBusy(str(exc)) from exc
            raise
        except Exception:
            self.__exit__()
            raise
        return File(self.opened, name=self.uploaded.name)

    @staticmethod
    def _room():
        from django.conf import settings

        return settings.FILE_UPLOAD_TEMP_DIR

    def __exit__(self, *_exc):
        if self.opened is not None:
            self.opened.close()
        if self.directory is not None:
            shutil.rmtree(self.directory, ignore_errors=True)
        return False
