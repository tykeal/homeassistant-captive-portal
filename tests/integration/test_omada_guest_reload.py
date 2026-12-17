# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Independent captive runtimes follow the same committed settings."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlmodel import Session

from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.controllers.tp_omada.legacy_adapter import OmadaLegacyAdapter
from captive_portal.models.ha_integration_config import HAIntegrationConfig, IdentifierAttr
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.rental_control_event import RentalControlEvent
from captive_portal.models.voucher import Voucher
from captive_portal.persistence.omada_reload_repository import read_settings, save_settings

from .conftest import extract_csrf_token
from .omada_reload_harness import Listener, listeners


async def _submit_code(listener: Listener, method: str, code: str) -> int:
    """Submit an eligible code via either of the real captive form paths."""
    form = await listener.client.get("/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF")
    data = {"csrf_token": extract_csrf_token(form.text), "code": code}
    if method == "GET":
        response = await listener.client.get(
            "/guest/authorize", params={**data, "clientMac": "AA-BB-CC-DD-EE-FF"}
        )
        return response.status_code
    response = await listener.client.post(
        "/guest/authorize",
        data={**data, "client_mac": "AA-BB-CC-DD-EE-FF"},
    )
    return response.status_code


def _seed_codes(session: Session, codes: tuple[str, str]) -> None:
    """Provide two independent valid booking codes or vouchers for the listeners."""
    if codes[0].isdigit():
        now = datetime.now(UTC)
        session.add(
            HAIntegrationConfig(integration_id="rental", identifier_attr=IdentifierAttr.SLOT_CODE)
        )
        for index, code in enumerate(codes):
            session.add(
                RentalControlEvent(
                    integration_id="rental",
                    event_index=index,
                    start_utc=now - timedelta(minutes=5),
                    end_utc=now + timedelta(hours=5),
                    slot_code=code,
                    raw_attributes="{}",
                )
            )
    else:
        for code in codes:
            session.add(Voucher(code=code, duration_minutes=60))
    session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("codes", [("RELOAD01", "RELOAD02"), ("0123", "4567")])
async def test_ingress_and_guest_recheck_separately_after_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, codes: tuple[str, str]
) -> None:
    """A current admin runtime cannot stand in for ingress captive checks."""
    from captive_portal.services import guest_omada_monitor

    probes: list[str] = []
    dispatches: list[str] = []

    async def check(config: OmadaConfig) -> OmadaRuntimeConfig:
        """Return a version-specific checked fake runtime."""
        probes.append(config.controller_url)
        return OmadaRuntimeConfig(
            selected_backend="legacy",
            selection_reason="fake login accepted",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    async def hold_ticks(_monitor: guest_omada_monitor.GuestOmadaMonitor) -> None:
        """Leave polling to the test while still exercising lifespan supervision."""
        await asyncio.Event().wait()

    async def authorize(adapter: OmadaLegacyAdapter, **_fields: object) -> dict[str, str]:
        """Capture the actual receiver of each request-local adapter dispatch."""
        dispatches.append(adapter.client.base_url)
        return {"status": "active", "grant_id": "test-grant"}

    monkeypatch.setattr(guest_omada_monitor, "build_checked_omada_config", check)
    monkeypatch.setattr(guest_omada_monitor.GuestOmadaMonitor, "run", hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    async with listeners(tmp_path / "listeners.sqlite") as (ingress, guest):
        private = guest.app.state.captive_omada
        local = ingress.app.state.captive_omada
        assert private is not local

        def save(url: str) -> None:
            """Record a saved controller without making any controller calls."""

            def update(config: OmadaConfig) -> bool:
                """Set the requested URL as enabled."""
                config.intent = "enabled"
                config.controller_url = url
                return True

            with Session(ingress.app.state.db_engine) as session:
                assert save_settings(session, update) is not None

        save("https://a.example.test")
        await private.poll()
        await local.poll()
        assert (await private.admit()).runtime.base_url == "https://a.example.test"
        assert (await local.admit()).runtime.base_url == "https://a.example.test"
        assert private.snapshot.runtime is not local.snapshot.runtime

        save("https://b.example.test")
        with Session(ingress.app.state.db_engine) as session:
            _seed_codes(session, codes)
        assert await _submit_code(guest, method, codes[0]) == 503
        await private.poll()
        ingress.app.state.omada_config = private.snapshot.runtime
        assert await local.admit() is None
        assert await _submit_code(ingress, method, codes[0]) == 503
        assert dispatches == []
        with Session(ingress.app.state.db_engine) as session:
            voucher = session.get(Voucher, codes[0])
            assert voucher is None or voucher.redeemed_count == 0
        assert (await private.admit()).runtime.base_url == "https://b.example.test"
        await local.poll()
        assert (await local.admit()).runtime.base_url == "https://b.example.test"
        assert await _submit_code(guest, method, codes[0]) == 303
        assert await _submit_code(ingress, method, codes[1]) == 303
        assert dispatches == ["https://b.example.test"] * 2
        _, report = read_settings(guest.app.state.db_engine)
        assert report is not None
        assert report.runtime_generation == private.snapshot.generation
        assert report.runtime_generation != local.snapshot.generation
        assert probes == ["https://a.example.test"] * 2 + ["https://b.example.test"] * 2
