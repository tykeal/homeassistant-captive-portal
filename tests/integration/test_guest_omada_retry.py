# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify that captive submission succeeds only after positive controller authorization."""

import asyncio
from datetime import UTC, datetime, timedelta, tzinfo
from functools import partial
from pathlib import Path
from threading import Event
from typing import Any

import httpx
import pytest
from sqlalchemy import event
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, select

from captive_portal.api.routes.guest_authorization import captive_request
from captive_portal.config import omada_config
from captive_portal.controllers.tp_omada.adapter_factory import OmadaBackend, OmadaRuntimeConfig
from captive_portal.controllers.tp_omada.authorization_reply import (
    OmadaAuthorizationTransportError,
    OmadaAuthorizationUnconfirmed,
)
from captive_portal.controllers.tp_omada.base_client import (
    OmadaAuthenticationError,
    OmadaClientError,
)
from captive_portal.controllers.tp_omada.legacy_adapter import OmadaLegacyAdapter
from captive_portal.controllers.tp_omada.legacy_client import OmadaClient
from captive_portal.controllers.tp_omada.openapi_adapter import (
    OmadaOpenApiAdapter,
    OpenApiSiteCache,
)
from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.audit_log import AuditLog
from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.voucher import Voucher, VoucherStatus
from captive_portal.persistence.omada_reload_repository import (
    confirm_guest_access,
    read_settings,
    save_settings,
)
from captive_portal.services import (
    captive_finalization,
    captive_revoke_service,
    captive_revoke_target,
)
from captive_portal.services import grant_expiry_service as expiry
from captive_portal.services import guest_omada_monitor as module
from captive_portal.services.audit_service import AuditService
from captive_portal.services.captive_attempt_service import CaptiveAttemptService

from .conftest import extract_csrf_token
from .omada_reload_harness import listeners
from .test_omada_guest_reload import _seed_codes, _submit_code


async def _probe(config: OmadaConfig) -> OmadaRuntimeConfig | None:
    """Supply checked runtime evidence for a defined fake controller."""
    if not config.controller_url:
        return None
    return OmadaRuntimeConfig(
        selected_backend="legacy",
        selection_reason="fake",
        base_url=config.controller_url,
        controller_id="0123456789ab",
        site_name="Default",
        verify_ssl=True,
    )


async def _hold_ticks(_monitor: module.GuestOmadaMonitor) -> None:
    """Leave observation to this test while exercising both real lifespans."""
    await asyncio.Event().wait()


def _enable(config: OmadaConfig) -> bool:
    """Save an eligible fake controller revision."""
    config.intent = "enabled"
    config.controller_url = "https://controller.example.test"
    return True


def _assert_unconsumed(engine: Engine, code: str) -> None:
    """Prove a failed attempt did not activate a grant or start voucher accounting."""
    with Session(engine) as session:
        grants = session.exec(select(AccessGrant)).all()
        assert all(
            grant.status not in {GrantStatus.ACTIVE, GrantStatus.PENDING} for grant in grants
        )
        voucher = session.get(Voucher, code)
        if voucher is not None:
            assert voucher.status == VoucherStatus.UNUSED
            assert voucher.redeemed_count == 0
            assert voucher.activated_utc is None
            assert voucher.last_redeemed_utc is None


def _assert_audit(engine: Engine, reason: str | None) -> None:
    """Keep the captive audit reason stable without storing raw errors."""
    with Session(engine) as session:
        audit = session.exec(select(AuditLog).where(AuditLog.action == "guest.authorize")).all()
        assert [entry.meta.get("error") for entry in audit if entry.meta] == (
            [] if reason is None else [reason]
        )
        assert all("private-" not in str(entry.meta) for entry in audit)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("vid", "vlans", "reason"), [("100", [100], "allowed"), (None, None, "skipped")]
)
async def test_permitted_voucher_keeps_success_and_accounting(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    vid: str | None,
    vlans: list[int] | None,
    reason: str,
) -> None:
    """Pin checked-controller success with a matching VID and without a restriction."""
    writes = 0

    async def authorize(_adapter: OmadaLegacyAdapter, **_kwargs: object) -> dict[str, str]:
        """Return confirmed synthetic authorization."""
        nonlocal writes
        writes += 1
        return {"grant_id": "confirmed", "status": "active"}

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    async with listeners(tmp_path / "permitted.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            session.add(Voucher(code="PINNED01", duration_minutes=60, allowed_vlans=vlans))
            session.commit()
        await guest.app.state.captive_omada.poll()
        form = await guest.client.get("/guest/authorize")
        data = {
            "code": "PINNED01",
            "csrf_token": extract_csrf_token(form.text),
            "client_mac": "AA-BB-CC-DD-EE-FF",
        }
        if vid is not None:
            data["vid"] = vid
        response = await guest.client.post("/guest/authorize", data=data, follow_redirects=False)
        assert response.status_code == 303
        assert response.headers["location"] == "/guest/welcome"
        assert writes == 1
        with Session(engine) as session:
            (grant,) = session.exec(select(AccessGrant)).all()
            assert grant.status == GrantStatus.ACTIVE
            assert response.cookies["grant_id"] == str(grant.id)
            voucher = session.get(Voucher, "PINNED01")
            assert voucher is not None and voucher.redeemed_count == 1
            assert voucher.status == VoucherStatus.ACTIVE and voucher.activated_utc is not None
            (entry,) = session.exec(
                select(AuditLog).where(AuditLog.action == "guest.authorize")
            ).all()
            assert entry.outcome == "success" and entry.target_id == str(grant.id)
            assert (entry.meta or {})["vlan_reason"] == reason


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("codes", [("INTENT01", "INTENT02"), ("0123", "4567")])
async def test_unset_partial_and_disabled_settings_never_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, codes: tuple[str, str]
) -> None:
    """Keep both listeners fail closed for empty, incomplete and disabled settings."""
    probes: list[str] = []

    async def probe(config: OmadaConfig) -> OmadaRuntimeConfig | None:
        """Only enabled configurations are eligible for a real supported check."""
        probes.append(config.intent)
        return await _probe(config)

    async def unexpected_dispatch(*_args: object, **_kwargs: object) -> None:
        """Fail if any of the unready states attempts to authorize."""
        pytest.fail("unready captive state must not dispatch")

    monkeypatch.setattr(module, "build_checked_omada_config", probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", unexpected_dispatch)
    async with listeners(tmp_path / "captive-intent.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            _seed_codes(session, codes)
        for intent, state in (
            ("unset", "not_configured"),
            ("enabled", "unavailable"),
            ("disabled", "disabled"),
        ):
            with Session(engine) as session:
                assert save_settings(session, partial(_set_intent, intent=intent)) is not None
            for listener in (guest, ingress):
                await listener.app.state.captive_omada.poll()
                assert await _submit_code(listener, method, codes[0]) == 503
            assert _report_state(engine) == state
            _assert_unconsumed(engine, codes[0])
        assert probes == ["enabled", "enabled"]


def _set_intent(config: OmadaConfig, intent: str) -> bool:
    """Save intentional but incomplete settings for the fail-closed matrix."""
    config.intent = intent
    return True


def _report_state(engine: Engine) -> str:
    """Read the status published exclusively by the guest runtime."""
    _, report = read_settings(engine)
    assert report is not None and not report.access_confirmed
    return report.state


@pytest.mark.asyncio
@pytest.mark.parametrize("cutover", ["before_reserve", "after_reserve", "busy", "duplicate"])
async def test_booking_admission_is_fenced_before_controller_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cutover: str
) -> None:
    """Block bookings after a settings cutover or loss of the pinned runtime."""
    loop = asyncio.get_running_loop()
    waiting, resume = asyncio.Event(), Event()
    reserve = CaptiveAttemptService.reserve_booking

    def held_reserve(
        service: CaptiveAttemptService, grant: AccessGrant, **kwargs: Any
    ) -> AccessGrant:
        """Stop either side of the reservation transaction, never holding its SQL lock."""
        if cutover == "after_reserve":
            grant = reserve(service, grant, **kwargs)
        loop.call_soon_threadsafe(waiting.set)
        assert resume.wait(3)
        return grant if cutover == "after_reserve" else reserve(service, grant, **kwargs)

    async def unexpected_dispatch(*_args: object, **_kwargs: object) -> None:
        """Fail if a stale snapshot is selected for the write."""
        pytest.fail("stale captive state must not dispatch")

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", unexpected_dispatch)
    monkeypatch.setattr(CaptiveAttemptService, "reserve_booking", held_reserve)
    codes = ("0123", "4567")
    async with listeners(tmp_path / "captive-cutover.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)
        monitor = guest.app.state.captive_omada
        await monitor.poll()
        old = monitor.snapshot
        assert old is not None
        task = asyncio.create_task(_submit_code(guest, "POST", codes[0]))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
            if cutover == "before_reserve":
                with Session(engine) as session:
                    assert save_settings(session, _enable) is not None
            elif cutover == "after_reserve":
                await monitor.invalidate(old)
            else:
                _insert_competing_booking(engine, codes[0], cutover)
        finally:
            resume.set()
            assert await task == (409 if cutover == "duplicate" else 503)
        with Session(engine) as session:
            grants = session.exec(select(AccessGrant)).all()
            assert len(grants) == int(cutover in {"busy", "duplicate"})


def _insert_competing_booking(engine: Engine, code: str, kind: str) -> None:
    """Commit a competing grant after eligibility but before the reservation fence."""
    now = datetime.now(UTC)
    grant = AccessGrant(
        booking_ref=code,
        device_id="AA:BB:CC:DD:EE:FF",
        mac="AA:BB:CC:DD:EE:FF",
        start_utc=now,
        end_utc=now + timedelta(hours=1),
        status=GrantStatus.ACTIVE if kind == "duplicate" else GrantStatus.PENDING,
        reservation_deadline_utc=None if kind == "duplicate" else now + timedelta(seconds=20),
    )
    with Session(engine) as session:
        session.add(grant)
        session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
@pytest.mark.parametrize("use_ingress", [False, True])
@pytest.mark.parametrize("codes", [("RETRY001", "RETRY002"), ("0123", "4567")])
async def test_unconfirmed_write_does_not_consume_and_same_device_can_retry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    use_ingress: bool,
    codes: tuple[str, str],
) -> None:
    """Reject fabricated success, permit retry, and publish confirmation only from guest."""
    writes = 0

    async def authorize(_adapter: OmadaLegacyAdapter, **_kwargs: Any) -> dict[str, str]:
        """Return missing evidence, ambiguity and then confirmed authorization."""
        nonlocal writes
        writes += 1
        if writes == 1:
            return {"grant_id": "unconfirmed"}
        if writes == 2:
            raise OmadaAuthorizationUnconfirmed("private-controller-reply")
        return {"grant_id": "confirmed", "status": "active"}

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    async with listeners(tmp_path / "captive.sqlite") as (ingress, guest):
        target = ingress if use_ingress else guest
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)

        assert await _submit_code(target, method, codes[0]) == 503
        assert writes == 0
        await guest.app.state.captive_omada.poll()
        if use_ingress:
            await ingress.app.state.captive_omada.poll()

        for expected in (1, 2):
            assert await _submit_code(target, method, codes[0]) == 502
            assert writes == expected
            _assert_unconsumed(engine, codes[0])
            _, report = read_settings(engine)
            assert report is not None and report.state == "applied" and not report.access_confirmed

        assert await _submit_code(target, method, codes[0]) == 303
        assert writes == 3
        with Session(engine) as session:
            grants = session.exec(select(AccessGrant)).all()
            assert sum(grant.status == GrantStatus.ACTIVE for grant in grants) == 1
            voucher = session.get(Voucher, codes[0])
            if voucher is not None:
                assert voucher.redeemed_count == 1 and voucher.status == VoucherStatus.ACTIVE
        _, report = read_settings(engine)
        assert report is not None and report.access_confirmed is not use_ingress


@pytest.mark.asyncio
async def test_guest_confirmation_is_written_once_per_continuous_generation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only reuse committed confirmation for the same continuously checked runtime."""
    generations: list[str] = []

    def observe(session: Session, *, revision: int, generation: str, now: datetime) -> bool:
        """Track actual edits to the persisted guest evidence."""
        generations.append(generation)
        return confirm_guest_access(session, revision=revision, generation=generation, now=now)

    async def authorize(_adapter: OmadaLegacyAdapter, **_kwargs: object) -> dict[str, str]:
        """Return a positive controller acknowledgment for each request."""
        return {"grant_id": "confirmed", "status": "active"}

    monkeypatch.setattr(captive_finalization, "confirm_guest_access", observe)
    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    async with listeners(tmp_path / "confirmation-cache.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        monitor = guest.app.state.captive_omada
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, ("CACHE001", "CACHE002"))
        await monitor.poll()
        assert await _submit_code(guest, "POST", "CACHE001") == 303
        assert await _submit_code(guest, "POST", "CACHE002") == 303
        assert generations == [monitor.snapshot.generation]
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, ("CACHE003", "CACHE004"))
        await monitor.poll()
        assert await _submit_code(guest, "POST", "CACHE003") == 303
        assert len(generations) == 2 and generations[0] != generations[1]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["login", "lost", "denied", "server_envelope"])
async def test_only_uncertain_dispatched_failure_keeps_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """Definitive rejection never fences the device; a lost reply retains the journal."""
    writes = 0

    def controller(request: httpx.Request) -> httpx.Response:
        """Either reject authorization explicitly or lose its reply after dispatch."""
        nonlocal writes
        writes += 1
        if failure == "denied":
            return httpx.Response(401)
        if failure == "server_envelope":
            return httpx.Response(200, json={"errorCode": 503})
        raise httpx.ReadTimeout("reply lost", request=request)

    async def authenticate(client: OmadaClient) -> None:
        """Represent either a denied login or usable transport with no real network."""
        if failure == "login":
            raise OmadaAuthenticationError("login failed")
        assert client._client is not None
        await client._client.aclose()
        client._client = httpx.AsyncClient(transport=httpx.MockTransport(controller))

    monkeypatch.setattr(OmadaClient, "_authenticate", authenticate)
    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    async with listeners(tmp_path / "post-boundary.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, ("BOUNDARY1", "BOUNDARY2"))
        await guest.app.state.captive_omada.poll()
        assert await _submit_code(guest, "POST", "BOUNDARY1") == 502
        _assert_unconsumed(engine, "BOUNDARY1")
        with Session(engine) as session:
            assert len(session.exec(select(CaptiveRevokeJob)).all()) == int(
                failure in {"lost", "server_envelope"}
            )
        _, report = read_settings(engine)
        assert report is not None and report.state == "unavailable"
    assert writes == int(failure != "login")


@pytest.mark.asyncio
@pytest.mark.parametrize("old_succeeds", [True, False])
async def test_attempt_dispatched_before_save_does_not_change_new_guest_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, old_succeeds: bool
) -> None:
    """Authorize only the pinned runtime and fence both late success and failure."""
    started, release = asyncio.Event(), asyncio.Event()
    writes: list[str] = []
    original = "https://controller.example.test"
    latest = "https://updated.example.test"

    async def authorize(adapter: OmadaLegacyAdapter, **_kwargs: Any) -> dict[str, str]:
        """Return the old reply after cutting over and leave new writes independent."""
        writes.append(adapter.client.base_url)
        if adapter.client.base_url == original:
            started.set()
            await release.wait()
            if not old_succeeds:
                raise OmadaAuthorizationTransportError("private-transport-error")
        return {"grant_id": "confirmed", "status": "active"}

    def update(config: OmadaConfig) -> bool:
        """Move the committed revision to a different controller."""
        config.controller_url = latest
        return True

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    codes = ("CUTOFF01", "CUTOFF02")
    async with listeners(tmp_path / "captive-cutover.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)
        monitor = guest.app.state.captive_omada
        await monitor.poll()
        old = asyncio.create_task(_submit_code(guest, "POST", codes[0]))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert await _submit_code(guest, "GET", codes[0]) == 503
            assert writes == [original]
            with Session(engine) as session:
                assert save_settings(session, update) is not None
            assert await _submit_code(guest, "GET", codes[1]) == 503
            assert writes == [original]
            await monitor.poll()
        finally:
            release.set()
            assert await old == (303 if old_succeeds else 502)
        _, report = read_settings(engine)
        assert report is not None and report.settings_revision == 2
        assert report.state == "applied" and not report.access_confirmed
        assert await _submit_code(guest, "GET", codes[1]) == 303
        assert writes == [original, latest]


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_late_authorization_cannot_confirm_after_same_revision_outage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str
) -> None:
    """Recover without a save while a positively confirmed old attempt is in flight."""
    started, release = asyncio.Event(), asyncio.Event()
    writes = 0
    clock = 0.0

    async def authorize(_adapter: OmadaLegacyAdapter, **_kwargs: object) -> dict[str, str]:
        """Hold the first write, then report an outage to a separate guest."""
        nonlocal writes
        writes += 1
        if writes == 1:
            started.set()
            await release.wait()
        elif writes == 2:
            raise OmadaAuthorizationTransportError("private-transport-error")
        return {"grant_id": "confirmed", "status": "active"}

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    codes = ("OUTAGE01", "OUTAGE02")
    async with listeners(tmp_path / "captive-outage.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)
        monitor = guest.app.state.captive_omada
        monitor._monotonic = lambda: clock
        await monitor.poll()
        first = monitor.snapshot.generation
        old = asyncio.create_task(_submit_code(guest, method, codes[0]))
        try:
            await asyncio.wait_for(started.wait(), 2)
            assert await _submit_code(guest, method, codes[1]) == 502
            assert _report_state(engine) == "unavailable"
            assert await _submit_code(guest, method, codes[1]) == 503
            assert writes == 2
            clock = 2.0
            await monitor.poll()
            assert monitor.snapshot.generation != first
        finally:
            release.set()
            assert await old == 303
        assert _report_state(engine) == "applied"
        assert await _submit_code(guest, method, codes[1]) == 303
        config, report = read_settings(engine)
        assert config.settings_revision == 1
        assert report is not None and report.access_confirmed


@pytest.mark.asyncio
async def test_cancelled_controller_wait_releases_voucher_for_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cancellation during network I/O must release the owned uncommitted attempt."""
    started = asyncio.Event()
    writes = 0

    async def authorize(_adapter: OmadaLegacyAdapter, **_kwargs: Any) -> dict[str, str]:
        """Block the first dispatch until its caller is cancelled."""
        nonlocal writes
        writes += 1
        if writes == 1:
            started.set()
            await asyncio.Event().wait()
        return {"grant_id": "confirmed", "status": "active"}

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    codes = ("CANCEL01", "CANCEL02")
    async with listeners(tmp_path / "captive-cancel.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)
        await guest.app.state.captive_omada.poll()
        pending = asyncio.create_task(_submit_code(guest, "POST", codes[0]))
        try:
            await asyncio.wait_for(started.wait(), 2)
        finally:
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
        _assert_unconsumed(engine, codes[0])
        assert await _submit_code(guest, "POST", codes[0]) == 303
        assert writes == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "codes"),
    [("reserve_booking", ("0123", "4567")), ("reserve_voucher", ("CANCEL03", "CANCEL04"))],
)
async def test_cancelled_reservation_discards_undispatched_work(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, method: str, codes: tuple[str, str]
) -> None:
    """Cancel after commit but before the reserve worker returns to the HTTP handler."""
    loop = asyncio.get_running_loop()
    waiting, resume = asyncio.Event(), Event()
    reserve = getattr(CaptiveAttemptService, method)

    def held_reserve(service: CaptiveAttemptService, *args: Any, **kwargs: Any) -> AccessGrant:
        """Return a real persisted reservation only after the request is cancelled."""
        grant: AccessGrant = reserve(service, *args, **kwargs)
        loop.call_soon_threadsafe(waiting.set)
        assert resume.wait(3)
        return grant

    async def unexpected_dispatch(*_args: object, **_kwargs: object) -> None:
        """The cancelled request must never contact the controller."""
        pytest.fail("cancelled reservation dispatched")

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", unexpected_dispatch)
    monkeypatch.setattr(CaptiveAttemptService, method, held_reserve)
    async with listeners(tmp_path / "cancel-reserve.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)
        await guest.app.state.captive_omada.poll()
        pending = asyncio.create_task(_submit_code(guest, "POST", codes[0]))
        try:
            await asyncio.wait_for(waiting.wait(), 2)
        finally:
            pending.cancel()
            await asyncio.sleep(0)
            resume.set()
            with pytest.raises(asyncio.CancelledError):
                await pending
        with Session(engine) as session:
            assert session.exec(select(AccessGrant)).all() == []
            assert session.exec(select(CaptiveRevokeJob)).all() == []


def _pinned_site_for_revoke(adapter: Any, backend: OmadaBackend) -> str:
    """Verify backend-specific pins and return the site used for revocation."""
    if backend == "openapi":
        assert adapter.site_cache.site_id == "site-original"
        assert adapter.client.client_secret == "test-plaintext"
        site: str = adapter.site_cache.site_name
    else:
        assert adapter.client.password == "test-plaintext"
        site = adapter.site_id
    return site


def _advance_expiry(monkeypatch: pytest.MonkeyPatch) -> None:
    """Make the next worker iteration observe the new grant's natural expiry."""
    future = datetime.now(UTC) + timedelta(hours=8)

    class FutureClock:
        """Advance only durable revocation, not application timers or guest claims."""

        @classmethod
        def now(cls, tz: tzinfo | None = None) -> datetime:
            """Expose the fixed instant in the caller's requested timezone."""
            return future.astimezone(tz) if tz is not None else future.replace(tzinfo=None)

    monkeypatch.setattr(captive_revoke_service, "datetime", FutureClock)


async def _authorize_after_cleanup_and_disable(path: Path, code: str) -> None:
    """Confirm that a successful revoke safely reopens the device to current settings."""
    async with listeners(path) as (ingress, guest):
        await ingress.app.state.grant_expiry_service.process_once()
        await guest.app.state.captive_omada.poll()
        assert await _submit_code(guest, "POST", code) == 303
        await ingress.app.state.grant_expiry_service.process_once()
        with Session(ingress.app.state.db_engine) as session:
            assert save_settings(session, partial(_set_intent, intent="disabled")) is not None


async def _assert_pinned_expiry_after_disable(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Expire the valid grant only once, using its pinned target after restart."""
    _advance_expiry(monkeypatch)
    async with listeners(path) as (ingress, _guest):
        assert await ingress.app.state.grant_expiry_service.process_once() == 1
        assert await ingress.app.state.grant_expiry_service.process_once() == 0


async def _hold_expiry(_worker: expiry.GrantExpiryService) -> None:
    """Only explicit passes may start revocation."""
    await asyncio.Event().wait()


async def _skip_admin_probe(*_: object) -> None:
    """Only the fake checked captive controller should issue test writes."""


def _enable_with_credentials(config: OmadaConfig) -> bool:
    """Persist only ciphertext; the test uses a stub decryption boundary."""
    _enable(config)
    config.username = "legacy-account"
    config.encrypted_password = "test-ciphertext-legacy"
    config.client_id = "openapi-client"
    config.encrypted_client_secret = "test-ciphertext-openapi"
    return True


@pytest.mark.asyncio
@pytest.mark.parametrize("backend", ["legacy", "openapi"])
async def test_acknowledged_failed_finalize_is_revoked_after_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: OmadaBackend
) -> None:
    """Keep cleanup durable and pin it to the old controller during a cutover."""
    controller = "https://controller.example.test"
    latest = "https://replacement.example.test"
    override = "1234567890abcdef"
    revoke_started, finish_revoke = asyncio.Event(), asyncio.Event()
    revocations: list[tuple[str, str, str]] = []
    writes: list[str] = []
    finalize = CaptiveAttemptService.finalize
    failing = True

    async def probe(config: OmadaConfig) -> OmadaRuntimeConfig:
        """Return the chosen backend with distinct routing identities."""
        return OmadaRuntimeConfig(
            selected_backend=backend,
            selection_reason="fake",
            base_url=config.controller_url,
            controller_id="0123456789ab",
            site_name="pinned-site",
            verify_ssl=True,
            site_cache=OpenApiSiteCache(site_name="pinned-site", site_id="site-original"),
        )

    async def authorize(adapter: Any, **_: object) -> dict[str, str]:
        """Acknowledge the real captive route's single write."""
        writes.append(adapter.client.base_url)
        return {"grant_id": "confirmed", "status": "active"}

    async def revoke(adapter: Any, **_: object) -> dict[str, bool]:
        """Hold the first low-level revoke until the competing POST finishes."""
        site = _pinned_site_for_revoke(adapter, backend)
        revocations.append((adapter.client.base_url, backend, site))
        if len(revocations) == 1:
            revoke_started.set()
            await finish_revoke.wait()
            raise OmadaClientError("temporary failure")
        return {"success": True}

    def finalize_or_fail(service: CaptiveAttemptService, *args: Any, **kwargs: Any) -> AccessGrant:
        """Fail local finalization only after the actual route receives an acknowledgment."""
        if failing:
            raise OperationalError("private-sql", {}, RuntimeError("private-db-error"))
        return finalize(service, *args, **kwargs)

    def replace_controller(config: OmadaConfig) -> bool:
        """Change the latest settings independently of the abandoned write."""
        config.controller_url = latest
        return True

    def decrypt(ciphertext: str) -> str:
        """Require the ciphertext from the original backend's saved revision."""
        assert ciphertext == f"test-ciphertext-{backend}"
        return "test-plaintext"

    adapter_type = OmadaLegacyAdapter if backend == "legacy" else OmadaOpenApiAdapter
    monkeypatch.setattr(adapter_type, "authorize", authorize)
    monkeypatch.setattr(adapter_type, "revoke", revoke)
    monkeypatch.setattr(module, "build_checked_omada_config", probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(expiry.GrantExpiryService, "start", _hold_expiry)
    monkeypatch.setattr(omada_config, "build_omada_config", _skip_admin_probe)
    monkeypatch.setattr(captive_revoke_target, "decrypt_credential", decrypt)
    monkeypatch.setattr(CaptiveAttemptService, "finalize", finalize_or_fail)
    path = tmp_path / "acknowledged.sqlite"
    codes = ("CLEAN001", "CLEAN002") if backend == "legacy" else ("0123", "4567")
    async with listeners(path) as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable_with_credentials) is not None
            _seed_codes(session, codes)
        await guest.app.state.captive_omada.poll()
        assert await _submit_code(guest, "POST", codes[0], site=override) == 502
        assert writes == [controller]
        _assert_unconsumed(engine, codes[0])
        with Session(engine) as session:
            stored = session.exec(select(CaptiveRevokeJob)).one()
            assert "test-plaintext" not in stored.target_json
            assert f"test-ciphertext-{backend}" in stored.target_json
            assert save_settings(session, replace_controller) is not None

    failing = False
    async with listeners(path) as (ingress, guest):
        await guest.app.state.captive_omada.poll()
        cleanup = asyncio.create_task(ingress.app.state.grant_expiry_service.process_once())
        try:
            await asyncio.wait_for(revoke_started.wait(), 1)
            assert await _submit_code(guest, "POST", codes[1]) == 503
            assert writes == [controller]
        finally:
            finish_revoke.set()
            await cleanup

    await _authorize_after_cleanup_and_disable(path, codes[1])
    assert writes == [controller, latest]
    expected_site = override if backend == "legacy" else "pinned-site"
    assert revocations == [(controller, backend, expected_site)] * 2
    await _assert_pinned_expiry_after_disable(path, monkeypatch)
    assert revocations[-1] == (latest, backend, "pinned-site")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "response_code", "attempts", "report_state", "reason"),
    [
        ("reserve", 503, 0, "applied", "captive_reserve_failed"),
        ("finalize", 502, 1, "applied", "captive_finalize_failed"),
        ("release", 502, 1, "applied", "omada_refused"),
        ("systemic", 502, 1, "unavailable", "omada_systemic_failure"),
        ("refused", 502, 1, "applied", "omada_refused"),
        ("timeout", 502, 1, "unavailable", "omada_systemic_failure"),
        ("expired", 503, 0, "applied", "captive_lease_expired"),
        ("audit", 502, 1, "applied", None),
    ],
)
async def test_captive_failures_keep_accounting_and_audit_truthful(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
    response_code: int,
    attempts: int,
    report_state: str,
    reason: str | None,
) -> None:
    """Distinguish reservation, wire and DB failures without recording private diagnostics."""
    writes = 0

    def broken(*_args: object, **_kwargs: object) -> None:
        """Simulate a database operation failing at the chosen boundary."""
        raise OperationalError("private-sql", {}, RuntimeError("private-db-error"))

    async def authorize(_adapter: OmadaLegacyAdapter, **_kwargs: object) -> dict[str, str]:
        """Separate reliably systemic failure from an individual refusal."""
        nonlocal writes
        writes += 1
        if failure == "systemic":
            raise OmadaAuthorizationTransportError("private-controller-error")
        if failure in {"refused", "release", "audit"}:
            raise OmadaClientError("private-controller-error")
        return {"grant_id": "confirmed", "status": "active"}

    reserve_voucher = CaptiveAttemptService.reserve_voucher

    def expired_reservation(
        service: CaptiveAttemptService, code: str, mac: str, **kwargs: Any
    ) -> AccessGrant:
        """Simulate delay after saving the lease but before dispatch."""
        grant = reserve_voucher(service, code, mac, **kwargs)
        grant.reservation_deadline_utc = datetime.now(UTC) - timedelta(seconds=1)
        return grant

    async def broken_audit(*args: object, **kwargs: object) -> None:
        """Simulate a DB failure writing the audit entry too."""
        broken(*args, **kwargs)

    patches = {
        "reserve": (CaptiveAttemptService, "reserve_voucher", broken),
        "finalize": (CaptiveAttemptService, "finalize", broken),
        "release": (CaptiveAttemptService, "release", broken),
        "expired": (CaptiveAttemptService, "reserve_voucher", expired_reservation),
        "audit": (AuditService, "log", broken_audit),
        "timeout": (captive_request, "CONTROLLER_TIMEOUT_SECONDS", 0),
    }
    if patch := patches.get(failure):
        monkeypatch.setattr(*patch)
    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    codes = ("ERROR001", "ERROR002")
    async with listeners(tmp_path / "captive-errors.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)
        await guest.app.state.captive_omada.poll()
        assert await _submit_code(guest, "POST", codes[0]) == response_code
        assert writes == attempts
        _, report = read_settings(engine)
        assert report is not None and report.state == report_state and not report.access_confirmed
        if failure == "release":
            with Session(engine) as session:
                grants = session.exec(select(AccessGrant)).all()
                assert len(grants) == 1 and grants[0].status == GrantStatus.PENDING
                assert grants[0].reservation_deadline_utc is not None
                voucher = session.get(Voucher, codes[0])
                assert voucher is not None and voucher.redeemed_count == 0
        else:
            _assert_unconsumed(engine, codes[0])
        _assert_audit(engine, reason)


@pytest.mark.asyncio
async def test_failed_success_audit_cannot_leave_unaudited_active_access(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep confirmation, grant, voucher use and success audit in one transaction."""

    async def authorize(_adapter: OmadaLegacyAdapter, **_kwargs: object) -> dict[str, str]:
        """A real positive outcome is represented by the adapter's active status."""
        return {"grant_id": "confirmed", "status": "active"}

    def reject_success(session: Session, *_args: object) -> None:
        """Fail the success audit insert, but allow the separate failure audit."""
        if any(isinstance(row, AuditLog) and row.outcome == "success" for row in session.new):
            raise OperationalError("private-audit-sql", {}, RuntimeError("private-db-error"))

    monkeypatch.setattr(module, "build_checked_omada_config", _probe)
    monkeypatch.setattr(module.GuestOmadaMonitor, "run", _hold_ticks)
    monkeypatch.setattr(OmadaLegacyAdapter, "authorize", authorize)
    codes = ("AUDIT001", "AUDIT002")
    async with listeners(tmp_path / "captive-audit.sqlite") as (ingress, guest):
        engine = ingress.app.state.db_engine
        with Session(engine) as session:
            assert save_settings(session, _enable) is not None
            _seed_codes(session, codes)
        await guest.app.state.captive_omada.poll()
        event.listen(Session, "before_flush", reject_success)
        try:
            assert await _submit_code(guest, "POST", codes[0]) == 502
            _assert_unconsumed(engine, codes[0])
            assert _report_state(engine) == "applied"
            _assert_audit(engine, "captive_finalize_failed")
        finally:
            event.remove(Session, "before_flush", reject_success)
        assert await _submit_code(guest, "POST", codes[0]) == 303
