# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0
"""Legacy TP-Omada controller adapter for grant authorization and revocation."""

import math
from datetime import UTC, datetime
from typing import Any

from captive_portal.controllers.tp_omada.authorization_reply import (
    require_authorization,
    require_legacy_revocation,
)
from captive_portal.controllers.tp_omada.legacy_client import (
    OmadaLegacyClient,
)


class OmadaLegacyAdapter:
    """Legacy adapter for TP-Omada controller operations.

    Attributes:
        client: OmadaLegacyClient instance for HTTP communication
        site_id: Omada site identifier (e.g., "Default")
    """

    def __init__(self, client: OmadaLegacyClient, site_id: str = "Default") -> None:
        """Initialize Omada adapter.

        Args:
            client: Initialized OmadaLegacyClient
            site_id: Omada site identifier (default: "Default")
        """
        self.client = client
        self.site_id = site_id

    async def _post_with_managed_client(
        self,
        endpoint: str,
        payload: dict[str, Any],
        *,
        authorize: bool = False,
    ) -> dict[str, Any]:
        """POST to the legacy client, opening a request-local session if needed.

        Args:
            endpoint: Legacy controller endpoint.
            payload: JSON payload.
            authorize: Send a captive write without automatic replay.

        Returns:
            Parsed legacy controller response.
        """
        post = self.client.post_authorization if authorize else self.client.post_with_retry
        active_client = getattr(self.client, "_client", None)
        if active_client is not None and not getattr(active_client, "is_closed", False):
            return await post(endpoint, payload)
        async with self.client:
            return await post(endpoint, payload)

    @staticmethod
    def _apply_auth_mode_params(
        payload: dict[str, Any],
        *,
        gateway_mac: str | None = None,
        ap_mac: str | None = None,
        vid: str | None = None,
        ssid_name: str | None = None,
        radio_id: str | None = None,
    ) -> None:
        """Apply Gateway or EAP auth-mode parameters to a payload.

        Gateway auth mode takes precedence over EAP.

        Args:
            payload: Mutable dict to extend in-place.
            gateway_mac: Gateway MAC for Gateway auth mode.
            ap_mac: Access point MAC for EAP auth mode.
            vid: VLAN ID for Gateway auth mode.
            ssid_name: SSID name for EAP auth mode.
            radio_id: Radio identifier for EAP auth mode.
        """
        if gateway_mac:
            payload["gatewayMac"] = gateway_mac
            payload["vid"] = vid or ""
        elif ap_mac:
            payload["apMac"] = ap_mac
            if ssid_name:
                payload["ssidName"] = ssid_name
            if radio_id:
                payload["radioId"] = radio_id

    async def authorize(
        self,
        mac: str,
        expires_at: datetime,
        upload_limit_kbps: int = 0,
        download_limit_kbps: int = 0,
        gateway_mac: str | None = None,
        ap_mac: str | None = None,
        ssid_name: str | None = None,
        radio_id: str | None = None,
        vid: str | None = None,
    ) -> dict[str, Any]:
        """Authorize device on controller with expiration time.

        Builds the payload conditionally for Gateway or EAP auth:
        - Gateway auth: includes ``gatewayMac`` and ``vid``
        - EAP auth: includes ``apMac``, ``ssidName``, ``radioId``

        The ``expires_at`` timestamp is converted to an authorization
        duration in milliseconds (relative to now) for the Omada payload.

        Args:
            mac: Device MAC address (AA:BB:CC:DD:EE:FF format)
            expires_at: Grant expiration timestamp (UTC).
                Converted to a duration in milliseconds for the
                controller.
            upload_limit_kbps: Upload bandwidth limit in kbps (0 = unlimited)
            download_limit_kbps: Download bandwidth limit in kbps (0 = unlimited)
            gateway_mac: Gateway MAC for Gateway auth mode
            ap_mac: Access point MAC for EAP auth mode
            ssid_name: SSID name for EAP auth mode
            radio_id: Radio identifier for EAP auth mode
            vid: VLAN ID for Gateway auth mode

        Returns:
            dict with keys:
                - grant_id: Controller-assigned grant identifier
                - status: Confirmed active status
                - mac: Echo of authorized MAC

        Raises:
            OmadaClientError: On controller errors
        """
        # Calculate authorization duration in milliseconds
        now = datetime.now(UTC)
        expires_at_utc = (
            expires_at.replace(tzinfo=UTC)
            if expires_at.tzinfo is None
            else expires_at.astimezone(UTC)
        )
        duration_ms = max(math.ceil((expires_at_utc - now).total_seconds() * 1000), 0)

        payload: dict[str, Any] = {
            "clientMac": mac,
            "site": self.site_id,
            "time": duration_ms,
            "authType": 4,  # External portal auth type
        }

        self._apply_auth_mode_params(
            payload,
            gateway_mac=gateway_mac,
            ap_mac=ap_mac,
            vid=vid,
            ssid_name=ssid_name,
            radio_id=radio_id,
        )

        # Only include bandwidth limits when non-zero
        if upload_limit_kbps:
            payload["upKbps"] = upload_limit_kbps
        if download_limit_kbps:
            payload["downKbps"] = download_limit_kbps

        endpoint = f"/{self.client.controller_id}/api/v2/hotspot/extPortal/auth"
        response = await self._post_with_managed_client(endpoint, payload, authorize=True)
        result = require_authorization(response)
        grant_id = result.get("clientId")
        return {
            "grant_id": grant_id if isinstance(grant_id, str) and grant_id else mac,
            "status": "active",
            "mac": mac,
        }

    async def revoke(
        self,
        mac: str,
        grant_id: str | None = None,
        gateway_mac: str | None = None,
        ap_mac: str | None = None,
        vid: str | None = None,
        ssid_name: str | None = None,
        radio_id: str | None = None,
        *,
        require_confirmation: bool = False,
    ) -> dict[str, Any]:
        """Revoke device authorization by re-authorizing with minimal duration.

        The Omada controller does not expose a dedicated deauth endpoint.
        Instead, revocation is performed by re-authorizing the client with
        ``time=1`` (1 ms), which expires the session immediately.

        Args:
            mac: Device MAC address
            grant_id: Optional controller grant ID (unused)
            gateway_mac: Gateway MAC for Gateway auth mode
            ap_mac: Access point MAC for EAP auth mode
            vid: VLAN ID for Gateway auth mode
            ssid_name: SSID name for EAP auth mode
            radio_id: Radio identifier for EAP auth mode
            require_confirmation: Use one-shot legacy reauthorization and verify the reply.

        Returns:
            dict with keys:
                - success: Whether revoke succeeded
                - mac: Echo of revoked MAC

        Raises:
            OmadaClientError: On controller errors
            OmadaRetryExhaustedError: If retries exhausted
        """
        payload: dict[str, Any] = {
            "clientMac": mac,
            "site": self.site_id,
            "time": 1,  # 1 ms — expires immediately
            "authType": 4,
        }

        self._apply_auth_mode_params(
            payload,
            gateway_mac=gateway_mac,
            ap_mac=ap_mac,
            vid=vid,
            ssid_name=ssid_name,
            radio_id=radio_id,
        )

        endpoint = f"/{self.client.controller_id}/api/v2/hotspot/extPortal/auth"
        reply = await self._post_with_managed_client(
            endpoint, payload, authorize=require_confirmation
        )
        if require_confirmation:
            require_legacy_revocation(reply)
        return {"success": True, "mac": mac}

    async def update(
        self, mac: str, expires_at: datetime, grant_id: str | None = None
    ) -> dict[str, Any]:
        """Update existing grant expiration time.

        Args:
            mac: Device MAC address
            expires_at: New expiration timestamp (UTC)
            grant_id: Optional controller grant ID (unused, for signature compatibility)

        Returns:
            dict with updated grant info

        Raises:
            OmadaClientError: On controller errors
        """
        # TP-Omada typically requires re-authorization to extend
        # (no separate update endpoint documented)
        return await self.authorize(mac, expires_at)

    async def get_status(self, mac: str) -> dict[str, Any]:
        """Get current authorization status for device.

        Args:
            mac: Device MAC address

        Returns:
            dict with keys:
                - mac: Device MAC
                - authorized: Whether currently authorized
                - remaining_seconds: Optional remaining time (if available)

        Note:
            This uses the ``/{controller_id}/api/v2/hotspot/extPortal/session``
            endpoint.  May not be supported by all Omada versions.
        """
        payload = {"clientMac": mac, "site": self.site_id}

        try:
            endpoint = f"/{self.client.controller_id}/api/v2/hotspot/extPortal/session"
            response = await self._post_with_managed_client(endpoint, payload)
            result = response.get("result", {})
            return {
                "mac": mac,
                "authorized": result.get("authorized", False),
                "remaining_seconds": result.get("remainingTime", 0),
            }
        except Exception:  # noqa: BLE001
            # Session endpoint may not exist on all versions
            return {"mac": mac, "authorized": False, "remaining_seconds": 0}


OmadaAdapter = OmadaLegacyAdapter
