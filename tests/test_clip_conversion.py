import asyncio
import json
import shutil
import signal
import subprocess
import sys

import pytest

from src.instagram_video_bot.services.clip_conversion import (
    ClipMode,
    convert_video_clip,
)


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="FFmpeg tools unavailable",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("audio", [False, True])
async def test_clip_cuts_requested_second(tmp_path, audio):
    source = tmp_path / "source.mp4"
    output = tmp_path / "clip.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=32x32:d=1",
            "-f",
            "lavfi",
            "-i",
            "color=green:s=32x32:d=2",
            *(["-f", "lavfi", "-i", "sine=duration=3"] if audio else []),
            "-filter_complex",
            "[0:v][1:v]concat=n=2:v=1:a=0",
            "-c:v",
            "mpeg4",
            str(source),
        ],
        check=True,
    )
    await convert_video_clip(source, output, 1, 2)
    result = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,duration",
            "-of",
            "json",
            str(output),
        ]
    )
    streams = json.loads(result)["streams"]
    assert [s["codec_name"] for s in streams] == (
        ["h264", "aac"] if audio else ["h264"]
    )
    stream = streams[0]
    assert stream["codec_name"] == "h264"
    assert float(stream["duration"]) == pytest.approx(1, abs=0.05)
    pixel = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-frames:v",
            "1",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "rgb24",
            "pipe:1",
        ]
    )
    assert pixel[1] > pixel[0] + 60


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel", [False, True])
async def test_stops_ffmpeg_on_timeout_or_cancellation(tmp_path, monkeypatch, cancel):
    popen = subprocess.Popen
    processes = []
    started = asyncio.Event()

    def launch(command, **kwargs):
        process = popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        processes.append(process)
        started.set()
        return process

    monkeypatch.setattr(subprocess, "Popen", launch)
    task = asyncio.create_task(
        convert_video_clip(
            tmp_path / "src", tmp_path / "out", 1, 2, timeout_seconds=0.1
        )
    )
    await started.wait()
    if cancel:
        task.cancel()
    with pytest.raises(asyncio.CancelledError if cancel else asyncio.TimeoutError):
        await task
    assert processes[0].returncode == -signal.SIGKILL


@pytest.mark.asyncio
@pytest.mark.parametrize(("start", "end"), [(-1, 2), (2, 2), (3, 2), (0, 61)])
async def test_invalid_clip_interval(tmp_path, start, end):
    with pytest.raises(ValueError, match="Invalid clip interval"):
        await convert_video_clip(tmp_path / "source", tmp_path / "out", start, end)


@pytest.mark.asyncio
async def test_failed_process_reports_stderr_tail(tmp_path, monkeypatch):
    popen = subprocess.Popen

    def fail(command, **kwargs):
        return popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stderr.write('prefix' + 'x'*1000 + 'bad stream'); sys.exit(2)",
            ],
            **kwargs,
        )

    monkeypatch.setattr(subprocess, "Popen", fail)
    with pytest.raises(OSError, match="bad stream") as exc:
        await convert_video_clip(tmp_path / "source", tmp_path / "out", 0, 1)
    assert "prefix" not in str(exc.value)


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="FFmpeg tools unavailable",
)
@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["gif", "boomerang"])
async def test_animations_are_silent_bounded_and_loop_smoothly(tmp_path, mode):
    source, output = tmp_path / "source.mp4", tmp_path / "animated.mp4"
    # Increasing luma makes every frame identifiable, including both turnarounds.
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "nullsrc=s=320x640:r=15:d=4,geq=lum='20+3*N':cb=128:cr=128",
            "-f",
            "lavfi",
            "-i",
            "sine=duration=4",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-pix_fmt",
            "yuv420p",
            str(source),
        ],
        check=True,
    )
    await convert_video_clip(source, output, 1, 3, mode=ClipMode(mode))
    result = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=codec_name,width,height,pix_fmt,avg_frame_rate",
            "-of",
            "json",
            str(output),
        ]
    )
    assert json.loads(result)["streams"] == [
        dict(
            codec_name="h264",
            width=240,
            height=480,
            pix_fmt="yuv420p",
            avg_frame_rate="15/1",
        )
    ]
    frames = subprocess.check_output(
        [
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(output),
            "-vf",
            "crop=2:2,extractplanes=y",
            "-f",
            "rawvideo",
            "pipe:1",
        ]
    )[::4]
    expected = [20 + 3 * n for n in range(15, 45)]
    if mode == "boomerang":
        expected += expected[-2:0:-1]
    assert list(frames) == pytest.approx(expected, abs=2)


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["gif", "boomerang"])
async def test_animation_interval_is_bounded_before_launch(tmp_path, mode, monkeypatch):
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **kw: pytest.fail("launched"))
    with pytest.raises(ValueError, match="Invalid clip interval"):
        await convert_video_clip(
            tmp_path / "src", tmp_path / "out", 1, 8, mode=ClipMode(mode)
        )


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="FFmpeg tools unavailable",
)
@pytest.mark.asyncio
async def test_animation_preserves_display_aspect_and_rejects_empty_output(tmp_path):
    source = tmp_path / "anamorphic.mp4"
    output = tmp_path / "gif.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "color=red:s=720x576:d=1,setsar=16/15",
            str(source),
        ],
        check=True,
    )
    await convert_video_clip(source, output, 0, 1, mode=ClipMode.GIF)
    dimensions = subprocess.check_output(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "stream=width,height,sample_aspect_ratio",
            "-of",
            "csv=p=0",
            str(output),
        ],
        text=True,
    )
    assert dimensions.strip() == "480,360,1:1"
    # A refetched source can be shorter than the original Telegram preview.
    with pytest.raises(OSError, match="ffmpeg clip conversion failed"):
        await convert_video_clip(source, output, 4, 5, mode=ClipMode.GIF)
