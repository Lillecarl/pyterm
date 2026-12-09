from __future__ import annotations

import tempfile

import anyio
import pytest
from conftest import a_closed_openssh_server

from pywire.ssh import UnixListenerOverSSH, UnixPathOverSSH


async def test_a_closed_server_refuses_both_forwards() -> None:
    """What `ssh-relay` stands in for: neither way of opening a lane gets through."""
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        async with a_closed_openssh_server() as connect, connect() as connection:
            async with await anyio.create_unix_listener(f"{where}/listener"):
                with pytest.raises(ConnectionRefusedError):
                    await UnixPathOverSSH(connection, f"{where}/listener").connect()
            with pytest.raises(OSError, match="will not listen"):
                await UnixListenerOverSSH.create(connection, f"{where}/back")
