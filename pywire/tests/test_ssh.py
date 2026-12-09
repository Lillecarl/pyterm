from __future__ import annotations

import sys
import tempfile

import anyio
import pytest
from conftest import CARRIERS, Sever, a_closed_openssh_server

from pywire.carrier import Carrier
from pywire.mux import Mux
from pywire.sockets import Sockets
from pywire.ssh import RelayOverSSH, UnixListenerOverSSH, UnixPathOverSSH


@pytest.mark.parametrize(("network", "kind"), [("ssh-asyncssh", Sockets), ("ssh-openssh", Sockets), ("ssh-relay", Mux)])
async def test_dialing_takes_the_forwards_where_it_can_and_the_relay_where_it_must(network: str, kind: type) -> None:
    async def serve(carrier: Carrier, sever: Sever) -> None:
        await anyio.sleep_forever()

    with anyio.fail_after(10):
        async with CARRIERS[network](serve) as dial, dial() as dialed:
            assert isinstance(dialed.carrier, kind)


async def test_a_closed_server_refuses_both_forwards() -> None:
    """What `ssh-relay` stands in for: neither way of opening a lane gets through."""
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        async with a_closed_openssh_server() as connect, connect() as connection:
            async with await anyio.create_unix_listener(f"{where}/listener"):
                with pytest.raises(ConnectionRefusedError):
                    await UnixPathOverSSH(connection, f"{where}/listener").connect()
            with pytest.raises(OSError, match="will not listen"):
                await UnixListenerOverSSH.create(connection, f"{where}/back")


async def test_a_relay_that_fails_says_why() -> None:
    with anyio.fail_after(10), tempfile.TemporaryDirectory() as where:
        async with a_closed_openssh_server() as connect, connect() as connection:
            stream = await RelayOverSSH(connection, f"{where}/nobody", sys.executable).connect()
            with pytest.raises(anyio.BrokenResourceError, match=r"exited with 1: pywire\.relay: .*No such file"):
                await stream.receive()
