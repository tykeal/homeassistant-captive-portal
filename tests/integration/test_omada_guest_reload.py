# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Independent captive runtimes follow the same committed settings."""

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Literal
from uuid import UUID, uuid4

import pytest
from sqlalchemy.engine import Engine
from sqlmodel import Session

from captive_portal.api.routes.grants import list_grants
from captive_portal.api.routes.grants_ui import _recompute_status
from captive_portal.controllers.tp_omada.adapter_factory import OmadaRuntimeConfig
from captive_portal.controllers.tp_omada.authorization_reply import OmadaAuthorizationTransportError
from captive_portal.controllers.tp_omada.legacy_adapter import OmadaLegacyAdapter
from captive_portal.controllers.tp_omada.openapi_adapter import OmadaOpenApiAdapter
from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.models.ha_integration_config import HAIntegrationConfig, IdentifierAttr
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.rental_control_event import RentalControlEvent
from captive_portal.models.voucher import Voucher
from captive_portal.persistence.captive_revoke_repository import claim_job, due_job_ids
from captive_portal.persistence.omada_reload_repository import read_settings, save_settings
from captive_portal.services import guest_omada_monitor as monitor_module
from captive_portal.services.grant_service import GrantOperationError, GrantService

from .conftest import extract_csrf_token
from .omada_reload_harness import Listener, listeners


@pytest.mark.asyncio
@pytest.mark.parametrize("stored_status", [GrantStatus.ACTIVE, GrantStatus.PENDING])
async def test_listed_early_checkin_keeps_confirmed_access(
    db_session: Session, db_engine: Engine, stored_status: GrantStatus
) -> None:
    """Listing may show a future start without weakening the durable device fence."""
    now = datetime.now(UTC)
    mac = "AA:BB:CC:DD:EE:FF"
    grant = AccessGrant(
        mac=mac,
        device_id=mac,
        booking_ref="0123",
        start_utc=now + timedelta(minutes=10),
        end_utc=now + timedelta(hours=1),
        status=stored_status,
    )
    grant_id, abandoned_id = grant.id, uuid4()
    db_session.add(grant)
    db_session.add(CaptiveRevokeJob(id=abandoned_id, mac=mac, target_json="{}", due_utc=now))
    db_session.add(
        CaptiveRevokeJob(id=grant_id, mac=mac, target_json="{}", due_utc=grant.end_utc, expiry=True)
    )
    db_session.commit()

    listed = await list_grants(session=db_session, admin_id=uuid4())
    assert [item.status for item in listed] == [GrantStatus.PENDING]
    assert due_job_ids(db_engine, now) == []
    assert claim_job(db_engine, abandoned_id, now) is None
    with Session(db_engine) as reader:
        saved = reader.get(AccessGrant, grant_id)
        assert saved is not None and saved.status == stored_status


async def _submit_code(
    listener: Listener, method: str, code: str, *, site: str | None = None
) -> int:
    """Submit an eligible code via either of the real captive form paths."""
    form = await listener.client.get("/guest/authorize?clientMac=AA-BB-CC-DD-EE-FF")
    data = {"csrf_token": extract_csrf_token(form.text), "code": code}
    if site is not None:
        data["site"] = site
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

    async def check(config: OmadaConfig) -> OmadaRuntimeConfig | None:
        """Return a version-specific checked fake runtime."""
        probes.append(config.controller_url)
        if not config.controller_url:
            return None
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

        def save(url: str, intent: str = "enabled") -> None:
            """Record a saved controller without making any controller calls."""

            def update(config: OmadaConfig) -> bool:
                """Set the requested URL as enabled."""
                config.intent = intent
                config.controller_url = url
                return True

            with Session(ingress.app.state.db_engine) as session:
                assert save_settings(session, update) is not None

        with Session(ingress.app.state.db_engine) as session:
            _seed_codes(session, codes)
        save("")
        await private.poll()
        await local.poll()
        assert await _submit_code(guest, method, codes[0]) == 503
        assert await _submit_code(ingress, method, codes[1]) == 503
        save("https://a.example.test")
        await private.poll()
        await local.poll()
        assert (await private.admit()).runtime.base_url == "https://a.example.test"
        assert (await local.admit()).runtime.base_url == "https://a.example.test"
        assert private.snapshot.runtime is not local.snapshot.runtime

        save("https://b.example.test")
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
        assert probes == [""] * 2 + ["https://a.example.test"] * 2 + ["https://b.example.test"] * 2
        save("https://b.example.test", intent="disabled")
        await private.poll()
        await local.poll()
        _, report = read_settings(guest.app.state.db_engine)
        assert report is not None and report.state == "disabled"
        assert private.snapshot is None and local.snapshot is None
        generation = report.runtime_generation
        private._monotonic = local._monotonic = lambda: 10.0
        private._next_check = local._next_check = 9.0
        await private.poll()
        await local.poll()
        _, settled = read_settings(guest.app.state.db_engine)
        assert settled is not None and settled.runtime_generation == generation
        assert private._next_check == local._next_check == 12.0


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_ingress_dispatch_tracks_same_revision_fallback_and_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Keep admission and dispatch on ingress independent of private reports and admin state."""
    backend: Literal["openapi", "legacy"] = "openapi"
    now = 0.0
    outage = True
    dispatches: list[str] = []

    async def probe(config: OmadaConfig) -> OmadaRuntimeConfig:
        """Return the chosen backend for the unchanged enabled revision."""
        assert backend in {"openapi", "legacy"}
        return OmadaRuntimeConfig(
            selected_backend=backend,
            selection_reason="fake supported check",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="Default",
            verify_ssl=True,
        )

    async def hold_ticks(_monitor: monitor_module.GuestOmadaMonitor) -> None:
        """Drive the production poll explicitly with a shared test clock."""
        await asyncio.Event().wait()

    async def authorize(
        adapter: OmadaOpenApiAdapter | OmadaLegacyAdapter, **_fields: object
    ) -> dict[str, str]:
        """Record the request-local backend that actually receives dispatch."""
        selected = "openapi" if isinstance(adapter, OmadaOpenApiAdapter) else "legacy"
        dispatches.append(selected)
        if outage:
            raise OmadaAuthorizationTransportError("private diagnostic")
        return {"status": "active", "grant_id": "confirmed"}

    def enable(config: OmadaConfig) -> bool:
        """Commit a single enabled revision before all backend transitions."""
        config.intent = "enabled"
        config.controller_url = "https://controller.example.test"
        return True

    monkeypatch.setattr(monitor_module, "build_checked_omada_config", probe)
    monkeypatch.setattr(monitor_module.GuestOmadaMonitor, "run", hold_ticks)
    monkeypatch.setattr(OmadaOpenApiAdapter, "authorize", authorize)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    async with listeners(tmp_path / "ingress-fallback.sqlite") as (ingress, guest):
        local = ingress.app.state.captive_omada
        local._monotonic = lambda: now
        engine = ingress.app.state.db_engine
        codes = ("BACKEND1", "BACKEND2")
        with Session(engine) as session:
            assert save_settings(session, enable) is not None
            _seed_codes(session, codes)
        await guest.app.state.captive_omada.poll()
        await local.poll()
        ingress.app.state.omada_config = local.snapshot.runtime
        _, initial_report = read_settings(engine)
        assert initial_report is not None and not initial_report.access_confirmed

        assert await _submit_code(ingress, method, codes[0]) == 502
        assert local.snapshot is None
        backend, outage = "legacy", False
        assert await _submit_code(ingress, method, codes[0]) == 503
        assert dispatches == ["openapi"]
        now = 2.0
        await local.poll()
        assert await _submit_code(ingress, method, codes[0]) == 303
        backend = "openapi"
        now = 4.0
        await local.poll()
        assert await _submit_code(ingress, method, codes[1]) == 303
        assert dispatches == ["openapi", "legacy", "openapi"]
        config, report = read_settings(engine)
        assert config.settings_revision == 1
        assert report == initial_report


@pytest.mark.asyncio
async def test_programmatic_booking_record_excludes_captive_reservations(tmp_path: Path) -> None:
    """A captive lease is neither a record-only success nor an active network grant."""
    codes = ("0123", "4567")
    now = datetime.now(UTC)
    lease = AccessGrant(
        booking_ref=codes[0],
        device_id="AA:BB:CC:DD:EE:FF",
        mac="AA:BB:CC:DD:EE:FF",
        start_utc=now,
        end_utc=now + timedelta(hours=1),
        reservation_deadline_utc=now + timedelta(seconds=20),
    )
    async with listeners(tmp_path / "record-only.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            _seed_codes(session, codes)
            session.add(lease)
            session.commit()
            lease_id = lease.id
        await guest.app.state.captive_omada.poll()
        await ingress.app.state.captive_omada.poll()
        assert await _submit_code(guest, "GET", codes[1]) == 503
        body = {"booking_code": codes[0], "mac_address": "AA:BB:CC:DD:EE:FE"}
        response = await guest.client.post("/api/guest/authorize", json=body)
        assert response.status_code == 200 and response.json()["grant_id"] != str(lease_id)
        repeated = await guest.client.post("/api/guest/authorize", json=body)
        assert repeated.json()["grant_id"] == response.json()["grant_id"]
        with Session(engine) as session:
            saved = session.get(AccessGrant, lease_id)
            assert saved is not None and saved.status == GrantStatus.PENDING
            assert saved.reservation_deadline_utc is not None
            assert _recompute_status(saved, now) == "pending"
            observed = await list_grants(session=session, admin_id=uuid4())
            assert (
                next(item for item in observed if item.id == lease_id).status == GrantStatus.PENDING
            )
            with pytest.raises(GrantOperationError, match="unconfirmed captive authorization"):
                await GrantService(session).extend(lease_id, 5)
            record = session.get(AccessGrant, UUID(response.json()["grant_id"]))
            assert record is not None and record.reservation_deadline_utc is None
            assert _recompute_status(record, now) == "active"
