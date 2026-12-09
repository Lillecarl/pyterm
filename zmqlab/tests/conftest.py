from __future__ import annotations

from collections.abc import Iterator

import pytest
import zmq


@pytest.fixture(params=["asyncio", "trio"])
def anyio_backend(request: pytest.FixtureRequest) -> str:
    "Every coroutine test runs on both backends: the lab's driver must not lean on asyncio."
    return request.param


@pytest.fixture
def context() -> Iterator[zmq.Context[zmq.Socket[bytes]]]:
    context: zmq.Context[zmq.Socket[bytes]] = zmq.Context()
    try:
        yield context
    finally:
        context.destroy(linger=0)
