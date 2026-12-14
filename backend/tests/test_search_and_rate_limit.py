import asyncio
import time

import pytest
from sqlalchemy import select

from backend.app.models import Author
from backend.app.utils.rate_limiter import RateLimiter
from backend.app.utils.sql_search import escape_like, ilike_contains


def test_escape_like_escapes_wildcards():
    assert escape_like("100%") == "100\\%"
    assert escape_like("a_b") == "a\\_b"
    assert escape_like("c:\\x") == "c:\\\\x"


@pytest.mark.asyncio
async def test_ilike_contains_matches_wildcards_literally(db_session):
    db_session.add_all([Author(name="Book_1"), Author(name="Book-1"), Author(name="BookX1")])
    await db_session.commit()

    underscore = (await db_session.execute(
        select(Author.name).where(ilike_contains(Author.name, "_1"))
    )).scalars().all()
    percent = (await db_session.execute(
        select(Author.name).where(ilike_contains(Author.name, "%"))
    )).scalars().all()

    assert underscore == ["Book_1"]
    assert percent == []


@pytest.mark.asyncio
async def test_rate_limiter_does_not_release_back_to_back_after_waiting():
    limiter = RateLimiter(max_tokens=1, refill_rate=20.0)  # one token per 50ms
    await limiter.acquire()  # uses the initial token
    await limiter.acquire()  # waits ~50ms
    start = time.monotonic()
    await limiter.acquire()  # must wait again, not reuse the sleep as refill
    assert time.monotonic() - start >= 0.04
