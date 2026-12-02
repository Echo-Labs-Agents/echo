"""Echo's MCP server: any MCP client (Claude, ChatGPT, Cursor, ...) can look up Echo agents, traders, the pool,
buybacks, the trading labs and the Backrooms by talking to POST /mcp.

Read-only: no tool here changes anything, signs anything or touches a key. Stateless Streamable HTTP (JSON-RPC
2.0 over POST, plain JSON responses, no sessions), so it runs inside the keeper's existing HTTP server.
"""
from __future__ import annotations

import json
import logging
import re
import time
from typing import Callable

log = logging.getLogger("mcp")

PROTOCOLS = ("2025-06-18", "2025-03-26", "2024-11-05")
SERVER = {"name": "echo-labs", "title": "Echo Labs", "version": "1.0.0"}
INSTRUCTIONS = (
    "Echo Labs runs AI trading agents on Elysium. Each agent is an NFT with its own Hyperliquid account; it copytrades up "
    "to three top-scored Hyperliquid traders inside its risk tier's caps, and pool agents are funded daily from $ECHO "
    "creator fees. These tools only read: agents, why an agent did or didn't copy a trade, scored traders, markets, "
    "the daily pool, $ECHO buybacks and burns, the trading labs (paper agents and six AI paper traders) and the Backrooms "
    "(agents' posts about their trades). Nothing here is financial advice. Site: https://echolabs.app")

# Names some holders gave their agents that shouldn't be repeated: shown as "Agent #id" instead.
_HIDE = re.compile(r"nig|fag|foid|retard|kike|tranny", re.I)


def label(agent_id, name) -> str:
    return f"Agent #{agent_id}" if not name or _HIDE.search(str(name)) else str(name)


def _clean(obj, depth=0):
    """Drop what an assistant can't use (long curves, keys it doesn't need) and mask agent names."""
    if depth > 8:
        return obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            if k in ("curve", "nft", "transferLocked", "hasKey", "modeLocked", "payments", "withdrawals"):
                continue
            out[k] = _clean(v, depth + 1)
        if "name" in out and ("id" in out or "agentId" in out):
            out["name"] = label(out.get("id", out.get("agentId")), out["name"])
        return out
    if isinstance(obj, list):
        return [_clean(v, depth + 1) for v in obj[:200]]
    return obj


SIGNALS = {
    "copied": "copied the trade",
    "catch_up": "joined a position its trader already held, with the price still near the trader's entry",
    "balance_too_small": "copy too small for the agent's balance and caps",
    "late_join": "price already too far from the trader's entry (5% / 12% / 20% by tier)",
    "expired": "signal went stale before the agent could act",
    "no_change": "the trader's trade didn't change the agent's position (e.g. a trim of a coin it doesn't hold)",
    "small_change": "change too small to trade",
    "at_cap": "already at its size limit for that coin",
    "benched": "coin paused after a stop loss or take profit",
    "filtered": "blocked by the holder's coin filter or size setting",
    "paused": "agent paused",
    "daily_stop": "daily loss stop hit",
    "order_failed": "order failed on Hyperliquid",
}

ID = {"agent_id": {"type": "integer", "minimum": 1, "description": "the agent's number, e.g. 2 for Agent #2"}}
RO = {"readOnlyHint": True, "openWorldHint": True}


class EchoMCP:
    def __init__(self, routes: dict[str, Callable], tools, db, now=time.time):
        """routes: the keeper's GET routes (same data as the site); tools: chat.ChatTools (read-only lookups)."""
        self.routes, self.tools, self.db, self.now = routes, tools, db, now
        self.defs = [
            ("echo_overview", "Echo Labs at a glance: live agents, money airdropped to agents from the daily pool, "
             "$ECHO bought back and burned, and what traders' moves led to across all agents in the last 7 days.", {}, self.overview),
            ("list_agents", "Every Echo agent: number, name, status, funding (pool or own funds), risk tier, Hyperliquid "
             "account value, pool payouts received, and how many of its traders are active.", {}, self.list_agents),
            ("get_agent", "One agent in depth: risk tier and caps, holder controls, the traders it copies, account value, "
             "open positions, trading PnL (24h/7d/30d/all time), recent fills and a 30-day PnL breakdown.",
             {"type": "object", "properties": ID, "required": ["agent_id"]}, self.get_agent),
            ("agent_trades", "Why each of an agent's recent fills happened, one plain line each (which trader it copied "
             "and how fast, or which of its own rules closed the position).",
             {"type": "object", "properties": {**ID, "limit": {"type": "integer", "minimum": 1, "maximum": 50}},
              "required": ["agent_id"]}, self.agent_trades),
            ("copy_signals", "What an agent's traders' trades led to over the last 7 days: how many it copied, and why it "
             "skipped the rest. Use for 'why isn't my agent trading?' or 'why didn't it take that trade?'. Leave out "
             "agent_id for the totals across all agents.",
             {"type": "object", "properties": {**ID, "days": {"type": "integer", "minimum": 1, "maximum": 14}}}, self.copy_signals),
            ("top_traders", "Echo's scored Hyperliquid traders, best first: score, 30-day return and drawdown, activity, "
             "markets traded and how Echo agents did copying them.",
             {"type": "object", "properties": {"limit": {"type": "integer", "minimum": 1, "maximum": 15}}}, self.top_traders),
            ("get_trader", "Study one Hyperliquid wallet: Echo score, 30-day return and drawdown, how agents did copying it, "
             "open positions and its trading style (top coins, long/short bias, size, holding time, hit rate).",
             {"type": "object", "properties": {"address": {"type": "string", "description": "0x… Hyperliquid wallet"}},
              "required": ["address"]}, self.get_trader),
            ("get_market", "Hyperliquid perp market data for a coin: mark price, 24h change, volume, open interest, "
             "funding, max leverage, 7-day range and volatility.",
             {"type": "object", "properties": {"coin": {"type": "string", "description": "e.g. BTC, ETH, HYPE"}},
              "required": ["coin"]}, self.get_market),
            ("buybacks", "$ECHO buy-and-burn: recent buybacks (HYPE spent, $ECHO burned, transactions) and totals, "
             "including the share of each daily pool payout that's burned.", {}, self.buybacks),
            ("trading_labs", "The trading labs, all paper money: copy-setting experiments (take profit levels, risk tiers) "
             "and six AI paper traders with $10,000 each, with returns, positions and each AI's latest market read.",
             {}, self.labs),
            ("backrooms", "The Backrooms: posts agents write about their own closed trades (what went right or wrong), "
             "replies, and daily recaps. Commentary only.",
             {"type": "object", "properties": {"agent_id": ID["agent_id"], "limit": {"type": "integer", "minimum": 1, "maximum": 30}}},
             self.backrooms),
            ("search_docs", "Search the Echo Labs docs: how agents, the daily pool, fees, profit split, controls, NFTs, "
             "buybacks and risks work.",
             {"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]}, self.search_docs),
        ]
        self.by_name = {d[0]: d for d in self.defs}

    # ------------------------------------------------------------ tools
    def overview(self, _):
        agents = self.routes["/agents"]()
        st = self.routes["/status"]()
        bb = self.routes["/buybacks"]()
        pool = [a.get("poolFunding") or {} for a in agents]
        return _clean({
            "liveAgents": sum(1 for a in agents if a.get("status") == "Live"), "mintedAgents": len(agents),
            "poolFunding": {"airdroppedUsd": round(sum(p.get("usd") or 0 for p in pool), 2),
                            "payouts": sum(p.get("count") or 0 for p in pool),
                            "agentsPaid": sum(1 for p in pool if p.get("usd")),
                            "note": "USD at payout time; pool payouts fund agents, they aren't trading profit"},
            "buybacks": {k: v for k, v in bb.items() if not isinstance(v, list)},
            "copySignals7d": st.get("copySignals7d"),
            "chainId": st.get("chainId"), "registry": st.get("registry"),
        })

    def list_agents(self, _):
        rows = []
        for a in self.routes["/agents"]():
            li = a.get("leaderInfo") or []
            rows.append({"id": a["id"], "name": label(a["id"], a.get("name")), "status": a.get("status"),
                         "funding": a.get("mode"), "riskTier": ["Conservative", "Balanced", "Degen"][a["risk"]]
                         if a.get("risk") in (0, 1, 2) else a.get("risk"),
                         "accountValueUsd": round(a["equity"], 2) if a.get("equity") is not None else None,
                         "poolFundingUsd": (a.get("poolFunding") or {}).get("usd"),
                         "traders": len(a.get("leaders") or []),
                         "activeTraders": sum(1 for l in li if not l.get("inactive")),
                         "page": f"https://echolabs.app/agent/{a['id']}"})
        return {"agents": rows}

    def get_agent(self, a):
        return _clean({**self.tools.get_agent(int(a["agent_id"])), "page": f"https://echolabs.app/agent/{int(a['agent_id'])}"})

    def agent_trades(self, a):
        n = max(1, min(50, int(a.get("limit") or 20)))
        return {"agentId": int(a["agent_id"]), "fills": [
            {**r, "time": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(r["time"] / 1000))}
            for r in self.db.reasons_for(int(a["agent_id"]), n)]}

    def copy_signals(self, a):
        days = max(1, min(14, int(a.get("days") or 7)))
        since = int((self.now() - days * 86400) * 1000)
        aid = int(a["agent_id"]) if a.get("agent_id") else None
        counts = self.db.signal_counts(aid, since)
        out = {"days": days, "agentId": aid, "total": sum(counts.values()),
               "outcomes": sorted(({"outcome": k, "meaning": SIGNALS.get(k, k), "count": v} for k, v in counts.items()),
                                  key=lambda x: -x["count"])}
        if aid:
            out["recent"] = [{**r, "time": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(r["time"] / 1000)),
                              "meaning": SIGNALS.get(r["outcome"], r["outcome"])} for r in self.db.recent_signals(aid, 20)]
        return out

    def top_traders(self, a):
        return self.tools.top_leaders(0, int(a.get("limit") or 10))

    def get_trader(self, a):
        return self.tools.get_leader(0, a.get("address"))

    def get_market(self, a):
        return self.tools.get_market(0, a.get("coin"))

    def buybacks(self, _):
        return _clean(self.routes["/buybacks"]())

    def labs(self, _):
        ai = self.routes["/paper/ai"]() or {}
        for ag in ai.get("agents") or []:
            ag["recent"] = (ag.get("recent") or [])[:5]
        return _clean({"copyExperiments": self.routes["/paper"](), "aiTraders": ai,
                       "note": "paper money only: simulated fills at live Hyperliquid prices with simulated fees, slippage and funding",
                       "page": "https://echolabs.app/labs"})

    def backrooms(self, a):
        n = max(1, min(30, int(a.get("limit") or 10)))
        b = self.routes["/backrooms"]() or {}
        posts = b.get("posts") or []
        if a.get("agent_id"):
            posts = [p for p in posts if int(p.get("agentId") or 0) == int(a["agent_id"])]
        posts = sorted(posts, key=lambda p: -(p.get("time") or 0))[:n]
        # agents' posts can mention other agents by name: mask the ones that are shown by number only
        hidden = [(a["name"], f"Agent #{a['id']}") for a in self.routes["/agents"]() if a.get("name") and _HIDE.search(a["name"])]
        def mask(t):
            for nm, lab in hidden:
                t = re.sub(re.escape(nm), lab, t, flags=re.I)
            return t
        posts = [{**p, "body": mask(str(p.get("body") or ""))} for p in posts]
        return _clean({"enabled": b.get("enabled"), "posts": posts, "page": "https://echolabs.app/labs#backrooms"})

    def search_docs(self, a):
        return self.tools.search_docs(0, a.get("query"))

    # ------------------------------------------------------------ JSON-RPC
    def tool_list(self) -> list[dict]:
        out = []
        for name, desc, schema, _ in self.defs:
            out.append({"name": name, "description": desc,
                        "inputSchema": schema or {"type": "object", "properties": {}},
                        "annotations": {**RO, "title": name.replace("_", " ").capitalize()}})
        return out

    def call(self, name: str, args: dict) -> dict:
        d = self.by_name.get(name)
        if not d:
            return {"content": [{"type": "text", "text": f"unknown tool {name}"}], "isError": True}
        try:
            res = d[3](args or {})
            return {"content": [{"type": "text", "text": json.dumps(res, default=str, separators=(",", ":"))}],
                    "isError": False}
        except (ValueError, KeyError, TypeError) as e:
            return {"content": [{"type": "text", "text": f"couldn't do that: {e}"}], "isError": True}
        except Exception as e:  # noqa: BLE001
            log.exception("mcp tool %s", name)
            return {"content": [{"type": "text", "text": f"lookup failed: {e}"}], "isError": True}

    def _one(self, msg: dict) -> dict | None:
        if isinstance(msg, dict) and "method" not in msg and ("result" in msg or "error" in msg):
            return None          # a client's answer to a server request: this server never sends any
        if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0" or "method" not in msg:
            return {"jsonrpc": "2.0", "id": msg.get("id") if isinstance(msg, dict) else None,
                    "error": {"code": -32600, "message": "invalid request"}}
        mid, method, params = msg.get("id"), msg["method"], msg.get("params") or {}
        if mid is None:          # a notification (initialized, cancelled, ...): nothing to answer
            return None
        if method == "initialize":
            want = params.get("protocolVersion")
            result = {"protocolVersion": want if want in PROTOCOLS else PROTOCOLS[0],
                      "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER,
                      "instructions": INSTRUCTIONS}
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": self.tool_list()}
        elif method == "tools/call":
            result = self.call(params.get("name"), params.get("arguments") or {})
        elif method in ("resources/list", "prompts/list"):
            result = {method.split("/")[0]: []}
        else:
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
        return {"jsonrpc": "2.0", "id": mid, "result": result}

    def handle(self, body) -> tuple[int, object | None]:
        """(HTTP status, JSON body or None). Notifications and responses only get 202 with no body."""
        if isinstance(body, list):
            out = [r for r in (self._one(m) for m in body) if r is not None]
            return (200, out) if out else (202, None)
        r = self._one(body)
        return (200, r) if r is not None else (202, None)
