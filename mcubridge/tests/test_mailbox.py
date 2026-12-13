from __future__ import annotations

import asyncio
from pathlib import Path
import tempfile

from hypothesis import given, settings, strategies as st

from mcubridge.state.storage import LmdbDeque


@settings(max_examples=20)
@given(
    maxlen=st.integers(min_value=1, max_value=16),
    items=st.lists(st.binary(min_size=1, max_size=32), min_size=1, max_size=32),
)
def test_mailbox_static_queue_overflow(maxlen: int, items: list[bytes]) -> None:
    async def _run() -> None:
        with tempfile.TemporaryDirectory() as tmp:
            q = LmdbDeque(path=str(Path(tmp) / "mailbox.db"), maxlen=maxlen)
            for item in items:
                await q.append(item)
            expected = items[-maxlen:]
            assert len(q) == len(expected)
            for exp in expected:
                assert await q.popleft() == exp
            assert len(q) == 0

    asyncio.run(_run())
