# SPDX-FileCopyrightText: 2025 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Performance tests for admin list operations scaling."""

import statistics
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from captive_portal.models.access_grant import AccessGrant
from captive_portal.models.admin_user import AdminRole, AdminUser
from captive_portal.persistence.database import get_session
from captive_portal.security.password_hashing import hash_password

if TYPE_CHECKING:
    from httpx import AsyncClient


@pytest.mark.asyncio
@pytest.mark.performance
async def test_admin_grants_list_500_grants_p95(async_client: "AsyncClient") -> None:
    """
    Benchmark admin grants list with 500 grants.

    Performance target: p95 <= 1500ms
    """
    # GIVEN: Admin user and 500 grants
    session = next(get_session())
    try:
        # Create admin user
        admin = AdminUser(
            username="list_benchmark_admin",
            password_hash=hash_password("benchmark_password"),
            email="list_benchmark_admin@test.local",
            role=AdminRole.ADMIN,
            created_utc=datetime.now(UTC),
        )
        session.add(admin)
        session.flush()

        # Create 500 access grants
        base_time = datetime.now(UTC)
        for i in range(500):
            grant = AccessGrant(
                device_id=f"device_{i:04d}",
                mac=f"AA:BB:CC:DD:EE:{i % 256:02X}",
                start_utc=base_time - timedelta(hours=i % 24),
                end_utc=base_time + timedelta(hours=24 - (i % 12)),
            )
            session.add(grant)
        session.commit()
    finally:
        session.close()

    # WHEN: Measuring grants list latency
    async def fetch_grants_list() -> float:
        """Fetch grants list and return latency in milliseconds."""
        # Login first
        client = async_client
        login_response = await client.post(
            "/api/admin/auth/login",
            json={
                "username": "list_benchmark_admin",
                "password": "benchmark_password",
            },
        )
        assert login_response.status_code == 200

        # Measure list operation
        start = time.perf_counter()
        response = await client.get("/api/grants/")
        assert response.status_code == 200
        elapsed = time.perf_counter() - start

        return elapsed * 1000  # Convert to milliseconds

    # Run benchmark (20 samples)
    latencies = [await fetch_grants_list() for _ in range(20)]

    # THEN: Calculate percentiles
    latencies_sorted = sorted(latencies)
    p50 = statistics.median(latencies_sorted)
    p95_index = int(len(latencies_sorted) * 0.95)
    p95 = latencies_sorted[p95_index]
    p99_index = int(len(latencies_sorted) * 0.99)
    p99 = latencies_sorted[p99_index]

    print("\nAdmin Grants List Benchmark (500 grants):")  # noqa: T201
    print(f"  Samples: {len(latencies)}")  # noqa: T201
    print(f"  p50: {p50:.2f}ms")  # noqa: T201
    print(f"  p95: {p95:.2f}ms (target: <=1500ms)")  # noqa: T201
    print(f"  p99: {p99:.2f}ms")  # noqa: T201

    # Assert against baseline
    assert p95 <= 1500.0, f"Admin grants list p95 latency {p95:.2f}ms exceeds 1500ms target"


@pytest.mark.asyncio
@pytest.mark.performance
async def test_admin_vouchers_list_200_vouchers_p95(
    async_client: "AsyncClient",
) -> None:
    """Benchmark admin vouchers HTML list with 200 vouchers.

    Performance target: p95 <= 1500ms for the HTML UI endpoint.
    Note: This measures /admin/vouchers/ (HTML rendering + template),
    not the JSON API endpoint.
    """
    # GIVEN: Admin user and 200 vouchers
    from captive_portal.models.voucher import Voucher

    session = next(get_session())
    try:
        # Create admin user
        admin = AdminUser(
            username="voucher_list_admin",
            password_hash=hash_password("benchmark_password"),
            email="voucher_list_admin@test.local",
            role=AdminRole.ADMIN,
            created_utc=datetime.now(UTC),
        )
        session.add(admin)
        session.flush()

        # Create 200 vouchers
        for i in range(200):
            voucher = Voucher(
                code=f"VLIST{i:05d}",
                duration_minutes=60 + (i % 1440),  # 1 hour to 1 day
            )
            session.add(voucher)
        session.commit()
    finally:
        session.close()

    # WHEN: Measuring vouchers list latency
    # Login once before benchmark to avoid session accumulation
    login_response = await async_client.post(
        "/api/admin/auth/login",
        json={
            "username": "voucher_list_admin",
            "password": "benchmark_password",
        },
    )
    assert login_response.status_code == 200

    async def fetch_vouchers_list() -> float:
        """Fetch vouchers list and return latency in milliseconds."""
        start = time.perf_counter()
        response = await async_client.get("/admin/vouchers/")
        assert response.status_code == 200
        elapsed = time.perf_counter() - start
        return elapsed * 1000

    # Run benchmark (20 samples)
    latencies = [await fetch_vouchers_list() for _ in range(20)]

    # THEN: Calculate percentiles
    latencies_sorted = sorted(latencies)
    p50 = statistics.median(latencies_sorted)
    p95_index = int(len(latencies_sorted) * 0.95)
    p95 = latencies_sorted[p95_index]

    print("\nAdmin Vouchers List Benchmark (200 vouchers):")  # noqa: T201
    print(f"  Samples: {len(latencies)}")  # noqa: T201
    print(f"  p50: {p50:.2f}ms")  # noqa: T201
    print(f"  p95: {p95:.2f}ms (target: <=1500ms)")  # noqa: T201

    assert p95 <= 1500.0, f"Admin vouchers list p95 latency {p95:.2f}ms exceeds 1500ms target"


@pytest.mark.asyncio
@pytest.mark.performance
async def test_admin_voucher_create_p95(
    async_client: "AsyncClient",
) -> None:
    """
    Benchmark admin voucher creation endpoint.

    Performance target: p95 <= 800ms
    """
    # GIVEN: Admin user
    session = next(get_session())
    try:
        admin = AdminUser(
            username="voucher_create_admin",
            password_hash=hash_password("benchmark_password"),
            email="voucher_create_admin@test.local",
            role=AdminRole.ADMIN,
            created_utc=datetime.now(UTC),
        )
        session.add(admin)
        session.commit()
    finally:
        session.close()

    # Login once
    client = async_client
    login_response = await client.post(
        "/api/admin/auth/login",
        json={
            "username": "voucher_create_admin",
            "password": "benchmark_password",
        },
    )
    assert login_response.status_code == 200
    csrf_token = login_response.json()["csrf_token"]
    client.cookies.set("csrftoken", csrf_token)

    # WHEN: Measuring voucher creation latency
    async def create_voucher() -> float:
        """Create a voucher and return latency in milliseconds."""
        start = time.perf_counter()
        response = await client.post(
            "/admin/vouchers/bulk-create",
            data={"csrf_token": csrf_token, "duration_minutes": "60", "count": "1"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        elapsed = time.perf_counter() - start

        return elapsed * 1000

    # Run benchmark (20 samples)
    latencies = [await create_voucher() for _ in range(20)]

    # THEN: Calculate percentiles
    latencies_sorted = sorted(latencies)
    p50 = statistics.median(latencies_sorted)
    p95_index = int(len(latencies_sorted) * 0.95)
    p95 = latencies_sorted[p95_index]

    print("\nAdmin Voucher Create Benchmark:")  # noqa: T201
    print(f"  Samples: {len(latencies)}")  # noqa: T201
    print(f"  p50: {p50:.2f}ms")  # noqa: T201
    print(f"  p95: {p95:.2f}ms (target: <=800ms)")  # noqa: T201

    assert p95 <= 800.0, f"Admin voucher create p95 latency {p95:.2f}ms exceeds 800ms target"
