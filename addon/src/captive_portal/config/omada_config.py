# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Shared Omada controller configuration builder.

Centralises the auto-discovery and config-dict construction that both
the admin and guest lifespans need so the logic lives in exactly one
place.
"""

from __future__ import annotations

import asyncio
import logging
import re
from contextlib import nullcontext

from cryptography.fernet import InvalidToken

from captive_portal.controllers.tp_omada.adapter_factory import (
    OmadaBackendSelectionError,
    OmadaRuntimeConfig,
    OmadaSelectionInput,
    select_checked_omada_backend,
    select_omada_backend,
)
from captive_portal.models.omada_config import OmadaConfig
from captive_portal.security.credential_encryption import decrypt_credential

_CONTROLLER_ID_PATTERN = re.compile(r"^[a-fA-F0-9]{12,64}$")


def _validate_controller_id(controller_id: str) -> str:
    """Validate controller ID is a safe hex string.

    Args:
        controller_id: Raw controller ID value.

    Returns:
        Stripped, validated controller ID.

    Raises:
        ValueError: If the ID does not match the expected hex pattern.
    """
    stripped = controller_id.strip()
    if not _CONTROLLER_ID_PATTERN.match(stripped):
        raise ValueError(f"Invalid controller ID format: expected hex string, got '{stripped}'")
    return stripped


async def build_omada_config(
    config: OmadaConfig,
    logger: logging.Logger,
) -> OmadaRuntimeConfig | None:
    """Build Omada runtime configuration, discovering controller ID if needed.

    The encrypted password is decrypted to produce the plaintext
    needed by the Omada client.

    Args:
        config: OmadaConfig DB model.
        logger: Logger instance for diagnostics.

    Returns:
        Omada runtime config or ``None`` if not configured.
    """
    selection_input = await _prepare_omada_selection(config, logger, checked=False)
    if selection_input is None:
        return None
    try:
        runtime = await select_omada_backend(selection_input, logger)
    except OmadaBackendSelectionError as exc:
        logger.error("Omada backend selection failed: %s", exc)
        return None
    logger.info(
        "Omada backend selected: %s (%s)",
        runtime.selected_backend,
        runtime.selection_reason,
    )
    return runtime


async def build_checked_omada_config(config: OmadaConfig) -> OmadaRuntimeConfig | None:
    """Build fresh guest-side runtime evidence with bounded supported checks."""
    logger = logging.getLogger("captive_portal.omada.checked")
    selection_input = await _prepare_omada_selection(config, logger, checked=True)
    if selection_input is None:
        return None
    try:
        return await select_checked_omada_backend(selection_input)
    except OmadaBackendSelectionError:
        return None


async def _prepare_omada_selection(
    config: OmadaConfig, logger: logging.Logger, *, checked: bool
) -> OmadaSelectionInput | None:
    """Normalize settings and resolve the controller ID for either selector."""
    if config.intent == "disabled":
        return None
    if not config.omada_configured and not config.openapi_configured:
        return None

    from captive_portal.controllers.tp_omada.base_client import (
        OmadaClientError,
        validate_controller_base_url,
    )

    controller_url = config.controller_url.strip()
    try:
        base_url = validate_controller_base_url(controller_url)
    except OmadaClientError:
        logger.error("Omada controller URL failed validation")
        return None
    username = config.username.strip()
    mode = config.openapi_mode.strip().lower()
    password = _decrypt_for_backend(
        ciphertext=config.encrypted_password,
        enabled=mode != "openapi",
        label="Omada password",
        logger=logger,
    )
    client_secret = _decrypt_for_backend(
        ciphertext=config.encrypted_client_secret,
        enabled=mode != "legacy",
        label="Omada OpenAPI client secret",
        logger=logger,
    )
    site_name = config.site_name.strip()
    controller_id = config.controller_id.strip()
    verify_ssl = config.verify_ssl

    if not controller_id:
        from captive_portal.controllers.tp_omada.base_client import (
            discover_controller_id,
        )

        try:
            async with asyncio.timeout(2) if checked else nullcontext():
                controller_id = await discover_controller_id(
                    base_url=base_url,
                    verify_ssl=verify_ssl,
                )
            logger.info("Auto-discovered Omada controller ID")
        except (OmadaClientError, TimeoutError):
            logger.error(
                "Failed to auto-discover Omada controller ID; "
                "set it explicitly or check connectivity"
            )
            return None

    try:
        controller_id = _validate_controller_id(controller_id)
    except ValueError:
        logger.error("Omada controller ID failed validation")
        return None

    return OmadaSelectionInput(
        base_url=base_url,
        controller_id=controller_id,
        site_name=site_name,
        verify_ssl=verify_ssl,
        openapi_mode=config.openapi_mode,
        username=username,
        password=password or "",
        client_id=config.client_id.strip(),
        client_secret=client_secret or "",
    )


def _decrypt_optional(
    ciphertext: str,
    label: str,
    logger: logging.Logger,
) -> str | None:
    """Decrypt an optional credential ciphertext.

    Args:
        ciphertext: Fernet ciphertext, or an empty string.
        label: Secret-safe label for diagnostics.
        logger: Logger for diagnostics.

    Returns:
        Decrypted plaintext, ``""`` for empty ciphertext, or ``None`` on error.
    """
    if not ciphertext:
        return ""
    try:
        return decrypt_credential(ciphertext)
    except (InvalidToken, ValueError, OSError):
        logger.error("Failed to decrypt %s", label)
        return None


def _decrypt_for_backend(
    *,
    ciphertext: str,
    enabled: bool,
    label: str,
    logger: logging.Logger,
) -> str:
    """Decrypt a credential only when its backend can be selected.

    Args:
        ciphertext: Fernet ciphertext or an empty string.
        enabled: Whether the corresponding backend participates in
            selection for the configured mode.
        label: Secret-safe label for diagnostics.
        logger: Logger for diagnostics.

    Returns:
        Decrypted plaintext, or ``""`` when absent, inactive, or invalid.
    """
    if not ciphertext or not enabled:
        return ""
    plaintext = _decrypt_optional(ciphertext, label, logger)
    return plaintext or ""
