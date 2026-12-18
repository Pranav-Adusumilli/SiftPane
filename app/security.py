"""Security primitives: Fernet secret encryption at rest, masking, and key hashing."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import threading
from typing import Any, Optional

from cryptography.fernet import Fernet, InvalidToken

logger = logging.getLogger("triagepulse.security")

_EPHEMERAL_KEY_LOCK = threading.Lock()
_EPHEMERAL_DEV_KEY: Optional[bytes] = None
_EPHEMERAL_WARNED = False


def _get_ephemeral_dev_key() -> bytes:
    """Return a process-wide ephemeral Fernet key when ENCRYPTION_KEY is unset."""
    global _EPHEMERAL_DEV_KEY, _EPHEMERAL_WARNED
    with _EPHEMERAL_KEY_LOCK:
        if _EPHEMERAL_DEV_KEY is None:
            _EPHEMERAL_DEV_KEY = Fernet.generate_key()
        if not _EPHEMERAL_WARNED:
            logger.warning(
                "ENCRYPTION_KEY is not set; using an ephemeral Fernet key for this process. "
                "Encrypted BYOK credentials will not survive server restarts."
            )
            _EPHEMERAL_WARNED = True
        return _EPHEMERAL_DEV_KEY


def normalize_fernet_key(raw_key: str) -> bytes:
    """Convert an arbitrary string into a valid 32-byte url-safe base64 Fernet key."""
    stripped = (raw_key or "").strip()
    if not stripped:
        return _get_ephemeral_dev_key()
    candidate = stripped.encode("utf-8")
    try:
        # Validate standard 32-byte url-safe base64 Fernet key first.
        Fernet(candidate)
        return candidate
    except (ValueError, TypeError):
        # Support arbitrary passphrase strings cleanly via SHA-256 key derivation.
        digest = hashlib.sha256(candidate).digest()
        return base64.urlsafe_b64encode(digest)


class SecretCipher:
    """Fernet authenticated encryption wrapper for stored API keys and LLM configs."""

    def __init__(self, encryption_key: str = "") -> None:
        key_bytes = normalize_fernet_key(encryption_key)
        self._fernet = Fernet(key_bytes)
        self._uses_ephemeral = not bool((encryption_key or "").strip())

    @property
    def uses_ephemeral_key(self) -> bool:
        return self._uses_ephemeral

    def encrypt_str(self, plaintext: str) -> str:
        """Encrypt a plaintext secret into an opaque UTF-8 Fernet token."""
        if not isinstance(plaintext, str):
            raise TypeError("plaintext must be a string")
        token = self._fernet.encrypt(plaintext.encode("utf-8"))
        return token.decode("ascii")

    def decrypt_str(self, token: str) -> str:
        """Decrypt a Fernet token back to plaintext string; raises ValueError on failure."""
        if not isinstance(token, str) or not token.strip():
            raise ValueError("Encrypted secret token is empty.")
        try:
            plaintext = self._fernet.decrypt(token.strip().encode("ascii"))
            return plaintext.decode("utf-8")
        except (InvalidToken, ValueError, UnicodeDecodeError) as exc:
            raise ValueError("Unable to decrypt stored secret with configured ENCRYPTION_KEY.") from exc

    def encrypt_json(self, payload: dict[str, Any]) -> str:
        """Serialize a dict as compact JSON and encrypt it at rest."""
        serialized = json.dumps(payload, separators=(",", ":"), sort_keys=True)
        return self.encrypt_str(serialized)

    def decrypt_json(self, token: str) -> dict[str, Any]:
        """Decrypt a Fernet-encrypted JSON blob back into a dictionary."""
        raw = self.decrypt_str(token)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError("Decrypted payload is not valid JSON.") from exc
        if not isinstance(data, dict):
            raise ValueError("Decrypted payload must be a JSON object.")
        return data


def mask_secret(secret: str) -> str:
    """Return a non-reversible masked representation of an API key or password."""
    clean = (secret or "").strip()
    if not clean:
        return ""
    if len(clean) >= 8:
        return f"••••{clean[-4:]}"
    return "••••"


def hash_api_key(api_key: str) -> str:
    """Hash a workspace API key with SHA-256 for constant-time storage lookup."""
    return hashlib.sha256((api_key or "").encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    """Compare two strings using hmac.compare_digest."""
    return hmac.compare_digest((a or "").encode("utf-8"), (b or "").encode("utf-8"))
