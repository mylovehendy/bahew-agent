"""Zero-downtime master encryption key rotation CLI.

Usage:
  1. Set SAAS_AGENT_MASTER_ENCRYPTION_KEY="new_key,old_key"
  2. Run: python scripts/rotate_encryption_key.py --dry-run
  3. Run: python scripts/rotate_encryption_key.py
  4. Remove old_key so SAAS_AGENT_MASTER_ENCRYPTION_KEY="new_key"
"""

from __future__ import annotations

import argparse
import asyncio
from typing import Optional

from sqlalchemy import select

from saas_agent.config import get_settings
from saas_agent.domain.crypto import CredentialVault
from saas_agent.domain.models import (
    AdkToolCredentialModel,
    AppCredentialModel,
    PlatformGatewaySettingModel,
    WebhookEndpointModel,
)
from saas_agent.infra.database import DatabaseManager


async def rotate_all_encrypted_secrets(
    db_manager: DatabaseManager,
    vault: CredentialVault,
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    """Re-encrypt all Fernet-protected database columns under the primary master key."""
    counts = {
        "app_credentials": 0,
        "adk_tool_credentials": 0,
        "webhooks": 0,
        "platform_gateway_settings": 0,
    }
    async with db_manager.session(system=True) as db_session:
        app_creds = (await db_session.scalars(select(AppCredentialModel))).all()
        for row in app_creds:
            if row.encrypted_api_key:
                rotated = vault.rotate_ciphertext(row.encrypted_api_key)
                if not dry_run:
                    row.encrypted_api_key = rotated
                counts["app_credentials"] += 1

        tool_creds = (await db_session.scalars(select(AdkToolCredentialModel))).all()
        for row in tool_creds:
            if row.encrypted_credential:
                rotated = vault.rotate_ciphertext(row.encrypted_credential)
                if not dry_run:
                    row.encrypted_credential = rotated
                counts["adk_tool_credentials"] += 1

        webhooks = (await db_session.scalars(select(WebhookEndpointModel))).all()
        for row in webhooks:
            if row.encrypted_secret:
                rotated = vault.rotate_ciphertext(row.encrypted_secret)
                if not dry_run:
                    row.encrypted_secret = rotated
                counts["webhooks"] += 1

        gw_rows = (
            await db_session.scalars(
                select(PlatformGatewaySettingModel).where(
                    PlatformGatewaySettingModel.is_secret.is_(True)
                )
            )
        ).all()
        for row in gw_rows:
            if row.encrypted_value:
                rotated = vault.rotate_ciphertext(row.encrypted_value)
                if not dry_run:
                    row.encrypted_value = rotated
                counts["platform_gateway_settings"] += 1

        if not dry_run:
            await db_session.flush()
    return counts


async def _run(dry_run: bool) -> int:
    settings = get_settings()
    db_manager = DatabaseManager(settings)
    vault = CredentialVault(settings)
    try:
        counts = await rotate_all_encrypted_secrets(db_manager, vault, dry_run=dry_run)
        mode = "DRY RUN" if dry_run else "ROTATED"
        print(f"[{mode}] secret rotation summary: {counts}")
        return 0
    finally:
        await db_manager.close()


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Re-encrypt stored secrets under primary master key")
    parser.add_argument("--dry-run", action="store_true", help="Verify decryption and count rows without writing")
    args = parser.parse_args(argv)
    return asyncio.run(_run(dry_run=args.dry_run))


if __name__ == "__main__":
    raise SystemExit(main())
