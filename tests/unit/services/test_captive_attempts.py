# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Use competing SQLite writer connections to exercise captive attempt leases."""

import asyncio
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any, Literal

import pytest
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.exc import OperationalError
from sqlmodel import Session, create_engine

from captive_portal.models.access_grant import AccessGrant, GrantStatus
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.models.voucher import Voucher, VoucherStatus
from captive_portal.persistence.database import init_db
from captive_portal.persistence.omada_reload_repository import save_settings
from captive_portal.services.captive_attempt_service import (
    CaptiveAttemptService,
    VoucherReservation,
)
from captive_portal.services.guest_omada_monitor import GuestOmadaMonitor

_CODE = "RETRY123"
_MAC = "AA:BB:CC:DD:EE:FF"
_OTHER_MAC = "AA:BB:CC:DD:EE:FE"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    """Provide nonshared sessions over the same file with one available voucher slot."""
    database = create_engine(f"sqlite:///{tmp_path / 'attempts.sqlite'}")
    init_db(database)
    with Session(database) as session:
        session.add(OmadaConfig(intent="enabled", settings_revision=1))
        session.add(Voucher(code=_CODE, duration_minutes=30, max_devices=1))
        session.commit()
    try:
        yield database
    finally:
        database.dispose()


def _untouched(engine: Engine) -> None:
    """Verify that an unconfirmed attempt didn't start the expiry timer or count."""
    with Session(engine) as session:
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None
        assert voucher.status == VoucherStatus.UNUSED
        assert voucher.activated_utc is None
        assert voucher.last_redeemed_utc is None
        assert voucher.redeemed_count == 0


def test_voucher_reservation_reads_voucher_and_capacity_together(engine: Engine) -> None:
    """Keep the request's critical writer interval to two indexed reads."""
    reads = 0

    def count_reads(*args: object) -> None:
        """Count SELECTs run by the real reservation transaction."""
        nonlocal reads
        if str(args[2]).lstrip().startswith("SELECT"):
            reads += 1

    event.listen(engine, "before_cursor_execute", count_reads)
    try:
        grant = CaptiveAttemptService(engine).reserve_voucher(_CODE, _MAC, revision=1)
    finally:
        event.remove(engine, "before_cursor_execute", count_reads)
    assert grant.status == GrantStatus.PENDING
    assert reads == 2  # Voucher/capacity and checked settings/device fence.
    _untouched(engine)


def test_voucher_reservation_batch_is_durable_and_isolates_denials(engine: Engine) -> None:
    """Commit valid leases together without changing capacity or reserving denied requests."""
    from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
    from captive_portal.services.captive_attempt_service import LeaseBusy
    from captive_portal.services.captive_revoke_target import CaptiveRevokeTarget

    second_code = "ANOTHER1"
    with Session(engine) as session:
        session.add(Voucher(code=second_code, duration_minutes=30))
        session.commit()
    target = CaptiveRevokeTarget(
        backend="legacy",
        base_url="https://controller.example.test",
        controller_id="0123456789ab",
        site_name="Default",
        verify_ssl=True,
    )
    commits = 0

    def count_commit(*_args: object) -> None:
        """Count committed reservation transactions."""
        nonlocal commits
        commits += 1

    event.listen(engine, "commit", count_commit)
    try:
        results = CaptiveAttemptService(engine).reserve_voucher_batch(
            [
                VoucherReservation(_CODE, _MAC, 1, None, target),
                VoucherReservation(_CODE, _OTHER_MAC, 1, None, target),
                VoucherReservation(second_code, _OTHER_MAC, 1, None, target),
            ]
        )
    finally:
        event.remove(engine, "commit", count_commit)
    first, denied, second = results
    assert isinstance(first, AccessGrant)
    assert isinstance(denied, LeaseBusy)
    assert isinstance(second, AccessGrant)
    assert commits == 1
    with Session(engine) as session:
        assert {grant.id for grant in session.scalars(select(AccessGrant))} == {
            first.id,
            second.id,
        }
        assert {job.id for job in session.scalars(select(CaptiveRevokeJob))} == {
            first.id,
            second.id,
        }
    _untouched(engine)


def test_voucher_batch_commit_failure_publishes_no_leases(engine: Engine) -> None:
    """Flushed reservation writes do not survive a failed batch commit."""
    service = CaptiveAttemptService(engine)

    def reject_commit(*_: object) -> None:
        """Fail the final durable commit after flushing the reservation."""
        raise OperationalError("COMMIT", {}, RuntimeError("controlled failure"))

    event.listen(engine, "commit", reject_commit)
    try:
        with pytest.raises(OperationalError):
            service.reserve_voucher_batch(
                [VoucherReservation(_CODE, mac, 1, None, None) for mac in [_MAC, _OTHER_MAC]]
            )
    finally:
        event.remove(engine, "commit", reject_commit)
    with Session(engine) as session:
        assert not session.scalars(select(AccessGrant)).all()
    _untouched(engine)


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["queued", "committed", "worker"])
async def test_cancelled_queued_voucher_does_not_strand_lease(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, stage: Literal["queued", "committed", "worker"]
) -> None:
    """Drop unstarted reservations and release committed but undispatched ones."""
    second_code = "ANOTHER1"
    with Session(engine) as session:
        session.add(Voucher(code=second_code, duration_minutes=30))
        session.commit()
    loop = asyncio.get_running_loop()
    committed, queued, sibling_queued = asyncio.Event(), asyncio.Event(), asyncio.Event()
    resume = Event()
    reserve_batch = CaptiveAttemptService.reserve_voucher_batch

    def held_batch(
        service: CaptiveAttemptService, requests: list[VoucherReservation]
    ) -> list[AccessGrant | Exception]:
        """Stop after the durable commit but before the results can be delivered."""
        results = reserve_batch(service, requests)
        assert len(results) == (1 if stage == "queued" else 2)
        loop.call_soon_threadsafe(committed.set)
        assert resume.wait(3)
        return results

    monkeypatch.setattr(CaptiveAttemptService, "reserve_voucher_batch", held_batch)
    monitor = GuestOmadaMonitor(engine, publish=False)

    async def submit(code: str, mac: str, entered: asyncio.Event) -> AccessGrant:
        """Signal when a task has reached the loop turn that queues its reservation."""
        entered.set()
        return await monitor.voucher_reservations.write(
            VoucherReservation(code, mac, 1, None, None)
        )

    async with monitor.captive_writer:
        caller = asyncio.create_task(submit(_CODE, _MAC, queued))
        sibling = asyncio.create_task(submit(second_code, _OTHER_MAC, sibling_queued))
        await asyncio.wait_for(queued.wait(), 2)
        await asyncio.wait_for(sibling_queued.wait(), 2)
        if stage == "queued":
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
    try:
        await asyncio.wait_for(committed.wait(), 2)
        if stage == "worker":
            worker = monitor.voucher_reservations._worker
            assert worker is not None
            worker.cancel()
        if stage != "queued":
            caller.cancel()
            await asyncio.sleep(0)
    finally:
        resume.set()
    if stage != "queued":
        with pytest.raises(asyncio.CancelledError):
            await caller
    surviving = await asyncio.wait_for(sibling, 2)
    with Session(engine) as session:
        assert [grant.id for grant in session.scalars(select(AccessGrant))] == [surviving.id]


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["worker", "caller", "both"])
async def test_abandoned_voucher_queue_does_not_hold_shutdown(
    engine: Engine, stage: Literal["worker", "caller", "both"]
) -> None:
    """Worker cancellation and wholly abandoned batches leave no reservations to drain."""
    monitor = GuestOmadaMonitor(engine, publish=False)
    queued = asyncio.Event()

    async def submit() -> AccessGrant:
        """Wake the test in the event-loop turn that schedules the worker."""
        queued.set()
        return await monitor.voucher_reservations.write(
            VoucherReservation(_CODE, _MAC, 1, None, None)
        )

    async with monitor.captive_writer:
        caller = asyncio.create_task(submit())
        await queued.wait()
        worker = monitor.voucher_reservations._worker
        assert worker is not None
        if stage != "worker":
            caller.cancel()
            with pytest.raises(asyncio.CancelledError):
                await caller
        if stage != "caller":
            worker.cancel()
    if stage == "worker":
        with pytest.raises(TimeoutError, match="worker stopped"):
            await asyncio.wait_for(caller, 2)
    if stage == "caller":
        await asyncio.wait_for(worker, 2)
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, 2)
    await asyncio.wait_for(monitor.drain_database(), 2)
    with Session(engine) as session:
        assert not session.scalars(select(AccessGrant)).all()


def test_voucher_finalization_reads_lease_voucher_and_capacity_together(engine: Engine) -> None:
    """Keep local confirmation to one indexed read before the atomic writes."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService

    service = CaptiveAttemptService(engine)
    grant = service.reserve_voucher(_CODE, _MAC, revision=1)
    reads = 0

    def count_reads(*args: object) -> None:
        """Count SELECTs run by the real finalization transaction."""
        nonlocal reads
        if str(args[2]).lstrip().startswith("SELECT"):
            reads += 1

    event.listen(engine, "before_cursor_execute", count_reads)
    try:
        confirmed = service.finalize(grant, controller_grant_id="confirmed")
    finally:
        event.remove(engine, "before_cursor_execute", count_reads)
    assert reads == 1
    assert confirmed.status == GrantStatus.ACTIVE
    assert confirmed.controller_grant_id == "confirmed"
    with Session(engine) as session:
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None and voucher.redeemed_count == 1


@pytest.mark.parametrize("mac", [_MAC, _OTHER_MAC])
def test_voucher_last_slot_is_reserved_across_connections(engine: Engine, mac: str) -> None:
    """An identical or competing device cannot reserve the same final slot."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService, LeaseBusy

    start = Barrier(2)

    def race(candidate: str) -> AccessGrant | None:
        """Release both workers before either reserve transaction starts."""
        start.wait(timeout=5)
        try:
            return CaptiveAttemptService(engine).reserve_voucher(_CODE, candidate, revision=1)
        except LeaseBusy:
            return None

    with ThreadPoolExecutor(2) as pool:
        futures = [pool.submit(race, candidate) for candidate in (_MAC, mac)]
        results = [future.result(timeout=5) for future in futures]
    reserved = [grant for grant in results if grant is not None]
    assert len(reserved) == 1
    _untouched(engine)
    service = CaptiveAttemptService(engine)
    finalized = service.finalize(reserved[0], controller_grant_id="confirmed")
    assert finalized.status == GrantStatus.ACTIVE
    assert finalized.reservation_deadline_utc is None
    with Session(engine) as session:
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None
        assert voucher.status == VoucherStatus.ACTIVE
        assert voucher.redeemed_count == 1
        assert voucher.last_redeemed_utc == voucher.activated_utc


def test_booking_reservation_leaves_writer_free_and_checks_cutover(engine: Engine) -> None:
    """Settings can commit mid-attempt, but obsolete new reservations cannot dispatch."""
    from captive_portal.services.captive_attempt_service import (
        ActiveBooking,
        CaptiveAttemptService,
        LeaseBusy,
        StaleAdmission,
    )

    def candidate() -> AccessGrant:
        """Construct independent requests for the same eligible booking."""
        now = datetime.now(UTC)
        return AccessGrant(
            mac=_MAC,
            device_id=_MAC,
            booking_ref="TESTBOOKING",
            start_utc=now,
            end_utc=now + timedelta(hours=1),
        )

    service = CaptiveAttemptService(engine)
    first = service.reserve_booking(candidate(), revision=1)
    with pytest.raises(LeaseBusy):
        service.reserve_booking(candidate(), revision=1)
    with Session(engine) as session:
        saved = save_settings(session, lambda _: True)
        assert saved is not None and saved.settings_revision == 2
    with pytest.raises(StaleAdmission):
        service.reserve_booking(candidate(), revision=1)
    assert service.finalize(first, controller_grant_id="confirmed").status == GrantStatus.ACTIVE
    with pytest.raises(ActiveBooking):
        service.reserve_booking(candidate(), revision=2)


def test_expired_lease_does_not_block_retry_or_accept_late_ack(engine: Engine) -> None:
    """An abandoned lease and a late outcome cannot consume a retry's voucher slot."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
    from captive_portal.services.captive_finalization import LeaseLost

    clock = datetime.now(UTC)
    service = CaptiveAttemptService(engine, clock=lambda: clock)
    abandoned = service.reserve_voucher(_CODE, _MAC, revision=1)
    assert abandoned.reservation_deadline_utc is not None
    clock = abandoned.reservation_deadline_utc
    retry = service.reserve_voucher(_CODE, _MAC, revision=1)
    with pytest.raises(LeaseLost):
        service.finalize(abandoned, controller_grant_id="late")
    service.release(abandoned.id)
    _untouched(engine)
    assert service.finalize(retry, controller_grant_id="positive").status == GrantStatus.ACTIVE


def test_finalize_commit_failure_rolls_back_voucher_and_grant(engine: Engine) -> None:
    """A commit failure must not consume the voucher or strand a new active grant."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService

    def reject_commit(*_: Any) -> None:
        """Fail after both local mutations have been sent to SQLite."""
        raise OperationalError("COMMIT", {}, RuntimeError("controlled failure"))

    service = CaptiveAttemptService(engine)
    grant = service.reserve_voucher(_CODE, _MAC, revision=1)
    event.listen(engine, "commit", reject_commit)
    try:
        with pytest.raises(OperationalError):
            service.finalize(grant, controller_grant_id="confirmed")
    finally:
        event.remove(engine, "commit", reject_commit)
    _untouched(engine)
    service.release(grant.id)
    with Session(engine) as session:
        assert session.execute(select(AccessGrant)).first() is None
    assert service.reserve_voucher(_CODE, _MAC, revision=1).id != grant.id


def test_voucher_revoked_during_controller_io_does_not_finalize(engine: Engine) -> None:
    """Recheck the voucher before activation, without undoing an operator's revocation."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
    from captive_portal.services.voucher_service import VoucherRedemptionError

    service = CaptiveAttemptService(engine)
    grant = service.reserve_voucher(_CODE, _MAC, revision=1)
    with Session(engine) as session:
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None
        voucher.status = VoucherStatus.REVOKED
        session.commit()
    with pytest.raises(VoucherRedemptionError):
        service.finalize(grant, controller_grant_id="late-confirmation")
    service.release(grant.id)
    with Session(engine) as session:
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None and voucher.status == VoucherStatus.REVOKED
        assert voucher.redeemed_count == 0 and voucher.activated_utc is None
        assert session.get(AccessGrant, grant.id) is None


def test_reserve_commit_failure_leaves_slot_available(engine: Engine) -> None:
    """A failed insert cannot leave a durable duplicate or consume a voucher."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService

    def reject_commit(*_: Any) -> None:
        """Fail the transaction that creates the PENDING grant."""
        raise OperationalError("COMMIT", {}, RuntimeError("controlled failure"))

    service = CaptiveAttemptService(engine)
    event.listen(engine, "commit", reject_commit)
    try:
        with pytest.raises(OperationalError):
            service.reserve_voucher(_CODE, _MAC, revision=1)
    finally:
        event.remove(engine, "commit", reject_commit)
    _untouched(engine)
    with Session(engine) as session:
        assert session.execute(select(AccessGrant)).first() is None
    assert service.reserve_voucher(_CODE, _MAC, revision=1).status == GrantStatus.PENDING


@pytest.mark.parametrize("batched", [False, True])
def test_finalize_rechecks_reduced_voucher_capacity(engine: Engine, batched: bool) -> None:
    """Only one lease may finalize after the operator reduces its voucher's limit."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
    from captive_portal.services.captive_finalization import AttemptFinalization
    from captive_portal.services.voucher_service import VoucherDeviceLimitError

    def set_capacity(limit: int) -> None:
        """Change the available capacity through an independent connection."""
        with Session(engine) as session:
            voucher = session.get(Voucher, _CODE)
            assert voucher is not None
            voucher.max_devices = limit
            session.commit()

    service = CaptiveAttemptService(engine)
    set_capacity(2)
    one = service.reserve_voucher(_CODE, _MAC, revision=1)
    two = service.reserve_voucher(_CODE, _OTHER_MAC, revision=1)
    set_capacity(1)
    if batched:
        confirmed, denied = service.finalize_voucher_batch(
            [AttemptFinalization(one, "one"), AttemptFinalization(two, "two")]
        )
        assert isinstance(confirmed, AccessGrant) and confirmed.status == GrantStatus.ACTIVE
        assert isinstance(denied, VoucherDeviceLimitError)
    else:
        assert service.finalize(one, controller_grant_id="one").status == GrantStatus.ACTIVE
        with pytest.raises(VoucherDeviceLimitError):
            service.finalize(two, controller_grant_id="two")
    service.release(two.id)
    service.release(one.id)
    with Session(engine) as session:
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None and voucher.redeemed_count == 1
        assert session.get(AccessGrant, one.id) is not None
        assert session.get(AccessGrant, two.id) is None


def test_voucher_reservation_fences_missing_mismatched_and_replaced_evidence(
    engine: Engine,
) -> None:
    """Recheck guest identity and freshness before reserving any grant."""
    from captive_portal.models.omada_guest_status import OmadaGuestStatus
    from captive_portal.persistence.omada_reload_repository import publish_guest_status
    from captive_portal.services.captive_attempt_service import (
        CaptiveAttemptService,
        StaleAdmission,
    )

    now = datetime.now(UTC)
    service = CaptiveAttemptService(engine, clock=lambda: now)
    with pytest.raises(StaleAdmission):
        service.reserve_voucher(_CODE, _MAC, revision=1, generation="checked")
    report = OmadaGuestStatus(
        settings_revision=1, runtime_generation="checked", state="applied", last_checked_utc=now
    )
    assert publish_guest_status(engine, report, expected_token=None)
    with pytest.raises(StaleAdmission):
        service.reserve_voucher(_CODE, _MAC, revision=1, generation="wrong")
    lease = service.reserve_voucher(_CODE, _MAC, revision=1, generation="checked")
    service.release(lease.id)
    now += timedelta(seconds=15)
    with pytest.raises(StaleAdmission):
        service.reserve_voucher(_CODE, _MAC, revision=1, generation="checked")
    _untouched(engine)


def test_expired_voucher_and_established_capacity_are_not_temporary_conflicts(
    engine: Engine,
) -> None:
    """Distinguish a confirmed duplicate or full voucher from an in-flight lease."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
    from captive_portal.services.voucher_service import (
        VoucherDeviceLimitError,
        VoucherRedemptionError,
    )

    now = datetime.now(UTC)
    service = CaptiveAttemptService(engine, clock=lambda: now)
    lease = service.reserve_voucher(_CODE, _MAC, revision=1)
    service.finalize(lease, controller_grant_id="confirmed")
    with pytest.raises(VoucherRedemptionError, match="already authorized"):
        service.reserve_voucher(_CODE, _MAC, revision=1)
    with pytest.raises(VoucherDeviceLimitError):
        service.reserve_voucher(_CODE, _OTHER_MAC, revision=1)
    now += timedelta(hours=1)
    with pytest.raises(VoucherRedemptionError, match="expired"):
        service.reserve_voucher(_CODE, _OTHER_MAC, revision=1)


def test_cancel_after_finalization_flush_rolls_back_all_mutations(engine: Engine) -> None:
    """A cancelled finalization cannot escape the writer even after its SQL has run."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
    from captive_portal.services.captive_finalization import LeaseLost

    service = CaptiveAttemptService(engine)
    lease = service.reserve_voucher(_CODE, _MAC, revision=1)
    with pytest.raises(LeaseLost):
        service.finalize(lease, controller_grant_id="confirmed", cancelled=lambda: True)
    _untouched(engine)
    with Session(engine) as session:
        retained = session.get(AccessGrant, lease.id)
        assert retained is not None and retained.status == GrantStatus.PENDING
        assert retained.controller_grant_id is None
    service.release(lease.id)
    with pytest.raises(LeaseLost):
        service.finalize(lease, controller_grant_id="late")


@pytest.mark.parametrize("already_cancelled", [False, True])
def test_finalization_batch_preserves_cancellation_without_losing_sibling(
    engine: Engine, already_cancelled: bool
) -> None:
    """Keep cancellation effective after flush and commit only the live member's changes."""
    from captive_portal.models.audit_log import AuditLog
    from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
    from captive_portal.models.omada_guest_status import OmadaGuestStatus
    from captive_portal.persistence.omada_reload_repository import publish_guest_status
    from captive_portal.services.captive_finalization import AttemptFinalization, LeaseLost
    from captive_portal.services.captive_revoke_target import CaptiveRevokeTarget

    second_code = "ANOTHER1"
    with Session(engine) as session:
        session.add(Voucher(code=second_code, duration_minutes=30))
        session.commit()
    report = OmadaGuestStatus(
        settings_revision=1,
        runtime_generation="checked",
        state="applied",
        last_checked_utc=datetime.now(UTC),
    )
    assert publish_guest_status(engine, report, expected_token=None)
    service = CaptiveAttemptService(engine)
    target = CaptiveRevokeTarget(
        backend="legacy",
        base_url="https://controller.example.test",
        controller_id="0123456789ab",
        site_name="Default",
        verify_ssl=True,
    )
    first = service.reserve_voucher(_CODE, _MAC, revision=1, revoke_target=target)
    second = service.reserve_voucher(second_code, _OTHER_MAC, revision=1, revoke_target=target)
    cancelled = Event()
    if already_cancelled:
        cancelled.set()
    commits = 0
    confirmed_actors: list[str] = []

    def cancel_after_update(*args: object) -> None:
        """Cancel after a grant update has run, while it is still uncommitted."""
        if str(args[2]).startswith("UPDATE accessgrant"):
            cancelled.set()

    def count_commit(*_args: object) -> None:
        """Count durable commits attempted after the cancellation fence."""
        nonlocal commits
        commits += 1

    def finalization(grant: AccessGrant, actor: str) -> AttemptFinalization:
        """Build a confirmed result and audit row for this grant."""
        return AttemptFinalization(
            grant,
            "confirmed",
            success_audit=AuditLog(actor=actor, action="guest.authorize", outcome="success"),
            guest_evidence=(1, "checked"),
            can_confirm=lambda: True,
            on_confirmation=lambda: confirmed_actors.append(actor),
            cancelled=cancelled.is_set if grant.id == first.id else None,
        )

    event.listen(engine, "after_cursor_execute", cancel_after_update)
    event.listen(engine, "commit", count_commit)
    try:
        abandoned, confirmed = service.finalize_voucher_batch(
            [finalization(first, "one"), finalization(second, "two")]
        )
    finally:
        event.remove(engine, "after_cursor_execute", cancel_after_update)
        event.remove(engine, "commit", count_commit)
    assert cancelled.is_set()
    assert isinstance(abandoned, LeaseLost)
    assert isinstance(confirmed, AccessGrant) and confirmed.id == second.id
    assert commits == 1
    assert confirmed_actors == ["two"]
    _untouched(engine)
    with Session(engine) as session:
        pending = session.get(AccessGrant, first.id)
        active = session.get(AccessGrant, second.id)
        redeemed = session.get(Voucher, second_code)
        persisted = session.get(OmadaGuestStatus, 1)
        assert pending is not None and pending.status == GrantStatus.PENDING
        assert active is not None and active.status == GrantStatus.ACTIVE
        assert redeemed is not None and redeemed.redeemed_count == 1
        assert persisted is not None and persisted.access_confirmed
        assert [row.actor for row in session.scalars(select(AuditLog))] == ["two"]
        assert {job.id: job.expiry for job in session.scalars(select(CaptiveRevokeJob))} == {
            first.id: False,
            second.id: True,
        }


@pytest.mark.asyncio
async def test_failed_activation_commit_rejects_all_callers_and_retains_recovery(
    engine: Engine,
) -> None:
    """Report no successful activation when multiple confirmed grants fail to commit."""
    from captive_portal.models.audit_log import AuditLog
    from captive_portal.models.captive_revoke_job import CaptiveRevokeJob
    from captive_portal.services.captive_finalization import AttemptFinalization
    from captive_portal.services.captive_revoke_target import CaptiveRevokeTarget

    with Session(engine) as session:
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None
        voucher.max_devices = 2
        session.commit()
    target = CaptiveRevokeTarget(
        backend="legacy",
        base_url="https://controller.example.test",
        controller_id="0123456789ab",
        site_name="Default",
        verify_ssl=True,
    )
    service = CaptiveAttemptService(engine)
    grants = [
        service.reserve_voucher(_CODE, mac, revision=1, revoke_target=target)
        for mac in (_MAC, _OTHER_MAC)
    ]
    commits = 0

    def reject_commit(*_: object) -> None:
        """Fail after both local activations reached SQLite."""
        nonlocal commits
        commits += 1
        raise OperationalError("COMMIT", {}, RuntimeError("controlled failure"))

    monitor = GuestOmadaMonitor(engine, publish=False)
    event.listen(engine, "commit", reject_commit)
    try:
        async with monitor.captive_writer:
            callers = [
                asyncio.create_task(
                    monitor.voucher_finalizations.write(
                        AttemptFinalization(
                            grant,
                            "confirmed",
                            success_audit=AuditLog(
                                actor=grant.mac, action="guest.authorize", outcome="success"
                            ),
                        )
                    )
                )
                for grant in grants
            ]
            await asyncio.sleep(0)
            queued = tuple(monitor.voucher_finalizations._queue)
        _, pending = await asyncio.wait(callers, timeout=2)
        if pending:
            for job in queued:
                if not job.result.done():
                    job.result.set_exception(TimeoutError("Activation result was not delivered"))
            await asyncio.gather(*callers, return_exceptions=True)
            pytest.fail("Activation commit failure did not reach both callers")
        results = await asyncio.gather(*callers, return_exceptions=True)
    finally:
        event.remove(engine, "commit", reject_commit)
    assert commits == 1
    assert all(isinstance(outcome, OperationalError) for outcome in results)
    _untouched(engine)
    for grant in grants:
        service.release(grant.id, acknowledged=True)
    with Session(engine) as session:
        assert not session.scalars(select(AccessGrant)).all()
        assert not session.scalars(select(AuditLog)).all()
        jobs = session.scalars(select(CaptiveRevokeJob)).all()
        now = datetime.now(UTC)
        assert {job.id for job in jobs} == {grant.id for grant in grants}
        assert all(not job.expiry and job.due_utc.replace(tzinfo=UTC) <= now for job in jobs)


@pytest.mark.asyncio
async def test_cancelled_finalization_caller_signals_before_batch_commit(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Propagate a started finalization's cancellation without failing a live sibling."""
    from captive_portal.services.captive_finalization import AttemptFinalization

    second_code = "ANOTHER1"
    with Session(engine) as session:
        session.add(Voucher(code=second_code, duration_minutes=30))
        session.commit()
    service = CaptiveAttemptService(engine)
    first = service.reserve_voucher(_CODE, _MAC, revision=1)
    second = service.reserve_voucher(second_code, _OTHER_MAC, revision=1)
    loop = asyncio.get_running_loop()
    started = asyncio.Event()
    cancelled, resume = Event(), Event()
    finalize = CaptiveAttemptService.finalize_voucher_batch

    def held_batch(
        service: CaptiveAttemptService, requests: list[AttemptFinalization]
    ) -> list[AccessGrant | Exception]:
        """Hold both confirmed attempts until the caller has reached cancellation."""
        assert len(requests) == 2
        loop.call_soon_threadsafe(started.set)
        assert resume.wait(3)
        return finalize(service, requests)

    monkeypatch.setattr(CaptiveAttemptService, "finalize_voucher_batch", held_batch)
    monitor = GuestOmadaMonitor(engine, publish=False)
    async with monitor.captive_writer:
        caller = asyncio.create_task(
            monitor.voucher_finalizations.write(
                AttemptFinalization(first, "one", cancelled=cancelled.is_set),
                on_cancel=cancelled.set,
            )
        )
        sibling = asyncio.create_task(
            monitor.voucher_finalizations.write(AttemptFinalization(second, "two"))
        )
        await asyncio.sleep(0)
    try:
        await asyncio.wait_for(started.wait(), 2)
        caller.cancel()
        await asyncio.sleep(0)
        assert cancelled.is_set()
        assert not caller.done()
    finally:
        resume.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert (await asyncio.wait_for(sibling, 2)).status == GrantStatus.ACTIVE
    _untouched(engine)


def test_finalization_batch_keeps_evidence_after_stale_generation_lookup(engine: Engine) -> None:
    """A later stale generation lookup must not overwrite staged confirmation."""
    from captive_portal.models.omada_guest_status import OmadaGuestStatus
    from captive_portal.persistence.omada_reload_repository import publish_guest_status
    from captive_portal.services.captive_finalization import AttemptFinalization

    second_code = "ANOTHER1"
    with Session(engine) as session:
        session.add(Voucher(code=second_code, duration_minutes=30))
        session.commit()
    report = OmadaGuestStatus(
        settings_revision=1,
        runtime_generation="checked",
        state="applied",
        last_checked_utc=datetime.now(UTC),
    )
    assert publish_guest_status(engine, report, expected_token=None)
    service = CaptiveAttemptService(engine)
    first = service.reserve_voucher(_CODE, _MAC, revision=1)
    second = service.reserve_voucher(second_code, _OTHER_MAC, revision=1)
    finalizations = [
        AttemptFinalization(
            grant, "confirmed", guest_evidence=(1, generation), can_confirm=lambda: True
        )
        for grant, generation in [(first, "checked"), (second, "stale")]
    ]
    results = service.finalize_voucher_batch(finalizations)
    assert all(
        isinstance(grant, AccessGrant) and grant.status == GrantStatus.ACTIVE for grant in results
    )
    with Session(engine) as session:
        persisted = session.get(OmadaGuestStatus, 1)
        assert persisted is not None and persisted.access_confirmed


def test_cancel_while_reader_blocks_finalization_cannot_commit(engine: Engine) -> None:
    """Wait for a competing SQLite reader without crossing the cancellation fence."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
    from captive_portal.services.captive_finalization import LeaseLost

    service = CaptiveAttemptService(engine)
    lease = service.reserve_voucher(_CODE, _MAC, revision=1)
    waiting, cancelled = Event(), Event()

    def at_begin(_conn: Any, _cursor: Any, sql: str, *_args: Any) -> None:
        """Observe waiting for the finalization transaction's exclusive lock."""
        if sql == "BEGIN EXCLUSIVE":
            waiting.set()

    def at_commit(*_args: Any) -> None:
        """Observe a deferred lock attempt if finalization waits until commit."""
        waiting.set()

    with ThreadPoolExecutor(1) as pool, engine.connect() as reader:
        reader.exec_driver_sql("BEGIN")
        reader.execute(select(AccessGrant)).all()
        event.listen(engine, "before_cursor_execute", at_begin)
        event.listen(engine, "commit", at_commit)
        try:
            finalizing = pool.submit(
                service.finalize,
                lease,
                controller_grant_id="confirmed",
                cancelled=cancelled.is_set,
            )
            assert waiting.wait(3)
            cancelled.set()
            reader.rollback()
            with pytest.raises(LeaseLost):
                finalizing.result(timeout=3)
        finally:
            event.remove(engine, "before_cursor_execute", at_begin)
            event.remove(engine, "commit", at_commit)
    _untouched(engine)
    service.release(lease.id)


def test_voucher_preflight_distinguishes_live_lease_from_established_use(engine: Engine) -> None:
    """Keep transient conflicts out of the stable voucher eligibility checks."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
    from captive_portal.services.voucher_service import (
        VoucherDeviceLimitError,
        VoucherRedemptionError,
        VoucherService,
    )

    attempts = CaptiveAttemptService(engine)
    lease = attempts.reserve_voucher(_CODE, _MAC, revision=1)
    with Session(engine) as session:
        VoucherService(session).check_captive_eligibility(_CODE, _MAC)
    attempts.finalize(lease, controller_grant_id="confirmed")
    with Session(engine) as session:
        service = VoucherService(session)
        with pytest.raises(VoucherRedemptionError, match="already authorized"):
            service.check_captive_eligibility(_CODE, _MAC)
        with pytest.raises(VoucherDeviceLimitError, match="maximum"):
            service.check_captive_eligibility(_CODE, _OTHER_MAC)
        voucher = session.get(Voucher, _CODE)
        assert voucher is not None
        voucher.activated_utc = datetime.now(UTC) - timedelta(days=1)
        session.commit()
        with pytest.raises(VoucherRedemptionError, match="expired"):
            service.check_captive_eligibility(_CODE, _OTHER_MAC)
        voucher.status = VoucherStatus.REVOKED
        session.commit()
        with pytest.raises(VoucherRedemptionError, match="no longer valid"):
            service.check_captive_eligibility(_CODE, _OTHER_MAC)
