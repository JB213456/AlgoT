import pytest
from httpx import Response

from backfill_engine.retry import RetryAfterTooLong, retry_request


@pytest.mark.asyncio
async def test_retry_succeeds_after_transient_429():
    calls = {"n": 0}

    async def fn():
        calls["n"] += 1
        if calls["n"] < 2:
            return Response(429, headers={"Retry-After": "0.01"})
        return Response(200)

    response = await retry_request(fn, max_retries=3, base_delay=0.01, description="t")
    assert response.status_code == 200
    assert calls["n"] == 2


@pytest.mark.asyncio
async def test_retry_raises_instead_of_sleeping_past_max_delay():
    """Regression: a provider's own Retry-After can be hours long (observed
    in production: LSE sent ~8 hours for one request) -- that must never
    turn into an in-process sleep, which would stall a worker for hours and
    hold the cluster's single-active-backfill slot the whole time.
    """
    async def fn():
        return Response(429, headers={"Retry-After": "28800"})  # 8 hours

    with pytest.raises(RetryAfterTooLong) as exc_info:
        await retry_request(fn, max_retries=3, base_delay=0.01, max_delay=120.0, description="t")
    assert exc_info.value.retry_after_seconds == 28800.0


@pytest.mark.asyncio
async def test_retry_within_max_delay_still_sleeps_and_retries():
    calls = {"n": 0}

    async def fn():
        calls["n"] += 1
        if calls["n"] < 2:
            return Response(429, headers={"Retry-After": "0.01"})
        return Response(200)

    response = await retry_request(fn, max_retries=3, base_delay=0.01, max_delay=120.0, description="t")
    assert response.status_code == 200


@pytest.mark.asyncio
async def test_retry_gives_up_after_max_retries_without_raising_too_long():
    async def fn():
        return Response(500)

    response = await retry_request(fn, max_retries=2, base_delay=0.01, description="t")
    assert response.status_code == 500


@pytest.mark.asyncio
async def test_non_retryable_status_returns_immediately():
    calls = {"n": 0}

    async def fn():
        calls["n"] += 1
        return Response(404)

    response = await retry_request(fn, max_retries=3, base_delay=0.01, description="t")
    assert response.status_code == 404
    assert calls["n"] == 1
