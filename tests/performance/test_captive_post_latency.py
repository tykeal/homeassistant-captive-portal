# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Measure successful concurrent captive voucher POSTs with both listeners running."""

import asyncio
import math
import time
from contextlib import AsyncExitStack
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlmodel import Session, create_engine, select

from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.controllers.tp_omada.legacy_adapter import OmadaLegacyAdapter
from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.voucher import Voucher
from captive_portal.persistence.database import init_db
from captive_portal.services import guest_omada_monitor
from tests.integration.conftest import extract_csrf_token
from tests.integration.omada_reload_harness import Listener, listeners

_CONCURRENT = 50
_BATCHES = 3


async def _voucher_batch(
    guest: Listener, batch: int, next_check: asyncio.Event | None = None
) -> list[float]:
    """Prepare independent CSRF forms, then time only the concurrent successful posts."""
    async with AsyncExitStack() as stack:
        submissions: list[tuple[AsyncClient, dict[str, str]]] = []
        for index in range(_CONCURRENT):
            mac = f"02:AA:BB:CC:{batch:02X}:{index:02X}"
            transport = ASGITransport(app=guest.app, client=(f"198.51.100.{index + 1}", 12345))
            client = await stack.enter_async_context(
                AsyncClient(transport=transport, base_url="https://testserver")
            )
            form = await client.get("/guest/authorize", params={"clientMac": mac})
            assert form.status_code == 200
            submissions.append(
                (
                    client,
                    {
                        "csrf_token": extract_csrf_token(form.text),
                        "client_mac": mac,
                        "code": f"BENCH{batch:02d}{index:02d}",
                    },
                )
            )

        async def submit(client: AsyncClient, fields: dict[str, str]) -> float:
            """Record latency only when the real route authorizes successfully."""
            start = time.perf_counter()
            response = await client.post("/guest/authorize", data=fields)
            elapsed = (time.perf_counter() - start) * 1000
            assert response.status_code == 303, response.status_code
            return elapsed

        if next_check is not None:
            next_check.clear()
            await asyncio.wait_for(next_check.wait(), timeout=5)
        return await asyncio.gather(*(submit(client, data) for client, data in submissions))


@pytest.mark.performance
@pytest.mark.asyncio
async def test_successful_voucher_post_p95_at_fifty_concurrent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Require p95 ≤800 ms while verifying every voucher use and active grant."""
    check_started = asyncio.Event()

    async def probe(_config: OmadaConfig) -> OmadaRuntimeConfig:
        """Check healthy supported operations without hardware."""
        check_started.set()
        await asyncio.sleep(0)
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake",
            base_url="https://controller.example.test",
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    async def authorize(_adapter: OmadaLegacyAdapter, **_params: object) -> dict[str, str]:
        """Confirm each real captive request with deterministic nonblocking I/O."""
        await asyncio.sleep(0)
        return {"status": "active", "grant_id": "confirmed"}

    monkeypatch.setattr(guest_omada_monitor, "build_checked_omada_config", probe)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    path = tmp_path / "captive-load.sqlite"
    seed = create_engine(f"sqlite:///{path}")
    try:
        init_db(seed)
        with Session(seed) as session:
            session.add(OmadaConfig(intent="enabled", settings_revision=1))
            for batch in range(_BATCHES):
                for index in range(_CONCURRENT):
                    session.add(Voucher(code=f"BENCH{batch:02d}{index:02d}", duration_minutes=45))
            session.commit()
    finally:
        seed.dispose()

    timings = []
    async with listeners(path) as (_ingress, guest):
        async with asyncio.timeout(5):
            while await guest.app.state.captive_omada.admit() is None:
                await asyncio.sleep(0.01)
        for batch in range(_BATCHES):
            timings.extend(
                await _voucher_batch(guest, batch, check_started if batch == 0 else None)
            )
        with Session(guest.app.state.db_engine) as session:
            grants = session.exec(select(AccessGrant)).all()
            vouchers = session.exec(select(Voucher)).all()
            assert len(grants) == len(vouchers) == _BATCHES * _CONCURRENT
            assert all(grant.status == GrantStatus.ACTIVE for grant in grants)
            assert all(voucher.redeemed_count == 1 for voucher in vouchers)
    p95 = sorted(timings)[math.ceil(len(timings) * 0.95) - 1]
    print(f"Confirmed captive voucher POST p95: {p95:.2f} ms ({len(timings)} requests)")
    assert p95 <= 800, f"Confirmed captive voucher p95 was {p95:.2f} ms"
