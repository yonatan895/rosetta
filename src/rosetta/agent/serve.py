# mypy: disallow_untyped_defs=True, disallow_any_generics=True, warn_return_any=True, no_implicit_reexport=True, strict_equality=True, warn_unused_ignores=True
"""Serve the agent on plain HTTP and, in the same process, on TLS (docs/agent.md#caller-model-keys).

The chart runs this module in place of the image's command while CALLER_MODEL_KEYS_ENABLED is on:
port 8080 is the image's listener unchanged (probes, scrape, smoke), port 8443 carries Open WebUI's
requests with their model keys. One process, because admission, the token-count state and the
serving gate are per process. The certificate is read once, at start."""

from __future__ import annotations

import argparse
import asyncio
import socket
import sys
from collections.abc import Awaitable, Callable, MutableMapping
from pathlib import Path
from typing import Any

import uvicorn

from rosetta.agent.caller_key import TLS_SCOPE_KEY

HOST = "0.0.0.0"  # as the image's command; NetworkPolicy bounds who reaches the pod
HTTP_PORT = 8080
TLS_PORT = 8443

_Scope = MutableMapping[str, Any]
_App = Callable[[_Scope, Callable[..., Awaitable[Any]], Callable[..., Awaitable[Any]]], Awaitable[None]]


class _TlsMark:
    """States on the scope that the TLS listener took this request."""

    def __init__(self, app: _App) -> None:
        self._app = app

    async def __call__(
        self, scope: _Scope, receive: Callable[..., Awaitable[Any]], send: Callable[..., Awaitable[Any]]
    ) -> None:
        scope[TLS_SCOPE_KEY] = True
        await self._app(scope, receive, send)


class TwoListenerServer(uvicorn.Server):
    """uvicorn's server with a second, TLS listener that shares its lifespan, connection state and
    shutdown: `shutdown` closes and drains everything in `servers`."""

    def __init__(self, config: uvicorn.Config, tls_config: uvicorn.Config) -> None:
        super().__init__(config)
        self._tls_config = tls_config

    async def startup(self, sockets: list[socket.socket] | None = None) -> None:
        await super().startup(sockets)
        config = self._tls_config

        def protocol() -> asyncio.Protocol:
            return config.http_protocol_class(  # type: ignore[call-arg]
                config=config, server_state=self.server_state, app_state=self.lifespan.state)

        self.servers.append(await asyncio.get_running_loop().create_server(
            protocol, host=config.host, port=config.port, ssl=config.ssl, backlog=config.backlog))


def build_server(
    app: Any, tls_dir: Path, *, host: str = HOST, http_port: int = HTTP_PORT, tls_port: int = TLS_PORT
) -> TwoListenerServer:
    """The server for `app`; an unreadable certificate raises here, before anything listens."""
    tls_config = uvicorn.Config(
        _TlsMark(app), host=host, port=tls_port, lifespan="off", log_config=None,
        # No proxy stands before this listener, so no forwarded address or scheme is believed.
        proxy_headers=False,
        ssl_certfile=str(tls_dir / "tls.crt"), ssl_keyfile=str(tls_dir / "tls.key"))
    tls_config.load()
    return TwoListenerServer(uvicorn.Config(app, host=host, port=http_port), tls_config)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.partition("\n")[0])
    parser.add_argument("--tls-dir", type=Path, required=True,
                        help="directory of the serving certificate (tls.crt, tls.key)")
    args = parser.parse_args(argv)
    from rosetta.agent.app import app

    server = build_server(app, args.tls_dir)
    server.run()
    return 0 if server.started else 3


if __name__ == "__main__":
    sys.exit(main())
