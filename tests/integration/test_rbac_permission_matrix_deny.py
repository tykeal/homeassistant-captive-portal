# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""RBAC deny tests confirming forbidden responses for unauthorized roles.

Each test has a docstring for interrogate coverage.
"""

from fastapi.testclient import TestClient

from captive_portal.app import create_app

app = create_app()
client = TestClient(app)


def test_grants_list_requires_a_current_session() -> None:
    """Without a session the protected placeholder does not return grants."""
    r = client.get("/grants")
    assert r.status_code == 403
    body = r.json()
    assert body["detail"]["code"] == "RBAC_FORBIDDEN"


def test_grants_list_does_not_use_role_header() -> None:
    """A role header does not substitute for a current staff principal."""
    r = client.get("/grants", headers={"X-Role": "admin"})
    assert r.status_code == 403
    assert r.json()["detail"]["code"] == "RBAC_FORBIDDEN"
