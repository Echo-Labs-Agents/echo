"""Agent payments: own-funds agents paying x402 services from their own Hyperliquid balance.

The deployer turns payments on and signs a spending policy (like Controls). The keeper refuses
any payment the policy doesn't allow. Rules the policy can't override:
  - Only own-funds agents can pay: paying needs the agent's account key, and pool agents' keys
    are sealed on the operator's Mac. API wallets can trade but not move funds.
  - Only free USDC is spent, and never below the "keep for trading" floor; no position is closed.
  - Only approved services, each pinned to the address it gets paid to. A changed pay-to, or 3
    failed paid calls, suspends the service until the deployer approves it again.
  - Payments are money leaving the agent, like a withdrawal: they move the high-water mark and the
    Controls baseline down, so they never look like trading losses or profit to earn back.

During the beta the limits below are hard caps whatever the deployer signs.

The pure functions are unit-tested; Payments wraps the database.
"""

from __future__ import annotations

import ipaddress
import json
import socket
import time
from urllib.parse import urlsplit

from .db import DB

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS agent_payment_policy (
        agent_id  INTEGER PRIMARY KEY,
        policy    TEXT,
        signed_ms INTEGER DEFAULT 0
    )""",
    """CREATE TABLE IF NOT EXISTS agent_payment_services (
        agent_id INTEGER, origin TEXT, pay_to TEXT, failures INTEGER DEFAULT 0,
        suspended TEXT,                      -- reason, or NULL when usable
        PRIMARY KEY (agent_id, origin)
    )""",
    """CREATE TABLE IF NOT EXISTS agent_payments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        agent_id INTEGER, created INTEGER, url TEXT, origin TEXT,
        amount_usd REAL, pay_to TEXT, status TEXT,   -- pending | paid | failed | refused
        detail TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS agent_payments_by_agent ON agent_payments(agent_id, created)",
    """CREATE TABLE IF NOT EXISTS payment_sessions (
        agent_id INTEGER, expires_ms INTEGER, signature TEXT,
        PRIMARY KEY (agent_id, signature)
    )""",
]

# beta caps: hard limits whatever the policy says (loosen after 2 weeks with no incidents)
BETA_MAX_DAILY_USD = 5.0
BETA_MAX_DAILY_EQUITY_PCT = 5.0
BETA_MAX_PER_PAYMENT_USD = 1.0
BETA_MAX_SERVICES = 3
FAILURES_TO_SUSPEND = 3
SESSION_MAX_MS = 24 * 3600 * 1000

DEFAULTS = {
    "enabled": False,
    "dailyUsd": 0.50,
    "perPaymentUsd": 0.05,
    "keepUsd": 10.0,
    "services": [],   # [{"origin": "https://api.example.com", "payTo": "0x…"}]
}


# ------------------------------------------------------------------ messages the deployer signs

def policy_message(agent_id: int, payload: str, t_ms: int) -> str:
    return f"Echo Labs: set payments for agent #{agent_id}\n\n{payload}\n\nTime: {t_ms}"


def session_message(agent_id: int, expires_ms: int) -> str:
    """Signed once per browser session, so asking the agent to fetch doesn't need a signature each time."""
    return (f"Echo Labs: let this browser ask agent #{agent_id} to fetch paid URLs, within its payment "
            f"policy, until {expires_ms}")


# ------------------------------------------------------------------ validation

def origin_of(url: str) -> str:
    """https://host[:port], lowercase. Raises ValueError for anything that isn't a plain https URL."""
    parts = urlsplit(str(url).strip())
    if parts.scheme != "https" or not parts.hostname:
        raise ValueError("services must be https:// URLs")
    if parts.username or parts.password:
        raise ValueError("URLs with a username or password aren't allowed")
    host = parts.hostname.lower()
    port = f":{parts.port}" if parts.port and parts.port != 443 else ""
    return f"https://{host}{port}"


def _addr(v) -> str:
    s = str(v or "").strip().lower()
    if len(s) != 42 or not s.startswith("0x"):
        raise ValueError("pay-to must be a 0x address")
    int(s, 16)
    return s


def _usd(v, lo: float, hi: float, name: str) -> float:
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number") from None
    if not lo <= x <= hi:
        raise ValueError(f"{name} must be between ${lo:g} and ${hi:g}")
    return round(x, 2)


def validate(raw: dict, max_daily: float = BETA_MAX_DAILY_USD, max_per: float = BETA_MAX_PER_PAYMENT_USD,
             allowed: list[dict] | None = None) -> dict:
    """Clean a policy from the site, or raise ValueError with a readable reason.
    Pool agents pass Echo's caps and its curated service list as `allowed`."""
    if not isinstance(raw, dict):
        raise ValueError("policy must be an object")
    p = dict(DEFAULTS)
    p["enabled"] = bool(raw.get("enabled", False))
    p["dailyUsd"] = _usd(raw.get("dailyUsd", min(DEFAULTS["dailyUsd"], max_daily)), 0.01, max_daily, "daily budget")
    p["perPaymentUsd"] = _usd(raw.get("perPaymentUsd", min(DEFAULTS["perPaymentUsd"], max_per)), 0.01, max_per,
                              "per-payment max")
    if p["perPaymentUsd"] > p["dailyUsd"]:
        raise ValueError("per-payment max can't be more than the daily budget")
    p["keepUsd"] = _usd(raw.get("keepUsd", DEFAULTS["keepUsd"]), 0, 1_000_000, "keep for trading")
    services = raw.get("services") or []
    if not isinstance(services, list) or len(services) > BETA_MAX_SERVICES:
        raise ValueError(f"up to {BETA_MAX_SERVICES} approved services during the beta")
    seen, out = set(), []
    for s in services:
        if not isinstance(s, dict):
            raise ValueError("each service needs a URL and a pay-to address")
        o = origin_of(s.get("origin") or s.get("url") or "")
        if o in seen:
            continue
        seen.add(o)
        out.append({"origin": o, "payTo": _addr(s.get("payTo"))})
    if allowed is not None:
        ok = {(a["origin"], a["payTo"].lower()) for a in allowed}
        for s in out:
            if (s["origin"], s["payTo"]) not in ok:
                raise ValueError(f"{s['origin']} isn't on Echo's approved list for pool agents")
    p["services"] = out
    return p


def check_payment(policy: dict, amount: float, spent_today: float, free_usd: float, equity: float | None,
                  pay_to: str, service: dict | None) -> None:
    """Raise ValueError (with the reason shown to the deployer) unless this payment is allowed. Pure."""
    if not policy.get("enabled"):
        raise ValueError("payments are off for this agent")
    if not service:
        raise ValueError("that service isn't approved in this agent's payment policy")
    if service.get("suspended"):
        raise ValueError(f"that service is suspended ({service['suspended']}); approve it again to use it")
    if str(pay_to).lower() != service["payTo"]:
        raise ValueError("the service asked to be paid at a different address than the one approved")
    if not amount > 0:
        raise ValueError("bad price")
    if amount > min(policy["perPaymentUsd"], BETA_MAX_PER_PAYMENT_USD) + 1e-9:
        raise ValueError(f"price ${amount:g} is over the per-payment max (${policy['perPaymentUsd']:g})")
    daily = min(policy["dailyUsd"], BETA_MAX_DAILY_USD)
    if equity:
        daily = min(daily, equity * BETA_MAX_DAILY_EQUITY_PCT / 100)
    if spent_today + amount > daily + 1e-9:
        raise ValueError(f"over today's budget: ${spent_today:.2f} of ${daily:.2f} used")
    if free_usd - amount < policy.get("keepUsd", 0):
        raise ValueError(f"not enough free USDC: paying would leave less than ${policy['keepUsd']:g} for trading")


def safe_host(host: str) -> bool:
    """Only public internet addresses: no localhost, private networks or cloud metadata (SSRF)."""
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if getattr(ip, "ipv4_mapped", None):
            ip = ip.ipv4_mapped
        if not ip.is_global or ip.is_multicast:  # also catches carrier-grade NAT (100.64/10) and other non-public ranges
            return False
    return bool(infos)


def utc_day_start_s(now: float | None = None) -> int:
    now = time.time() if now is None else now
    return int(now // 86400 * 86400)


# ------------------------------------------------------------------ storage

class Payments:
    def __init__(self, db: DB):
        self.db = db
        for stmt in SCHEMA:
            self.db.x(stmt)
        try:  # added later: the settlement tx a service reports back (PAYMENT-RESPONSE)
            self.db.x("ALTER TABLE agent_payments ADD COLUMN tx TEXT")
        except Exception:  # noqa: BLE001 - already there
            pass

    def policy(self, agent_id: int) -> dict:
        rows = self.db.q("SELECT policy FROM agent_payment_policy WHERE agent_id=?", (agent_id,))
        p = dict(DEFAULTS)
        if rows and rows[0]["policy"]:
            p.update(json.loads(rows[0]["policy"]))
        return p

    def signed_ms(self, agent_id: int) -> int:
        rows = self.db.q("SELECT signed_ms FROM agent_payment_policy WHERE agent_id=?", (agent_id,))
        return int(rows[0]["signed_ms"] or 0) if rows else 0

    def save_policy(self, agent_id: int, policy: dict, signed_ms: int) -> None:
        self.db.x("INSERT INTO agent_payment_policy(agent_id, policy, signed_ms) VALUES (?,?,?) "
                  "ON CONFLICT(agent_id) DO UPDATE SET policy=excluded.policy, signed_ms=excluded.signed_ms",
                  (agent_id, json.dumps(policy), signed_ms))
        # (re)approving a service clears its suspension and failures; dropped services go away
        keep = {s["origin"]: s["payTo"] for s in policy["services"]}
        for r in self.db.q("SELECT origin FROM agent_payment_services WHERE agent_id=?", (agent_id,)):
            if r["origin"] not in keep:
                self.db.x("DELETE FROM agent_payment_services WHERE agent_id=? AND origin=?", (agent_id, r["origin"]))
        for origin, pay_to in keep.items():
            self.db.x("INSERT INTO agent_payment_services(agent_id, origin, pay_to, failures, suspended) "
                      "VALUES (?,?,?,0,NULL) ON CONFLICT(agent_id, origin) DO UPDATE SET pay_to=excluded.pay_to, "
                      "failures=0, suspended=NULL", (agent_id, origin, pay_to))

    def service(self, agent_id: int, origin: str) -> dict | None:
        rows = self.db.q("SELECT * FROM agent_payment_services WHERE agent_id=? AND origin=?", (agent_id, origin))
        if not rows:
            return None
        r = rows[0]
        return {"origin": r["origin"], "payTo": r["pay_to"], "failures": r["failures"], "suspended": r["suspended"]}

    def suspend(self, agent_id: int, origin: str, reason: str) -> None:
        self.db.x("UPDATE agent_payment_services SET suspended=? WHERE agent_id=? AND origin=?", (reason, agent_id, origin))

    def failed(self, agent_id: int, origin: str) -> None:
        self.db.x("UPDATE agent_payment_services SET failures=failures+1 WHERE agent_id=? AND origin=?", (agent_id, origin))
        s = self.service(agent_id, origin)
        if s and s["failures"] >= FAILURES_TO_SUSPEND and not s["suspended"]:
            self.suspend(agent_id, origin, f"{FAILURES_TO_SUSPEND} paid calls failed")

    def succeeded(self, agent_id: int, origin: str) -> None:
        self.db.x("UPDATE agent_payment_services SET failures=0 WHERE agent_id=? AND origin=?", (agent_id, origin))

    def spent_today(self, agent_id: int, now: float | None = None) -> float:
        """Paid and in-flight payments since 00:00 UTC. Failed ones count too: a transfer that was
        sent can't be taken back, so the budget assumes the worst."""
        rows = self.db.q("SELECT COALESCE(SUM(amount_usd), 0) AS s FROM agent_payments WHERE agent_id=? "
                         "AND created>=? AND status IN ('pending', 'paid', 'failed')",
                         (agent_id, utc_day_start_s(now)))
        return float(rows[0]["s"] or 0)

    def topups_today(self, agent_id: int, now: float | None = None) -> int:
        rows = self.db.q("SELECT COUNT(*) AS n FROM agent_payments WHERE agent_id=? AND created>=? "
                         "AND status IN ('bridging', 'bridged')", (agent_id, utc_day_start_s(now)))
        return int(rows[0]["n"])

    def record(self, agent_id: int, url: str, origin: str, amount: float, pay_to: str, status: str,
               detail: str = "") -> int:
        self.db.x("INSERT INTO agent_payments(agent_id, created, url, origin, amount_usd, pay_to, status, detail) "
                  "VALUES (?,?,?,?,?,?,?,?)",
                  (agent_id, int(time.time()), url[:500], origin, amount, pay_to, status, detail[:500]))
        return int(self.db.q("SELECT MAX(id) AS i FROM agent_payments WHERE agent_id=?", (agent_id,))[0]["i"])

    def update(self, payment_id: int, status: str, detail: str = "", tx: str = "") -> None:
        self.db.x("UPDATE agent_payments SET status=?, detail=?, tx=COALESCE(NULLIF(?, ''), tx) WHERE id=?",
                  (status, detail[:500], tx[:100], payment_id))

    def log(self, agent_id: int, n: int = 12) -> list[dict]:
        rows = self.db.q("SELECT * FROM agent_payments WHERE agent_id=? ORDER BY id DESC LIMIT ?", (agent_id, n))
        return [{"time": r["created"] * 1000, "origin": r["origin"], "url": r["url"], "usd": r["amount_usd"],
                 "status": r["status"], "detail": r["detail"], "payTo": r["pay_to"],
                 "tx": r["tx"] if "tx" in r.keys() else None} for r in rows]

    def history(self, n: int = 500) -> list[dict]:
        """Recent payments across all agents (newest first), for the agent pages' Payments tab."""
        rows = self.db.q("SELECT * FROM agent_payments ORDER BY id DESC LIMIT ?", (n,))
        return [{"agentId": r["agent_id"], "time": r["created"] * 1000, "origin": r["origin"], "url": r["url"],
                 "usd": r["amount_usd"], "status": r["status"], "detail": r["detail"], "payTo": r["pay_to"],
                 "tx": r["tx"] if "tx" in r.keys() else None} for r in rows]

    # browser sessions for "Ask your agent"
    def add_session(self, agent_id: int, expires_ms: int, signature: str) -> None:
        self.db.x("INSERT OR REPLACE INTO payment_sessions(agent_id, expires_ms, signature) VALUES (?,?,?)",
                  (agent_id, expires_ms, signature))
        self.db.x("DELETE FROM payment_sessions WHERE expires_ms<?", (int(time.time() * 1000),))

    def session_expires(self, agent_id: int, signature: str) -> int:
        rows = self.db.q("SELECT expires_ms FROM payment_sessions WHERE agent_id=? AND signature=?", (agent_id, signature))
        return int(rows[0]["expires_ms"]) if rows and rows[0]["expires_ms"] > time.time() * 1000 else 0

    def reset_for_new_owner(self, agent_id: int) -> None:
        """The agent changed hands: switch payments off, drop the approved services and every browser
        session, so nothing the previous holder set up can spend the new holder's money."""
        p = self.policy(agent_id)
        p.update(enabled=False, services=[], owner="")
        self.save_policy(agent_id, p, self.signed_ms(agent_id))
        self.db.x("DELETE FROM payment_sessions WHERE agent_id=?", (agent_id,))

    def reconcile_owners(self, holders: dict[int, str], backfill: bool) -> list[tuple[int, str]]:
        """At startup. Settings saved before owners were recorded: stamp them with the current deployer
        when `backfill` (still on the v1 registry, where agents can't change hands), otherwise reset them.
        Settings recorded for someone who no longer holds the agent (it moved while the keeper was down):
        reset. Returns [(agent_id, what happened)]."""
        out = []
        for r in self.db.q("SELECT agent_id FROM agent_payment_policy"):
            aid = int(r["agent_id"])
            holder = (holders.get(aid) or "").lower()
            if not holder:
                continue
            p = self.policy(aid)
            owner = (p.get("owner") or "").lower()
            if owner == holder:
                continue
            if not owner and not p.get("enabled") and not p.get("services"):
                continue  # nothing set up: nothing to protect
            if not owner and backfill:
                p["owner"] = holder
                self.save_policy(aid, p, self.signed_ms(aid))
                out.append((aid, "recorded the deployer as their owner"))
            else:
                self.reset_for_new_owner(aid)
                out.append((aid, "made by a previous holder: switched off"))
        return out

    def has_session(self, agent_id: int, signature: str) -> bool:
        rows = self.db.q("SELECT expires_ms FROM payment_sessions WHERE agent_id=? AND signature=?", (agent_id, signature))
        return bool(rows) and rows[0]["expires_ms"] > time.time() * 1000

    def public(self, agent_id: int, equity: float | None, pool: dict | None = None) -> dict:
        """pool: Echo's pool-agent settings when this is a pool agent (caps + curated list)."""
        p = self.policy(agent_id)
        daily = min(p["dailyUsd"], BETA_MAX_DAILY_USD, pool["dailyUsd"] if pool else BETA_MAX_DAILY_USD)
        if equity:
            daily = min(daily, equity * BETA_MAX_DAILY_EQUITY_PCT / 100)
        services = []
        for s in p["services"]:
            st = self.service(agent_id, s["origin"]) or {}
            services.append({**s, "suspended": st.get("suspended")})
        out = {**p, "services": services, "dailyEffectiveUsd": round(daily, 2),
               "spentTodayUsd": round(self.spent_today(agent_id), 2), "log": self.log(agent_id)}
        if pool:
            out.update(curatedOnly=True, curated=pool.get("services", []),
                       caps={"dailyUsd": pool["dailyUsd"], "perPaymentUsd": pool["perPaymentUsd"]})
        else:
            out.update(curatedOnly=False, caps={"dailyUsd": BETA_MAX_DAILY_USD, "perPaymentUsd": BETA_MAX_PER_PAYMENT_USD})
        return out
