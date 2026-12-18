# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Verify the self-service password rotation contract on the real admin listener."""

import json
from collections.abc import AsyncIterator
from pathlib import Path

import pytest
from starlette.requests import Request

from captive_portal.models.admin_user import AdminRole
from captive_portal.security import password_hashing
from tests.integration.admin_account_harness import STAFF_FIXTURE, account_listener, staff_client
from tests.integration.omada_reload_harness import listeners

PASSWORD_API = "/api/admin/auth/password"
NEW_PASSWORD = "suede mountain cabinet"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("password", "allowed"),
    [
        ("sage river moo", False),
        ("sage river moon", True),
        ("  Héllo woodland snow " * 4, True),
        ("🦉" * 128, True),
        ("🦉" * 129, False),
        ("long password\rhere", False),
        ("long password\nhere", False),
        ("long password\x00here", False),
        ("123456789012345", False),
        (" WILLOW@EXAMPLE.COM ", False),
    ],
)
async def test_new_password_policy_parity(tmp_path: Path, password: str, allowed: bool) -> None:
    """Enforce the same new-value policy across bootstrap, creation, and rotation."""
    data = {"username": "willow", "email": "willow@example.com", "password": password}
    async with listeners(tmp_path / "policy-bootstrap.sqlite") as (empty, _):
        setup = await empty.client.post("/api/admin/auth/bootstrap", json=data)
        assert setup.status_code == (201 if allowed else 422)
    async with (
        account_listener(
            tmp_path / "policy-staff.sqlite", {"cedar": AdminRole.ADMIN, "willow": AdminRole.VIEWER}
        ) as (
            admin,
            _,
        ),
        staff_client(admin, "cedar") as creator,
        staff_client(admin, "willow") as rotator,
    ):
        # Use a distinct identifier for creation except when testing contextual rejection.
        contextual = password == " WILLOW@EXAMPLE.COM "
        create = data if contextual else {**data, "username": "alder", "email": "alder@example.com"}
        added = await creator.post("/api/admin/accounts", json={**create, "role": "viewer"})
        rotated = await rotator.post(
            PASSWORD_API, json={"current_password": STAFF_FIXTURE, "new_password": password}
        )
        assert added.status_code == (201 if allowed else 422)
        assert rotated.status_code == (204 if allowed else 422)
        if not allowed:
            assert (
                setup.json()
                == added.json()
                == rotated.json()
                == {"detail": "Choose a password that meets the new-password requirements."}
            )


@pytest.mark.asyncio
async def test_password_openapi_matches_guarded_json_contract(tmp_path: Path) -> None:
    """Document only the two passwords and the redacted response envelope."""
    async with account_listener(tmp_path / "password-openapi.sqlite", {}) as (admin, _):
        openapi = admin.app.openapi()
        schemas = openapi["components"]["schemas"]
        path = openapi["paths"][PASSWORD_API]["post"]
        assert path["requestBody"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/PasswordChangeRequest"
        }
        request = schemas["PasswordChangeRequest"]
        assert request["additionalProperties"] is False
        assert (
            set(request["required"])
            == set(request["properties"])
            == {
                "current_password",
                "new_password",
            }
        )
        responses = path["responses"]
        assert set(responses) == {"204", "401", "403", "409", "413", "422", "429", "503"}
        assert "content" not in responses["204"]
        assert responses["204"]["headers"]["Cache-Control"]["schema"]["const"] == "no-store"
        assert responses["429"]["headers"]["Retry-After"]["schema"]["minimum"] == 1
        assert responses["422"]["content"]["application/json"]["schema"] == {
            "$ref": "#/components/schemas/AccountErrorResponse"
        }


@pytest.mark.asyncio
async def test_rotation_contract_checks_session_csrf_and_exact_fields(tmp_path: Path) -> None:
    """Only an authenticated staff member can rotate their own password."""
    data = {"current_password": STAFF_FIXTURE, "new_password": NEW_PASSWORD}
    roles = {"willow": AdminRole.VIEWER, "cedar": AdminRole.ADMIN}
    async with account_listener(tmp_path / "rotation-contract.sqlite", roles) as (admin, ids):
        unauthenticated = await admin.client.post(PASSWORD_API, json=data)
        assert unauthenticated.status_code == 401
        assert unauthenticated.json() == {"detail": "Authentication required"}
        async with staff_client(admin, "willow") as client:
            csrf = await client.post(PASSWORD_API, json=data, headers={"X-CSRF-Token": "bad-token"})
            assert csrf.status_code == 403
            assert csrf.json() == {"detail": "Invalid CSRF token. Reload and try again."}
            for body in (
                {},
                {"current_password": None, "new_password": NEW_PASSWORD},
                {**data, "account_id": str(ids["cedar"])},
                {**data, "confirmation": NEW_PASSWORD},
            ):
                denied = await client.post(PASSWORD_API, json=body)
                assert denied.status_code == 422
                assert denied.json() == {
                    "detail": "Invalid account request. Check the submitted fields."
                }
            for patch, detail in (
                ({"current_password": "wrong synthetic value"}, "Current password is incorrect."),
                (
                    {"new_password": STAFF_FIXTURE},
                    "Choose a password different from your current password.",
                ),
                (
                    {"new_password": "short"},
                    "Choose a password that meets the new-password requirements.",
                ),
            ):
                denied = await client.post(PASSWORD_API, json={**data, **patch})
                assert denied.status_code == 422 and denied.json() == {"detail": detail}
                assert denied.headers["cache-control"] == "no-store"
                assert STAFF_FIXTURE not in denied.text and NEW_PASSWORD not in denied.text
            rotated = await client.post(PASSWORD_API, json=data)
            assert rotated.status_code == 204 and not rotated.content
            assert rotated.headers["cache-control"] == "no-store"
            assert "session_id" not in client.cookies and "csrftoken" not in client.cookies
            assert len(rotated.headers.get_list("set-cookie")) == 2
        async with staff_client(admin, "cedar") as peer:
            assert (await peer.get("/api/grants/")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("root", ["", "/api/hassio_ingress/disposable"])
async def test_rotation_credential_body_limit(
    tmp_path: Path, root: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Apply the inclusive credential limit before decoding under either listener path."""
    data = {"current_password": STAFF_FIXTURE, "new_password": NEW_PASSWORD}
    body = json.dumps(data).encode().ljust(1_048_576)

    async def oversized() -> AsyncIterator[bytes]:
        """Send a chunked body immediately beyond the inclusive limit."""
        yield body
        yield b" "

    async with (
        account_listener(tmp_path / "rotation-size.sqlite", {"willow": AdminRole.ADMIN}) as (
            admin,
            _,
        ),
        staff_client(admin, "willow", root=root) as client,
    ):
        address = f"{root}{PASSWORD_API}"
        headers = {"Content-Type": "application/json"}
        parsed = verified = 0
        parse_json = Request.json
        verify_password = password_hashing.verify_password

        async def count_json(request: Request) -> object:
            """Record decoder admission without inspecting credential values."""
            nonlocal parsed
            parsed += 1
            return await parse_json(request)

        def count_verify(candidate: str, stored_hash: str) -> bool:
            """Record verification admission without retaining credentials."""
            nonlocal verified
            verified += 1
            return verify_password(candidate, stored_hash)

        monkeypatch.setattr(Request, "json", count_json)
        monkeypatch.setattr(password_hashing, "verify_password", count_verify)
        declared = await client.post(address, headers={**headers, "Content-Length": "1048577"})
        streamed = await client.post(address, headers=headers, content=oversized())
        assert (parsed, verified) == (0, 0)
        malformed = await client.post(address, headers=headers, content=b'{"new_password":"private')
        exact = await client.post(address, headers=headers, content=body)
        assert (parsed, verified) == (2, 1)
        assert [response.status_code for response in (declared, streamed, malformed, exact)] == [
            413,
            413,
            422,
            204,
        ]
        assert all(
            response.headers["cache-control"] == "no-store"
            for response in (declared, streamed, malformed, exact)
        )
        assert "private" not in malformed.text
