from __future__ import annotations

from collections.abc import AsyncIterator, Iterator

import pytest
import zmq.asyncio
from ssh_servers import SSHD, Connect, an_asyncssh_server, an_openssh_server


@pytest.fixture
def anyio_backend() -> str:
    "anyio on asyncio, which zmq.asyncio and asyncssh need."
    return "asyncio"


@pytest.fixture(params=["asyncssh", "openssh"])
async def ssh_connect(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> AsyncIterator[Connect]:
    "What connects to an SSH server: asyncssh's in this process, and a real sshd."
    if request.param == "asyncssh":
        async with an_asyncssh_server() as connect:
            yield connect
        return
    if not SSHD:
        pytest.skip("ZMQLAB_SSHD names no sshd; checks.zmqlab-unit sets it")
    with an_openssh_server(tmp_path_factory.mktemp("sshd")) as connect:
        yield connect


@pytest.fixture
def context() -> Iterator[zmq.asyncio.Context]:
    context = zmq.asyncio.Context()
    try:
        yield context
    finally:
        context.destroy(linger=0)
