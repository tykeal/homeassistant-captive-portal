# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Check account response shape, authorization and preparse validation."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from sqlmodel import Session, select

from captive_portal.models.admin_user import AdminRole
from captive_portal.models.audit_log import AuditLog
from captive_portal.security import password_hashing
from tests.integration.admin_account_harness import ACCOUNTS, account_listener, staff_client

_FIELDS = {"id", "username", "email", "role", "active", "last_login_utc"}


@pytest.mark.asyncio
async def test_accounts_openapi_matches_guarded_json_contract(tmp_path: Path) -> None:
    """Keep the request fields, public DTO, and safe failures visible to API clients."""
    async with account_listener(tmp_path / "accounts-openapi.sqlite", {}) as (admin, _):
        openapi = admin.app.openapi()
        schemas = openapi["components"]["schemas"]
        create = schemas["AdminAccountCreate"]
        assert create["additionalProperties"] is False
        assert (
            set(create["required"])
            == set(create["properties"])
            == {"username", "email", "role", "password"}
        )
        dto = schemas["AdminAccountResponse"]
        assert (
            set(dto["required"])
            == set(dto["properties"])
            == {"id", "username", "email", "role", "active", "last_login_utc"}
        )
        assert set(schemas["AdminRole"]["enum"]) == {"viewer", "auditor", "operator", "admin"}
        paths = openapi["paths"]
        listing = paths[ACCOUNTS]["get"]["responses"]
        assert set(listing) == {"200", "401", "403", "503"}
        posted = paths[ACCOUNTS]["post"]["responses"]
        assert set(posted) == {"201", "401", "403", "409", "413", "422", "503"}
        item = paths[f"{ACCOUNTS}/{{admin_id}}"]
        assert set(item["patch"]["responses"]) == {"200", "401", "403", "404", "409", "422", "503"}
        assert set(item["delete"]["responses"]) == {"204", "401", "403", "404", "409", "422", "503"}
        assert (
            "requestBody" not in item["delete"]
            and "content" not in item["delete"]["responses"]["204"]
        )
        assert posted["422"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/AccountErrorResponse"
        }
        assert set(schemas["AccountErrorResponse"]["properties"]) == {"detail"}


@pytest.mark.asyncio
async def test_edit_openapi_fields_are_optional_and_nonnull(tmp_path: Path) -> None:
    """Keep clients' schema consistent with the accepted partial-edit contract."""
    async with account_listener(tmp_path / "schema.sqlite", {}) as (admin, _):
        schema = admin.app.openapi()["components"]["schemas"]["AdminAccountUpdate"]
    assert schema["minProperties"] == 1
    assert schema["additionalProperties"] is False
    assert not schema.get("required")
    assert set(schema["properties"]) == {"email", "role", "active"}
    assert all(
        "default" not in field and "anyOf" not in field for field in schema["properties"].values()
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
async def test_create_json_is_bounded_before_decoding(
    tmp_path: Path, root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Admit exactly 1 MiB, but never hash or decode larger or CSRF-denied input."""
    async with (
        account_listener(tmp_path / "envelope.sqlite", {"willow": AdminRole.ADMIN}) as (admin, _),
        staff_client(admin, "willow", root=root) as client,
    ):
        password = "suede mountain cabinet"
        body = json.dumps(
            {
                "username": "brook",
                "email": "brook@example.com",
                "role": "viewer",
                "password": password,
            }
        ).encode()
        padded = body.ljust(1_048_576)
        calls = 0
        real_hash = password_hashing.hash_password

        def count_hash(candidate: str) -> str:
            """Record candidate work without retaining secret input."""
            nonlocal calls
            calls += 1
            return real_hash(candidate)

        async def oversized() -> AsyncIterator[bytes]:
            """Stream malformed JSON beyond the limit without a declared length."""
            yield b"?" * 1_048_576
            yield b"?"

        monkeypatch.setattr(password_hashing, "hash_password", count_hash)
        url = f"{root}{ACCOUNTS}"
        headers = {"Content-Type": "application/json"}
        csrf = await client.post(url, headers={**headers, "X-CSRF-Token": ""}, content=padded)
        malformed = await client.post(url, headers=headers, content=body[:-1])
        declared = await client.post(
            url, headers={**headers, "Content-Length": "1048577"}, content=b"?"
        )
        streamed = await client.post(url, headers=headers, content=oversized())
        assert [
            csrf.status_code,
            malformed.status_code,
            declared.status_code,
            streamed.status_code,
        ] == [
            403,
            422,
            413,
            413,
        ]
        assert calls == 0
        for result in (csrf, malformed, declared, streamed):
            assert result.headers["cache-control"] == "no-store"
            assert password not in result.text
        accepted = await client.post(url, headers=headers, content=padded)
        assert accepted.status_code == 201 and calls == 1
        with Session(admin.app.state.db_engine) as db:
            audits = db.exec(
                select(AuditLog).where(AuditLog.action == "admin.account.create")
            ).all()
            assert len(audits) == 5
            assert all(row.actor == "willow" for row in audits)
            assert all(password not in str(row.meta) for row in audits)


@pytest.mark.asyncio
async def test_accounts_listing_create_and_strict_edit(tmp_path: Path) -> None:
    """Sort account records and reject invalid edits without partial mutation."""
    roles = {"willow": AdminRole.ADMIN, "amber": AdminRole.AUDITOR}
    async with (
        account_listener(tmp_path / "contract.sqlite", roles) as (admin, ids),
        staff_client(admin, "willow") as client,
    ):
        listing = await client.get(ACCOUNTS)
        assert listing.status_code == 200
        assert listing.headers.get("Cache-Control") == "no-store"
        payload = listing.json()
        assert [row["username"] for row in payload] == ["amber", "willow"]
        assert all(set(row) == _FIELDS for row in payload)
        assert payload[0]["last_login_utc"] is None
        assert payload[1]["last_login_utc"].endswith("Z")
        creation = {
            "username": "brook",
            "email": "brook@example.com",
            "password": "suede mountain cabinet",
        }
        assert (await client.post(ACCOUNTS, json=creation)).status_code == 422
        assert (
            await client.post(ACCOUNTS, json={**creation, "role": "viewer", "username": " "})
        ).status_code == 422
        assert (
            await client.post(
                ACCOUNTS, json={**creation, "role": "viewer", "email": f"brook@{'a' * 253}.com"}
            )
        ).status_code == 422
        created = await client.post(ACCOUNTS, json={**creation, "role": "viewer"})
        assert created.status_code == 201 and set(created.json()) == _FIELDS
        assert created.json()["active"]
        location = f"{ACCOUNTS}/{ids['amber']}"
        for body in (
            {},
            {"active": "false"},
            {"active": None},
            {"email": None},
            {"role": None},
            {"username": None},
            {"password": None},
            {"email": "replaced@example.com", "password": "synthetic-sentinel"},
        ):
            denied = await client.patch(location, json=body)
            assert denied.status_code == 422 and "synthetic-sentinel" not in denied.text
        assert (await client.get(ACCOUNTS)).json()[0]["email"] == "amber@example.com"
        new_path = f"{ACCOUNTS}/{created.json()['id']}"
        denied = await client.request("DELETE", new_path, content=b"{}")
        assert denied.status_code == 422
        assert (
            await client.patch(f"{ACCOUNTS}/not-a-uuid", json={"active": False})
        ).status_code == 422
        deleted = await client.delete(new_path)
        assert deleted.status_code == 204 and deleted.content == b""
        assert (await client.patch(new_path, json={"role": "operator"})).status_code == 404
        assert (await client.delete(new_path)).status_code == 404
        assert (
            await client.patch(location, json={"email": "willow@example.com"})
        ).status_code == 409
        for token in ("", "not a valid token"):
            denied = await client.patch(
                location, json={"active": False}, headers={"X-CSRF-Token": token}
            )
            assert denied.status_code == 403
        issued = client.headers["X-CSRF-Token"]
        duplicate = [("X-CSRF-Token", issued), ("X-CSRF-Token", issued)]
        denied = await client.patch(location, json={"active": False}, headers=duplicate)
        assert denied.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("role", [AdminRole.VIEWER, AdminRole.OPERATOR, AdminRole.AUDITOR])
async def test_non_admin_has_no_accounts_access(tmp_path: Path, role: AdminRole) -> None:
    """List and write authorization precede target lookup and response details."""
    async with account_listener(
        tmp_path / "account-role.sqlite", {"birch": role, "willow": AdminRole.ADMIN}
    ) as (admin, ids):
        assert (await admin.client.get(ACCOUNTS)).status_code == 401
        async with staff_client(admin, "birch") as client:
            assert (await client.get(ACCOUNTS)).status_code == 403
            assert (await client.post(ACCOUNTS, json={})).status_code == 403
            assert (await client.patch(f"{ACCOUNTS}/{ids['willow']}", json={})).status_code == 403
            assert (await client.delete(f"{ACCOUNTS}/{ids['willow']}")).status_code == 403
