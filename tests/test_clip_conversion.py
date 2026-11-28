import asyncio
import json
import shutil
import signal
import subprocess
import sys

import pytest

from src.instagram_video_bot.services.clip_conversion import convert_video_clip


@pytest.mark.skipif(
    not (shutil.which("ffmpeg") and shutil.which("ffprobe")),
    reason="FFmpeg tools unavailable",
)
@pytest.mark.asyncio
async def test_clip_cuts_requested_second_from_silent_video(tmp_path):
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
    (stream,) = json.loads(result)["streams"]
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
