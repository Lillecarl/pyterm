"""
A fake pymux that holds only its messaging, on ZeroMQ.

Our own code uses anyio's API; the libraries under it may be asyncio's
(`zmq.asyncio`, asyncssh), since anyio runs on asyncio.

The lab asks whether ZeroMQ can carry what pymux sends between clients,
servers and linked servers: ordered and unordered kinds side by side, the
newest of a kind only, a link that knows when it is down, and a backhaul
over SSH channels.
"""

from __future__ import annotations
