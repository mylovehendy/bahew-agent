"""Encryption utilities for App BYOK (Bring Your Own Key) credentials."""

from __future__ import annotations

from typing import Optional

from cryptography.fernet import Fernet, MultiFernet

from saas_agent.config import Settings, get_settings


class CredentialVault:
    """Encrypts and decrypts app secrets at rest using MultiFernet (supports zero-downtime key rotation)."""

    def __init__(self, settings: Optional[Settings] = None) -> None:
        self._settings = settings or get_settings()
        self._fernet = MultiFernet([Fernet(k) for k in self._settings.derived_fernet_keys()])

    def encrypt_secret(self, plain_secret: str) -> str:
        token = self._fernet.encrypt(plain_secret.encode("utf-8"))
        return token.decode("ascii")

    def decrypt_secret(self, encrypted_token: str) -> str:
        raw = self._fernet.decrypt(encrypted_token.encode("ascii"))
        return raw.decode("utf-8")

    def rotate_ciphertext(self, encrypted_token: str) -> str:
        """Re-encrypt an existing ciphertext under the primary (first) master key without plaintext exposure."""
        rotated = self._fernet.rotate(encrypted_token.encode("ascii"))
        return rotated.decode("ascii")

    @staticmethod
    def mask_secret(plain_secret: str) -> str:
        if len(plain_secret) <= 8:
            return "****"
        return f"{plain_secret[:4]}...{plain_secret[-4:]}"
