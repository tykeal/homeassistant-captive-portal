# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Serialize controller routing with the accepted revision's existing ciphertext."""

from pydantic import BaseModel, Field

from captive_portal.controllers.tp_omada.adapter_factory import OmadaBackend, OmadaRuntimeConfig
from captive_portal.controllers.tp_omada.openapi_adapter import OpenApiSiteCache
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.security.credential_encryption import decrypt_credential


class CaptiveRevokeTarget(BaseModel):
    """Pin the exact controller, selected backend, site, and device metadata."""

    backend: OmadaBackend
    base_url: str
    controller_id: str
    site_name: str
    openapi_site_id: str | None = None
    verify_ssl: bool
    login: str = ""
    encrypted_secret: str = Field(default="", repr=False)
    gateway_mac: str | None = None
    ap_mac: str | None = None
    vid: str | None = None
    ssid_name: str | None = None
    radio_id: str | None = None

    def with_credentials(self, config: OmadaConfig) -> "CaptiveRevokeTarget":
        """Copy the exact saved revision's credentials, without decrypting them."""
        if self.backend == "openapi":
            login, secret = config.client_id, config.encrypted_client_secret
        else:
            login, secret = config.username, config.encrypted_password
        return self.model_copy(update={"login": login.strip(), "encrypted_secret": secret})

    def runtime(self) -> OmadaRuntimeConfig:
        """Recover only the pinned backend; never fall back or adopt newer settings."""
        secret = decrypt_credential(self.encrypted_secret) if self.encrypted_secret else ""
        if self.backend == "openapi":
            cache = OpenApiSiteCache(site_name=self.site_name, site_id=self.openapi_site_id)
        else:
            cache = None
        return OmadaRuntimeConfig(
            selected_backend=self.backend,
            selection_reason="Pinned captive revocation",
            base_url=self.base_url,
            controller_id=self.controller_id,
            site_name=self.site_name,
            verify_ssl=self.verify_ssl,
            username=self.login if self.backend == "legacy" else "",
            password=secret if self.backend == "legacy" else "",
            client_id=self.login if self.backend == "openapi" else "",
            client_secret=secret if self.backend == "openapi" else "",
            site_cache=cache,
        )
