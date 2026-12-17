# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Overlapping ingress and guest lifespans over one SQLite file."""

from collections.abc import AsyncIterator
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from captive_portal.app import create_app
from captive_portal.config.settings import AppSettings
from captive_portal.guest_app import create_guest_app


@dataclass(frozen=True)
class Listener:
    """A real application, its lifespan handle, and an HTTPS test client."""

    app: FastAPI
    lifespan: AsyncExitStack
    client: AsyncClient


@asynccontextmanager
async def listeners(path: Path) -> AsyncIterator[tuple[Listener, Listener]]:
    """Start both real applications with distinct settings on the same DB."""
    async with AsyncExitStack() as stack:
        running = []
        for factory in (create_app, create_guest_app):
            app = factory(AppSettings(db_path=str(path)))
            lifespan = await stack.enter_async_context(AsyncExitStack())
            await lifespan.enter_async_context(app.router.lifespan_context(app))
            client = await stack.enter_async_context(
                AsyncClient(transport=ASGITransport(app=app), base_url="https://testserver")
            )
            running.append(Listener(app, lifespan, client))
        yield running[0], running[1]
