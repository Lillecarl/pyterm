"""
The far end of a link, in a process of its own, so a test can freeze it.

It binds a link at the base it is given, says `ready` on stdout, and
sends back every key it receives. A frozen process keeps its sockets
open, so the kernel tells the near end nothing; only heartbeats do.

    python -m zmqlab.far BASE HEARTBEAT
"""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import zmq

from .lanes import Lane
from .link import End, Link

__all__ = ["main"]


async def serve(base: Path, heartbeat: float) -> None:
    context: zmq.Context[zmq.Socket[bytes]] = zmq.Context()
    link = Link(context, base, End.BINDS, heartbeat=heartbeat)
    print("ready", flush=True)
    try:
        while True:
            kind, payload = await link.receive(Lane.INPUT)
            await link.send(kind, payload)
    finally:
        link.close()
        context.term()


def main() -> None:
    base, heartbeat = sys.argv[1:]
    anyio.run(serve, Path(base), float(heartbeat))


if __name__ == "__main__":
    main()
