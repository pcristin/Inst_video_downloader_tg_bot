"""Create frame-accurate MP4 clips from locally cached videos."""

import asyncio
import subprocess
from pathlib import Path

from .subprocess_lifecycle import terminate_process_group, wait_for_process

MAX_CLIP_SECONDS = 60


async def convert_video_clip(
    source: Path, output: Path, start: int, end: int, *, timeout_seconds: float = 120
) -> None:
    if start < 0 or not 0 < end - start <= MAX_CLIP_SECONDS:
        raise ValueError("Invalid clip interval")

    process = subprocess.Popen(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-ss",
            str(start),
            "-i",
            str(source),
            "-t",
            str(end - start),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
            "-c:v",
            "libx264",
            "-threads",
            "2",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-movflags",
            "+faststart",
            str(output),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    try:
        await wait_for_process(
            process,
            timeout_seconds=timeout_seconds,
            timeout_error=asyncio.TimeoutError("Clip conversion timed out"),
        )
        if process.returncode or not output.is_file() or not output.stat().st_size:
            raise OSError("ffmpeg clip conversion failed")
    finally:
        await terminate_process_group(process)
