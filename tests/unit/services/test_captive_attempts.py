# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Use competing SQLite writer connections to exercise captive attempt leases."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from typing import Any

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
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService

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
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService, LeaseLost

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


def test_finalize_rechecks_reduced_voucher_capacity(engine: Engine) -> None:
    """Only one lease may finalize after the operator reduces its voucher's limit."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService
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
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService, LeaseLost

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


def test_cancel_while_reader_blocks_finalization_cannot_commit(engine: Engine) -> None:
    """Wait for a competing SQLite reader without crossing the cancellation fence."""
    from captive_portal.services.captive_attempt_service import CaptiveAttemptService, LeaseLost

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
