"""How an agent is funded, chosen by its deployer right after deploying and fixed from then on.

  pool : the daily pool funds it from $ECHO creator fees (the default, and every agent before
         this existed). Profit split 40 agent / 20 deployer / 30 buybacks / 10 dev. No withdrawals.
  own  : runs only on the deployer's own USDC. Never takes pool money: the keeper doesn't record
         its activity on-chain, so it never counts as active, and any pool share it picks up in its
         first 12 hours is carried to the next day's payout for pool agents. The deployer keeps 80%
         of profit (10% buybacks, 10% dev) and can withdraw to their own Hyperliquid account.

The mode can't change once set: switching a pool agent to own would let its deployer withdraw
treasury money. It can only be set to own while the agent has never had a pool share.
"""

from __future__ import annotations

from .db import DB

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS agent_mode (
        agent_id  INTEGER PRIMARY KEY,
        mode      TEXT,
        signed_ms INTEGER
    )""",
    """CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)""",
    """CREATE TABLE IF NOT EXISTS withdrawals (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_id INTEGER, amount_usd REAL, fee_usd REAL, to_address TEXT,
        signed_ms INTEGER, created INTEGER, status TEXT, detail TEXT
    )""",
]
LABEL = {"pool": "the daily pool (fees)", "own": "my own funds"}


def mode_message(agent_id: int, mode: str, t_ms: int) -> str:
    return f"Echo Labs: fund agent #{agent_id} with {LABEL[mode]}\n\nTime: {t_ms}"


def withdraw_message(agent_id: int, amount: str, t_ms: int) -> str:
    what = "all available USDC" if amount == "all" else f"{amount} USDC"
    return f"Echo Labs: withdraw {what} from agent #{agent_id} to my Hyperliquid account\n\nTime: {t_ms}"


class Modes:
    def __init__(self, db: DB):
        self.db = db
        for stmt in SCHEMA:
            self.db.x(stmt)

    def get(self, agent_id: int) -> str:
        rows = self.db.q("SELECT mode FROM agent_mode WHERE agent_id=?", (agent_id,))
        return rows[0]["mode"] if rows else "pool"

    def is_set(self, agent_id: int) -> bool:
        return bool(self.db.q("SELECT 1 FROM agent_mode WHERE agent_id=?", (agent_id,)))

    def own_ids(self) -> set[int]:
        return {r["agent_id"] for r in self.db.q("SELECT agent_id FROM agent_mode WHERE mode='own'")}

    def ever_pool_funded(self, agent_id: int) -> bool:
        return bool(self.db.q("SELECT 1 FROM funding_plan WHERE agent_id=? LIMIT 1", (agent_id,)))

    def set_once(self, agent_id: int, mode: str, signed_ms: int) -> None:
        if mode not in LABEL:
            raise ValueError("mode must be pool or own")
        if self.db.q("SELECT 1 FROM agent_mode WHERE agent_id=?", (agent_id,)):
            raise ValueError("this agent's funding is already set and can't change")
        if mode == "own" and self.ever_pool_funded(agent_id):
            raise ValueError("this agent has already had pool funding, so it stays a pool agent")
        self.db.x("INSERT INTO agent_mode(agent_id, mode, signed_ms) VALUES (?,?,?)", (agent_id, mode, signed_ms))

    # pool shares held back from own-funds agents, paid to pool agents with the next payout
    def carry(self) -> float:
        rows = self.db.q("SELECT v FROM kv WHERE k='carry_usd'")
        return float(rows[0]["v"]) if rows else 0.0

    def set_carry(self, usd: float) -> None:
        self.db.x("INSERT OR REPLACE INTO kv(k, v) VALUES ('carry_usd', ?)", (str(round(max(usd, 0.0), 6)),))

    def last_withdraw_ms(self, agent_id: int) -> int:
        rows = self.db.q("SELECT MAX(signed_ms) AS m FROM withdrawals WHERE agent_id=?", (agent_id,))
        return int(rows[0]["m"] or 0) if rows else 0
