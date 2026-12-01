"""Retry helper with exponential backoff, honoring Retry-After when present."""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Awaitable, Callable, TypeVar

import httpx

logger = logging.getLogger(__name__)

T = TypeVar("T")

RETRYABLE_STATUS = {429, 500, 502, 503, 504}

DEFAULT_MAX_DELAY_SECONDS = 120.0


class RetryAfterTooLong(RuntimeError):
    """Raised instead of sleeping when a server's own Retry-After exceeds
    `max_delay`. A provider can send an arbitrarily long Retry-After (one
    observed in production: ~8 hours for a single LSE request); blindly
    sleeping for it is exactly the "worker sleeps for hours" anti-pattern
    req 3's provider cooldowns exist to avoid -- so this is raised instead,
    carrying the server's own requested delay as `retry_after_seconds`, for
    a caller to persist as a cooldown (see engine.py's _enter_cooldown) and
    move on, the same as rate_limit.QuotaExceeded.
    """

    def __init__(self, message: str, *, retry_after_seconds: float) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


async def retry_request(
    fn: Callable[[], Awaitable[httpx.Response]],
    *,
    max_retries: int = 5,
    base_delay: float = 1.0,
    max_delay: float = DEFAULT_MAX_DELAY_SECONDS,
    description: str = "request",
) -> httpx.Response:
    attempt = 0
    while True:
        try:
            response = await fn()
        except (httpx.TransportError, httpx.TimeoutException) as exc:
            attempt += 1
            if attempt > max_retries:
                raise
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, 0.5)
            logger.warning("%s: network error (%s), retry %d/%d in %.1fs", description, exc, attempt, max_retries, delay)
            await asyncio.sleep(delay)
            continue

        if response.status_code not in RETRYABLE_STATUS:
            return response

        attempt += 1
        if attempt > max_retries:
            return response

        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                delay = float(retry_after)
            except ValueError:
                delay = base_delay * (2 ** (attempt - 1))
        else:
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, 0.5)

        if delay > max_delay:
            raise RetryAfterTooLong(
                f"{description}: status {response.status_code} asked for a {delay:.0f}s "
                f"retry delay, over the {max_delay:.0f}s cap",
                retry_after_seconds=delay,
            )

        logger.warning(
            "%s: status %d, retry %d/%d in %.1fs", description, response.status_code, attempt, max_retries, delay
        )
        await asyncio.sleep(delay)
