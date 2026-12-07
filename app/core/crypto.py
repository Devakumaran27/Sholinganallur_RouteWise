"""
Module: app.core.crypto
Purpose: Cryptographic encryption and decryption for sensitive third-party tokens at rest.
         Uses Fernet (AES-128-CBC + HMAC-SHA256 authenticated encryption) from cryptography.
         Never leaks plaintext tokens in logs or responses.
"""

from __future__ import annotations

import base64
import hashlib
import logging
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken

from app.core.config import settings

logger = logging.getLogger("uvicorn.error")

_cached_fernet: Optional[Fernet] = None
_cached_key_fingerprint: Optional[tuple] = None


def clear_crypto_cache() -> None:
    """Testing utility to reset cached Fernet cipher instances."""
    global _cached_fernet, _cached_key_fingerprint
    _cached_fernet = None
    _cached_key_fingerprint = None


def _get_fernet(key_override: Optional[str] = None) -> Fernet:
    """
    Returns an initialized Fernet cipher instance.
    Uses GITHUB_TOKEN_ENCRYPTION_KEY if configured, or deterministically derives
    a safe local development key from application secret seeds.

    In production (ENVIRONMENT=production):
    - Strictly requires GITHUB_TOKEN_ENCRYPTION_KEY to be set.
    - Validates that it is a genuine 32-byte url-safe base64-encoded Fernet key.
    - Never falls back to SUPABASE_PUBLISHABLE_KEY or static development strings.
    - Fails closed with RuntimeError on missing or invalid key.

    In development / test environments:
    - Allows fallback to a deterministic local key derived from application seeds.
    """
    global _cached_fernet, _cached_key_fingerprint

    active_key = key_override or settings.GITHUB_TOKEN_ENCRYPTION_KEY
    is_production = (getattr(settings, "ENVIRONMENT", "") or "").strip().lower() == "production"

    cache_fingerprint = (is_production, active_key)
    if _cached_fernet is not None and key_override is None and _cached_key_fingerprint == cache_fingerprint:
        return _cached_fernet

    # Production enforcement: strict validation, zero insecure fallbacks
    if is_production:
        if not active_key or active_key == "your_token_encryption_key_here":
            raise RuntimeError(
                "GITHUB_TOKEN_ENCRYPTION_KEY must be configured with a valid 32-byte Fernet key in production."
            )
        try:
            key_bytes = active_key.encode("utf-8") if isinstance(active_key, str) else active_key
            cipher = Fernet(key_bytes)
            if key_override is None:
                _cached_fernet = cipher
                _cached_key_fingerprint = cache_fingerprint
            return cipher
        except Exception as exc:
            raise RuntimeError(
                "Invalid GITHUB_TOKEN_ENCRYPTION_KEY in production: "
                "must be a valid 32-byte url-safe base64-encoded Fernet key."
            ) from exc

    # Development / Test environments: allow valid configured key or derive safe local key
    if active_key and active_key != "your_token_encryption_key_here":
        try:
            decoded = base64.urlsafe_b64decode(active_key)
            if len(decoded) == 32:
                cipher = Fernet(active_key.encode("utf-8") if isinstance(active_key, str) else active_key)
                if key_override is None:
                    _cached_fernet = cipher
                    _cached_key_fingerprint = cache_fingerprint
                return cipher
        except Exception:
            derived = base64.urlsafe_b64encode(hashlib.sha256(active_key.encode("utf-8")).digest())
            cipher = Fernet(derived)
            if key_override is None:
                _cached_fernet = cipher
                _cached_key_fingerprint = cache_fingerprint
            return cipher

    # Fallback deterministic key for local development and test environments ONLY
    fallback_seed = (
        (settings.SUPABASE_PUBLISHABLE_KEY or "routewise-development-seed-do-not-use-in-prod")
        + "-routewise-github-crypto"
    )
    derived = base64.urlsafe_b64encode(hashlib.sha256(fallback_seed.encode("utf-8")).digest())
    cipher = Fernet(derived)
    if key_override is None:
        _cached_fernet = cipher
        _cached_key_fingerprint = cache_fingerprint
    return cipher


def generate_encryption_key() -> str:
    """Generates a fresh URL-safe base64-encoded 32-byte key for Fernet."""
    return Fernet.generate_key().decode("utf-8")


def encrypt_token(raw_token: str, key_override: Optional[str] = None) -> str:
    """
    Encrypts a plaintext token into a secure base64 ciphertext string.
    Never logs the plaintext input.
    """
    if not raw_token or not raw_token.strip():
        raise ValueError("Cannot encrypt empty token.")

    cipher = _get_fernet(key_override)
    encrypted_bytes = cipher.encrypt(raw_token.strip().encode("utf-8"))
    return encrypted_bytes.decode("utf-8")


def decrypt_token(encrypted_token: str, key_override: Optional[str] = None) -> str:
    """
    Decrypts an authenticated ciphertext string back into the original plaintext token.
    Raises ValueError on tampering, corruption, or key mismatch.
    """
    if not encrypted_token or not encrypted_token.strip():
        raise ValueError("Cannot decrypt empty token.")

    cipher = _get_fernet(key_override)
    try:
        decrypted_bytes = cipher.decrypt(encrypted_token.strip().encode("utf-8"))
        return decrypted_bytes.decode("utf-8")
    except InvalidToken as exc:
        logger.error("[Crypto] Token decryption failed. Invalid token or mismatched key.")
        raise ValueError("Failed to decrypt authentication token. Key mismatch or corrupted payload.") from exc


def mask_token(token: Optional[str]) -> str:
    """Safely masks a token for auditing or logs (e.g. 'ghu_12...98ab')."""
    if not token or len(token) < 8:
        return "********"
    prefix = token[:4]
    suffix = token[-4:]
    return f"{prefix}...{suffix}"
