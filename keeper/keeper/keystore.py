"""Agent keys created by the keeper itself (automatic onboarding).

Each agent has two keys:
  - its API key: trade-only. The keeper needs it to trade, so it's kept usable, encrypted at
    rest with KEYSTORE_SECRET (a Railway variable) so a copy of the database alone is useless.
  - its account key: can MOVE the agent's funds.
      * Always stored SEALED to SEAL_PUBLIC_KEY (RSA-OAEP). Only the matching private key, which
        never leaves your Mac (seal.pem), can open it; `echo.sh sync-keys` pulls these for settlement.
      * Kept usable (encrypted with KEYSTORE_SECRET) only while onboarding needs it, and
        permanently only for own-funds agents, whose withdrawals the keeper pays automatically.
        For pool agents the usable copy is wiped as soon as onboarding finishes.
"""

from __future__ import annotations

import base64
import os
import time

from Crypto.Cipher import AES, PKCS1_OAEP
from Crypto.Hash import SHA256
from Crypto.PublicKey import RSA

from .db import DB

SCHEMA = """CREATE TABLE IF NOT EXISTS agent_keys (
    agent_id INTEGER PRIMARY KEY,
    account  TEXT,
    account_key_sealed TEXT,   -- RSA-OAEP to SEAL_PUBLIC_KEY: only your Mac can open it
    account_key_enc    TEXT,   -- usable copy (AES-GCM, KEYSTORE_SECRET); NULL once wiped
    api_address TEXT,
    api_key_enc TEXT,
    activated INTEGER DEFAULT 0,
    manual    INTEGER DEFAULT 0,
    done      INTEGER DEFAULT 0,
    created   INTEGER
)"""


def _pub(seal_public_key: str):
    pem = seal_public_key.strip()
    if "BEGIN" not in pem:
        pem = base64.b64decode(pem).decode()
    return RSA.import_key(pem)


def seal(seal_public_key: str, secret: str) -> str:
    return base64.b64encode(PKCS1_OAEP.new(_pub(seal_public_key), hashAlgo=SHA256).encrypt(secret.encode())).decode()


def unseal(private_pem: str, sealed: str) -> str:
    return PKCS1_OAEP.new(RSA.import_key(private_pem), hashAlgo=SHA256).decrypt(base64.b64decode(sealed)).decode()


def enc(secret_hex: str, text: str) -> str:
    key = bytes.fromhex(secret_hex.removeprefix("0x"))
    nonce = os.urandom(12)
    c = AES.new(key, AES.MODE_GCM, nonce=nonce)
    ct, tag = c.encrypt_and_digest(text.encode())
    return base64.b64encode(nonce + tag + ct).decode()


def dec(secret_hex: str, blob: str) -> str:
    key = bytes.fromhex(secret_hex.removeprefix("0x"))
    raw = base64.b64decode(blob)
    c = AES.new(key, AES.MODE_GCM, nonce=raw[:12])
    return c.decrypt_and_verify(raw[28:], raw[12:28]).decode()


class KeyStore:
    def __init__(self, db: DB, secret_hex: str, seal_public_key: str):
        if len(secret_hex.removeprefix("0x")) != 64:
            raise ValueError("KEYSTORE_SECRET must be 32 bytes of hex")
        _pub(seal_public_key)  # fail fast on a bad key
        self.db, self.secret, self.seal_pub = db, secret_hex, seal_public_key
        self.db.x(SCHEMA)

    def row(self, agent_id: int):
        rows = self.db.q("SELECT * FROM agent_keys WHERE agent_id=?", (agent_id,))
        return rows[0] if rows else None

    def create(self, agent_id: int, account: str, account_key: str) -> None:
        self.db.x("INSERT INTO agent_keys(agent_id, account, account_key_sealed, account_key_enc, created) VALUES (?,?,?,?,?)",
                  (agent_id, account, seal(self.seal_pub, account_key), enc(self.secret, account_key), int(time.time())))

    def account_key(self, agent_id: int) -> str | None:
        r = self.row(agent_id)
        return dec(self.secret, r["account_key_enc"]) if r and r["account_key_enc"] else None

    def has_usable(self, agent_id: int) -> bool:
        r = self.row(agent_id)
        return bool(r and r["account_key_enc"])

    def set_api(self, agent_id: int, api_address: str, api_key: str) -> None:
        self.db.x("UPDATE agent_keys SET api_address=?, api_key_enc=? WHERE agent_id=?",
                  (api_address, enc(self.secret, api_key), agent_id))

    def mark(self, agent_id: int, **flags) -> None:
        cols = ", ".join(f"{k}=?" for k in flags)
        self.db.x(f"UPDATE agent_keys SET {cols} WHERE agent_id=?", (*flags.values(), agent_id))

    def wipe_usable(self, agent_id: int) -> None:
        self.db.x("UPDATE agent_keys SET account_key_enc=NULL WHERE agent_id=?", (agent_id,))

    def api_keys(self) -> dict[str, str]:
        return {r["account"].lower(): dec(self.secret, r["api_key_enc"])
                for r in self.db.q("SELECT account, api_key_enc FROM agent_keys WHERE api_key_enc IS NOT NULL")}

    def usable_account_keys(self, agent_ids: set[int]) -> dict[str, str]:
        out = {}
        for r in self.db.q("SELECT agent_id, account, account_key_enc FROM agent_keys WHERE account_key_enc IS NOT NULL"):
            if r["agent_id"] in agent_ids:
                out[r["account"].lower()] = dec(self.secret, r["account_key_enc"])
        return out

    def sealed(self) -> list[dict]:
        return [{"agentId": r["agent_id"], "account": r["account"], "sealed": r["account_key_sealed"]}
                for r in self.db.q("SELECT agent_id, account, account_key_sealed FROM agent_keys ORDER BY agent_id")]
