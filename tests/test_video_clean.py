"""What the clean copy of a video keeps and what it does not, with real files."""
import json
import os
import shutil
import subprocess

import pytest

from stapel_cdn import video_clean

from .test_video_place import ann, media_root, tree, upload, user  # noqa: F401

REAL_VIDEOS = True  # conftest.py
pytestmark = [
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(shutil.which("ffmpeg") is None, reason="ffmpeg is not installed"),
]
SOURCE = ["-f", "lavfi", "-i", "testsrc=d=2:s=64x48:r=5", "-f", "lavfi", "-i", "sine=d=2"]
WORD = b"WRITTENBYTHECAMERA"
SEI = f"h264_metadata=sei_user_data=086f3693-b7b3-4f2c-9653-21492feee5b8+{WORD.decode()}"


def ffmpeg(*argv):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, argv)], check=True)


def probe(path):
    out = subprocess.run([
        "ffprobe", "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-of", "json", str(path),
    ], check=True, capture_output=True).stdout
    return json.loads(out)


def packets(path, kind):
    """The hash of what is decoded from a track."""
    return subprocess.run([
        "ffmpeg", "-v", "error", "-i", str(path), "-map", f"0:{kind}:0", "-f", "md5", "-",
    ], check=True, capture_output=True).stdout


def cleaned(source, target, extension):
    video_clean.write_clean(str(source), str(target), extension)
    return probe(target)


@pytest.fixture
def camera(tmp_path):
    """An .mp4 with rotation, colour tags, chapters, subtitles, a timecode, tags
    and an SEI message."""
    (tmp_path / "meta").write_text(
        f";FFMETADATA1\ntitle={WORD.decode()}\n[CHAPTER]\nTIMEBASE=1/1\nSTART=0\nEND=1\ntitle={WORD.decode()}\n")
    (tmp_path / "s.srt").write_text(f"1\n00:00:00,000 --> 00:00:01,000\n{WORD.decode()}\n")
    ffmpeg(*SOURCE, "-pix_fmt", "yuv420p", "-c:v", "libx264", "-vf",
           "setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709", "-bsf:v", SEI, "-shortest", tmp_path / "plain.mp4")
    ffmpeg("-display_rotation", "90", "-i", tmp_path / "plain.mp4", "-i", tmp_path / "s.srt", "-i", tmp_path / "meta",
           "-map", "0", "-map", "1", "-map_metadata", "2", "-map_chapters", "2", "-c", "copy", "-c:s", "mov_text",
           "-timecode", "01:02:03:04", "-metadata", "location=+59.9386+030.3141/", tmp_path / "camera.mp4")
    return tmp_path / "camera.mp4"


@pytest.mark.parametrize("extension", [".mp4", ".mov"])
def test_picture_and_sound_stay_and_the_rest_goes(camera, tmp_path, extension):
    before, target = probe(camera), tmp_path / "clean"
    assert WORD in camera.read_bytes() and before["chapters"]
    assert len(before["streams"]) > 2
    after = cleaned(camera, target, extension)
    data = target.read_bytes()
    assert WORD not in data and b"loci" not in data and b"+59.9386" not in data
    assert after["chapters"] == [] and [s["codec_type"] for s in after["streams"]] == ["video", "audio"]
    was, now = before["streams"][0], after["streams"][0]
    for key in ("width", "height", "color_primaries", "color_transfer", "color_space", "nb_frames"):
        assert was[key] == now[key], key
    assert now["side_data_list"][0]["rotation"] == was["side_data_list"][0]["rotation"] != 0
    assert packets(camera, "v") == packets(target, "v") and packets(camera, "a") == packets(target, "a")


def test_a_webm(tmp_path):
    source, target = tmp_path / "a.webm", tmp_path / "clean"
    ffmpeg(*SOURCE, "-c:v", "libvpx-vp9", "-c:a", "libopus", "-metadata", f"title={WORD.decode()}", source)
    assert WORD in source.read_bytes()
    after = cleaned(source, target, ".webm")
    assert WORD not in target.read_bytes() and "webm" in after["format"]["format_name"]
    assert packets(source, "v") == packets(target, "v")


@pytest.mark.parametrize("probed", [True, False])
def test_a_playlist_reads_no_other_file(tmp_path, monkeypatch, probed):
    """Both tools refuse it, each by itself."""
    ffmpeg(*SOURCE, "-pix_fmt", "yuv420p", "-c:v", "libx264", tmp_path / "other.mp4")
    playlist = tmp_path / "source"
    playlist.write_text("ffconcat version 1.0\nfile other.mp4\n")
    if not probed:
        monkeypatch.setattr(video_clean, "_codec", lambda *_args: "h264")
    with pytest.raises(video_clean.VideoUnreadable, match="not on whitelist"):
        video_clean.write_clean(str(playlist), str(tmp_path / "clean"), ".mp4")
    assert not (tmp_path / "clean").exists()


def test_a_copy_whose_picture_is_not_the_one_of_the_upload_is_refused(tmp_path, monkeypatch):
    """As HEVC in .avi: ffmpeg writes it and does not know it again."""
    source, target = tmp_path / "a.mp4", tmp_path / "clean"
    ffmpeg(*SOURCE, "-pix_fmt", "yuv420p", "-c:v", "libx264", source)
    codec = video_clean._codec
    monkeypatch.setattr(
        video_clean, "_codec", lambda path, timeout: codec(path, timeout) if path == str(source) else "rawvideo")
    with pytest.raises(video_clean.VideoUnreadable, match="another video"):
        video_clean.write_clean(str(source), str(target), ".mp4")


@pytest.mark.parametrize("cut", ["header", "sound"])
def test_what_is_no_whole_video_answers_400(media_root, ann, camera, tmp_path, cut):  # noqa: F811
    data = camera.read_bytes()[:200]
    if cut == "sound":
        ffmpeg("-i", camera, "-map", "0:a:0", "-c", "copy", tmp_path / "sound.mp4")
        data = (tmp_path / "sound.mp4").read_bytes()
    assert upload(ann, data).status_code == 400
    assert tree(media_root) == []


@pytest.mark.parametrize("what", ["time", "disk"])
def test_a_tool_that_does_not_end_well_answers_503(
    media_root, ann, camera, tmp_path, monkeypatch, settings, what,  # noqa: F811
):
    """A real ffmpeg: stopped by the clock while it waits, or at a size it may not pass."""
    room, tools = tmp_path / "room", tmp_path / "tools"
    room.mkdir()
    tools.mkdir()
    settings.FILE_UPLOAD_TEMP_DIR = str(room)
    real = shutil.which("ffmpeg")
    script = tools / "ffmpeg"
    script.write_text(
        "#!/bin/sh\n" + ("exec sleep 30\n" if what == "time" else f'ulimit -f 4\nexec "{real}" "$@"\n'))
    script.chmod(0o755)
    data = camera.read_bytes()
    monkeypatch.setenv("PATH", f"{tools}{os.pathsep}{os.environ['PATH']}")
    settings.STAPEL_CDN = {"VIDEO_CLEAN_TIMEOUT": 2}
    answer = upload(ann, data)
    assert answer.status_code == 503 and answer["Retry-After"]
    assert tree(media_root) == [] and list(room.iterdir()) == []
    monkeypatch.undo()
    settings.STAPEL_CDN = {}
    assert upload(ann, data).status_code == 201
