"""
PII protection at rest.

Two different needs, two different tools:
- Store PII so it can be read back (names, phones)    -> authenticated encryption (Fernet:
  AES-128-CBC + HMAC-SHA256). Without the key, the database is useless to an attacker.
- Match events to leads BY PHONE without decrypting   -> a "blind index": HMAC-SHA256 of the
  canonical phone under a secret key. Equal phones give equal hashes, so we can index and JOIN
  on it, but the hash can't be reversed (a plain SHA-256 of a 10-digit number could be
  brute-forced in seconds; the secret key prevents that).

Both keys are derived from one master key. The master key comes from the LEDGER_KEY environment
variable, or a key file that is created on first use (chmod 600, git-ignored).
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from pathlib import Path

from cryptography.fernet import Fernet


class PiiVault:
    def __init__(self, master_key: bytes):
        self._fernet = Fernet(master_key)
        raw = base64.urlsafe_b64decode(master_key)
        self._index_key = hmac.new(raw, b"au-ledger/phone-blind-index/v1", hashlib.sha256).digest()

    @classmethod
    def load(cls, key_file: Path) -> "PiiVault":
        if env := os.environ.get("LEDGER_KEY"):
            return cls(env.encode())
        if not key_file.exists():
            key_file.parent.mkdir(parents=True, exist_ok=True)
            key_file.write_bytes(Fernet.generate_key())
            key_file.chmod(0o600)
        return cls(key_file.read_bytes().strip())

    def blind_index(self, canonical_phone: str) -> str:
        return hmac.new(self._index_key, canonical_phone.encode(), hashlib.sha256).hexdigest()

    def encrypt(self, values: dict[str, str | None]) -> bytes:
        return self._fernet.encrypt(json.dumps(values, sort_keys=True).encode())

    def decrypt(self, token: bytes) -> dict[str, str | None]:
        return json.loads(self._fernet.decrypt(token))
