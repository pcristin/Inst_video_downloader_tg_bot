"""Shared admission limit for actual provider work in the current event loop."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext

from ..config.settings import settings
from ..utils.account_manager import account_pool_counts

_GATE_ATTRIBUTE = "_instagram_video_bot_global_execution_semaphore"


def instagram_acquisition_gate():
    """Queue low-pool jobs before they lease a session or start a timed attempt."""
    threshold = settings.ACCOUNT_LOW_WATERMARK
    counts = account_pool_counts()
    if threshold <= 0 or counts is None or counts[0] > threshold:
        return nullcontext()
    loop = asyncio.get_running_loop()
    gate = getattr(loop, "_instagram_low_pool_gate", None)
    if gate is None:
        gate = asyncio.Lock()
        loop._instagram_low_pool_gate = gate
    return gate


def get_global_execution_semaphore() -> asyncio.Semaphore:
    """Return the process worker's gate, shared by jobs and Instagram providers.

    The loop owns the gate so closed loops and their waiters are collectible.
    Configuration is fixed for the loop lifetime; changing it requires restart.
    """
    loop = asyncio.get_running_loop()
    semaphore = getattr(loop, _GATE_ATTRIBUTE, None)
    if semaphore is None:
        semaphore = asyncio.Semaphore(max(1, settings.GLOBAL_MAX_CONCURRENT_JOBS))
        setattr(loop, _GATE_ATTRIBUTE, semaphore)
    return semaphore
