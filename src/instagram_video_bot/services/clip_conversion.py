"""Create MP4 clips and silent Telegram animations from local videos."""

import asyncio
import subprocess
import tempfile
from enum import StrEnum
from pathlib import Path

from .subprocess_lifecycle import terminate_process_group, wait_for_process

MAX_CLIP_SECONDS = 60
MAX_ANIMATION_SECONDS = 6
_ANIMATION_FPS = 15


class ClipMode(StrEnum):
    CLIP = "clip"
    GIF = "gif"
    BOOMERANG = "boomerang"

    @property
    def max_seconds(self) -> int:
        return MAX_CLIP_SECONDS if self == ClipMode.CLIP else MAX_ANIMATION_SECONDS


def _animation_filter(mode: ClipMode, seconds: int) -> str:
    # Use display aspect ratio (dar) to keep anamorphic footage in proportion
    # when converting to square pixels. Round both dimensions to even values.
    height = "min(ih,480/max(1,dar))"
    # reverse buffers its entire input. Bound the resolution, frame count and
    # pixel format before the split, even if source timestamps are irregular.
    filters = (
        f"fps={_ANIMATION_FPS},trim=end_frame={seconds * _ANIMATION_FPS},"
        f"scale=w='max(2,2*round({height}*dar/2))':h='max(2,2*round({height}/2))',"
        "setsar=1,format=yuv420p,setpts=PTS-STARTPTS"
    )
    if mode == ClipMode.BOOMERANG:
        # Skip the two endpoints on the return trip to avoid a pause at either turn.
        filters += (
            ",split[forward][back];"
            "[back]trim=start_frame=1,reverse,trim=start_frame=1,setpts=PTS-STARTPTS[return];"
            "[forward][return]concat=n=2:v=1:a=0"
        )
    return filters


async def convert_video_clip(
    source: Path,
    output: Path,
    start: int,
    end: int,
    *,
    mode: ClipMode = ClipMode.CLIP,
    timeout_seconds: float = 120,
) -> None:
    seconds = end - start
    if start < 0 or not 0 < seconds <= mode.max_seconds:
        raise ValueError("Invalid clip interval")

    if mode == ClipMode.CLIP:
        input_options = []
        output_options = [
            "-t",
            str(seconds),
            "-map",
            "0:a:0?",
            "-c:a",
            "aac",
            "-vf",
            "pad=ceil(iw/2)*2:ceil(ih/2)*2",
        ]
    else:
        # Limit the input because a boomerang plays almost twice as long.
        input_options = ["-t", str(seconds), "-threads", "2"]
        output_options = [
            "-an",
            "-filter_threads",
            "1",
            "-vf",
            _animation_filter(mode, seconds),
            "-r",
            str(_ANIMATION_FPS),
            "-fps_mode",
            "cfr",
        ]

    with tempfile.TemporaryFile() as diagnostics:
        process = subprocess.Popen(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-abort_on",
                "empty_output",
                "-y",
                "-ss",
                str(start),
                *input_options,
                "-i",
                str(source),
                "-map",
                "0:v:0",
                *output_options,
                "-c:v",
                "libx264",
                "-threads",
                "2",
                "-preset",
                "veryfast",
                "-pix_fmt",
                "yuv420p",
                "-movflags",
                "+faststart",
                str(output),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=diagnostics,
            start_new_session=True,
        )
        try:
            await wait_for_process(
                process,
                timeout_seconds=timeout_seconds,
                timeout_error=asyncio.TimeoutError("Clip conversion timed out"),
            )
            if process.returncode or not output.is_file() or not output.stat().st_size:
                diagnostics.seek(max(0, diagnostics.tell() - 512))
                reason = diagnostics.read().decode(errors="replace").strip()
                raise OSError(
                    f"ffmpeg clip conversion failed: {reason or 'empty output'}"
                )
        finally:
            await terminate_process_group(process)
