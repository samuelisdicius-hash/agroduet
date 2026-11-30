# SPDX-License-Identifier: Apache-2.0
"""Test-only ASGI wrapper for the T4 counter-check (NOT a product change).

Wraps the unchanged AgroDuet API application (``agroduet.api.main:app``) and removes the ``Vary`` response
header from every response whose path does not start with ``/api/`` (i.e. the static PWA files). This
emulates a deployment in which the PWA's static files are served without the CORS middleware (e.g. by a
static web server or CDN in front of the API). T4 uses it only to confirm the root cause of the
offline-start failure it finds with the API as shipped: Starlette's ``CORSMiddleware`` adds
``Vary: Origin`` to every response, Chrome sends an ``Origin`` header with module-script requests, and
the service worker's ``shellStrategy`` looks the request up with ``caches.match(req)`` (no ``ignoreVary``),
so the precached ``src/*.js`` modules are never found offline.

Run: ``uvicorn t4_novary_app:app --app-dir validation/tech`` (from ``prototype/``).
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable, MutableMapping

from agroduet.api.main import app as product_app

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]


async def app(scope: Scope, receive: Receive, send: Send) -> None:
    """ASGI entry point: pass everything through; drop ``Vary`` on non-API HTTP responses."""
    if scope.get("type") != "http" or str(scope.get("path", "")).startswith("/api/"):
        await product_app(scope, receive, send)
        return

    async def send_without_vary(message: MutableMapping[str, Any]) -> None:
        if message.get("type") == "http.response.start":
            message = dict(message)
            message["headers"] = [(k, v) for k, v in message.get("headers", []) if k.lower() != b"vary"]
        await send(message)

    await product_app(scope, receive, send_without_vary)
