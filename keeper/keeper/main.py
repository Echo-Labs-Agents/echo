"""Entry point for the Railway service: python -m keeper.main"""

from __future__ import annotations

import logging
import threading

from . import config
from .chain import Chain
from .bridge import EnsoBridge
from .controls import Controls, close_message, message as controls_message, validate as validate_controls, validate_close
from .copier import Copier
from .keystore import KeyStore
from .modes import Modes, mode_message, withdraw_message
from .onboard import Onboarder
from .withdraw import SettledReports, Withdrawer
from .payments import Payments, policy_message, session_message, validate as validate_policy, SESSION_MAX_MS
from .x402 import Payer, X402Server
from .base import BaseRail
from .backrooms import Backrooms, Writer
from .chat import LLM as ChatLLM, Chat, ChatTools
from .breakdown import Breakdowns
from .locks import TransferLocks
from .buyback import Buybacks, ElysiumBuyer
from .pool_burn import PoolBurn
from .payments import origin_of
from .deposits import DepositWatcher
from .db import DB
from .feed import Feed, serve
from .export import TrainingExport
from .mcp import EchoMCP
from .journal import Journal
from .funding import Funder
from .hl import HL
from .jobs import Jobs
from .leader_perf import LeaderPerf
from .dipbuy import DipBuyer, sell_message as dip_sell_message, validate_sell as validate_dip_sell
from .telegram import TelegramAlerts, TelegramAPI
from .paperlab import PaperLab, default_experiments
from .ailab import AILab


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    log = logging.getLogger("echo")
    cfg = config.load()
    log.info("starting Echo keeper (testnet=%s, dry_run=%s, agent keys=%d, auto_fund=%s)",
             cfg.hl_testnet, cfg.dry_run, len(cfg.hl_agent_keys), bool(cfg.funding_key) and cfg.auto_fund)

    db = DB(cfg.db_path)
    feed = Feed()
    hl = HL(cfg.hl_testnet, cfg.hl_agent_keys, with_ws=True)
    chain = Chain(cfg.elysium_rpc, cfg.chain_id, cfg.operator_key, cfg.registry, cfg.pool,
                  cfg.router, cfg.splitter, dry_run=cfg.dry_run)
    controls = Controls(db)
    modes = Modes(db)
    copier = Copier(hl, chain, db, feed, cfg.slippage, cfg.dry_run, controls)
    copier.pool_risk, copier.modes = cfg.pool_risk, modes
    copier.pool_risk_until = cfg.pool_risk_until
    copier.pool_tp = cfg.pool_tp_pct
    copier.fresh_only = cfg.copy_fresh_only
    try:
        chain.check_wiring()  # pool + splitter must belong to this registry
    except Exception:
        if chain.nft:
            raise  # on v2 a mismatch means payouts or profit shares would follow the wrong agents: don't start
        log.exception("contract wiring check failed (v1 registry: starting anyway)")
    copier.sync_agents()
    if not cfg.dry_run:
        copier.recheck_stopped()

    funder = None
    if cfg.funding_key:
        funder = Funder(hl, db, feed, cfg.funding_key, cfg.slippage,
                        cfg.hyperevm_rpc if cfg.auto_core_deposit else None, cfg.dry_run, controls, modes)
        log.info("funding wallet %s", funder.address)

    bridge = None
    if cfg.funding_key and cfg.auto_bridge:
        if not cfg.enso_api_key:
            log.warning("AUTO_BRIDGE=true but ENSO_API_KEY is empty: bridge disabled")
        else:
            bridge = EnsoBridge(cfg.elysium_rpc, cfg.chain_id, cfg.funding_key, cfg.enso_api_key, db, feed,
                                cfg.bridge_max_fee_bps, int(cfg.bridge_min_hype * 1e18), cfg.dry_run)
            log.info("Enso bridge on (max fee %d bps, min %.2f HYPE)", cfg.bridge_max_fee_bps, cfg.bridge_min_hype)

    deposits = DepositWatcher(hl, db, feed, funder.address if funder else None, controls)

    withdrawer = Withdrawer(hl, db, feed, controls, modes, cfg.hl_account_keys, cfg.buyback_wallet,
                            cfg.dev_wallet, cfg.dry_run)
    withdrawer.refresh = deposits.check_one

    # automatic onboarding: keys the keeper creates live in its own encrypted keystore
    keys = None
    onboarder = None
    if cfg.keystore_secret and cfg.seal_public_key:
        keys = KeyStore(db, cfg.keystore_secret, cfg.seal_public_key)
        hl.agent_keys.update(keys.api_keys())
        withdrawer.keys.update(keys.usable_account_keys(modes.own_ids()))
        if not cfg.pool_payments:  # pool payments off: no pool agent keeps a usable key
            for r in db.q("SELECT agent_id FROM agent_keys WHERE done=1 AND account_key_enc IS NOT NULL"):
                if r["agent_id"] not in modes.own_ids():
                    keys.wipe_usable(r["agent_id"])
                    log.info("agent %s: pool payments are off, wiped its usable account key", r["agent_id"])
        if cfg.auto_onboard and cfg.funding_key:
            onboarder = Onboarder(hl, chain, db, feed, keys, modes, cfg.funding_key, withdrawer, cfg.dry_run,
                                  keep_pool_keys=cfg.pool_payments)
            log.info("automatic agent setup on")
    else:
        log.warning("KEYSTORE_SECRET / SEAL_PUBLIC_KEY not set: new agents need `echo.sh new-agent` by hand")

    # agent payments (x402 on Hyperliquid): own-funds agents pay from their own account, within a signed policy
    payments = Payments(db)
    # payment settings saved before agents were NFTs carry no owner: while still on v1 (no transfers
    # possible) they belong to the deployer. On v2, settings whose owner isn't the holder are reset.
    for aid, why in payments.reconcile_owners({a.id: a.deployer for a in copier.agents.values()},
                                              backfill=not chain.nft):
        log.warning("agent %s payment settings: %s", aid, why)
    pool_pay = {"enabled": cfg.pool_payments, "dailyUsd": cfg.pool_pay_daily_usd, "perPaymentUsd": cfg.pool_pay_per_usd,
                "services": [{"origin": origin_of(s["origin"]), "payTo": str(s["payTo"]).lower()}
                             for s in (cfg.pool_pay_services or [])]}
    pool_keys = dict(cfg.hl_pool_pay_keys or {})

    def payment_key(agent):
        """The key an agent pays with. Own funds: its withdrawal key. Pool: a SEPARATE map, only when
        POOL_PAYMENTS is on; pool keys never go into withdrawer.keys (that would allow withdrawals)."""
        acct = (agent.vault or "").lower()
        if modes.get(agent.id) == "own":
            return withdrawer.keys.get(acct)
        if not cfg.pool_payments:
            return None
        return pool_keys.get(acct) or (keys.account_key(agent.id) if keys else None)

    base_rail = BaseRail(hl, cfg.base_rpc_url, cfg.hl_testnet) if cfg.base_payments else None
    payer = Payer(hl, db, feed, payments, controls, modes, payment_key, cfg.hl_testnet, cfg.dry_run,
                  base=base_rail, topup_usd=cfg.base_topup_usd, pool=pool_pay)
    if cfg.pool_payments:
        log.info("pool agent payments ON: %d Echo-approved service(s), caps $%s/day $%s/payment, %d key(s) loaded",
                 len(pool_pay["services"]), cfg.pool_pay_daily_usd, cfg.pool_pay_per_usd, len(pool_keys))
    x402 = None
    if cfg.x402_sell and cfg.buyback_wallet:
        x402 = X402Server(hl, db, chain, cfg.buyback_wallet, cfg.hl_testnet, cfg.echo_token, base_url=cfg.public_url)
        log.info("x402 paid endpoints on: revenue to the buyback wallet %s", cfg.buyback_wallet)

    backrooms = Backrooms(hl, db, feed, Writer(cfg.anthropic_api_key, cfg.backrooms_model),
                          agents=lambda: list(copier.agents.values()), equity=lambda i: copier.equity.get(i),
                          daily_cap=cfg.backrooms_daily_posts)
    if backrooms.enabled:
        log.info("backrooms on: agents post about their trades (%s, up to %d posts/day)", cfg.backrooms_model, cfg.backrooms_daily_posts)
    buyer = None
    if cfg.buybacks and cfg.buyback_key and cfg.buyback_contract:
        buyer = ElysiumBuyer(chain.w3, cfg.chain_id, cfg.buyback_key, cfg.buyback_contract)
        log.info("buybacks on: %d a day at random times, up to %s HYPE each, from %s via %s", cfg.buyback_buys_per_day,
                 cfg.buyback_max_hype, buyer.address, cfg.buyback_contract)
    buybacks = Buybacks(db, feed, buyer, max_hype=cfg.buyback_max_hype, min_hype=cfg.buyback_min_hype,
                        keep_hype=cfg.buyback_keep_hype, buys_per_day=cfg.buyback_buys_per_day, dry_run=cfg.dry_run)
    # 30% of each daily pool payout goes to the buy-and-burn wallet (the address the buybacks spend from)
    burn_to = buyer.address if buyer else (cfg.buyback_wallet or None)
    pool_burn = PoolBurn(db, feed, cfg.pool_burn_bps if cfg.funding_key else 0, burn_to, chain.w3, cfg.chain_id,
                         cfg.funding_key or None, cfg.dry_run)
    if pool_burn.enabled:
        log.info("pool burn on: %d%% of each daily pool payout buys and burns $ECHO (sent to %s)",
                 pool_burn.bps // 100, burn_to)
    elif cfg.pool_burn_bps:
        log.warning("POOL_BURN_BPS is set but there's no buyback wallet or funding key: pool burn off")
    jobs = Jobs(cfg, hl, chain, db, copier, funder, bridge, deposits, modes, onboarder, backrooms, buybacks,
                pool_burn)
    jobs.locks = TransferLocks(chain, hl, copier, modes)
    threading.Thread(target=jobs.locks.loop, name="locks", daemon=True).start()
    # copied-trade scorecard: benches leaders whose copies lose agents money, assigns stand-ins
    leader_perf = LeaderPerf(hl, copier, db, feed)
    jobs.leader_perf = leader_perf
    threading.Thread(target=leader_perf.loop, name="leader-perf", daemon=True).start()
    # dip buys: HYPE/KNTQ bought on dips with the slice of pool funding each deployer sets aside
    dips = DipBuyer(hl, db, copier, feed, dry_run=cfg.dry_run)
    threading.Thread(target=dips.loop, name="dip-buys", daemon=True).start()
    if bridge and pool_burn.enabled:
        # leave what the burn is owed on Elysium, and bridge nothing while a payout's split isn't recorded yet
        bridge.reserve = lambda: (10**30 if getattr(jobs, "_pending_payout_tx", None) else pool_burn.owed())
    copier.min_bump = cfg.copy_min_bump
    copier.catch_up = cfg.copy_catch_up
    copier.start_workers(cfg.copy_workers)
    log.info("copying on %d workers", cfg.copy_workers)
    threading.Thread(target=jobs.loop, name="jobs", daemon=True).start()

    def on_owner_change(a, old: str, new: str) -> None:
        """An agent's NFT changed hands: the new holder controls it from now on."""
        import time as _t
        payments.reset_for_new_owner(a.id)
        log.warning("agent %s changed hands: %s -> %s (payment settings reset)", a.id, old, new)
        event = {"type": "transferred", "agentId": a.id, "name": a.name, "from": old.lower(), "to": new.lower(),
                 "time": int(_t.time() * 1000)}
        db.push_feed(event)
        feed.broadcast(event)

    copier.on_owner_change = on_owner_change

    def leader_info(a, l: str, benches: dict, standins: dict, copied: dict) -> dict:
        import time as _t
        row = db.leader(l) or {}
        b = benches.get(l.lower())
        benched = bool(b and b["until"] > _t.time())
        s = standins.get(a.id, {}).get(l.lower())
        on = controls.get(a.id).get("standIns", True)
        return {"address": l, "inactive": bool(row.get("inactive")), "slipping": bool(row.get("slipping")),
                "lastFillMs": row.get("lastFillMs"),
                "benched": {"until": b["until"] * 1000, "reason": b["reason"]} if benched else None,
                "standIn": s if (s and on) else None,
                "copied": copied.get(l.lower())}

    def agents_view():
        out = []
        benches, standins, copied = db.bench_rows(), db.standins(), leader_perf.view()["leaders"]
        for a in copier.agents.values():
            st = db.agent(a.id)
            out.append({
                "id": a.id, "name": a.name, "status": a.status, "deployer": a.deployer.lower(), "leaders": a.leaders, "account": a.vault, "createdAt": a.created_at,
                "equity": copier.equity.get(a.id), "hwm_usd": st["hwm_usd"] if st else None,
                # pool payouts received: shown on the site next to trading PnL, never counted as profit
                "poolFunding": ({"usd": st["pool_usd"] or 0, "count": st["pool_count"] or 0, "lastMs": st["pool_last_ms"] or 0}
                                if st and "pool_usd" in st.keys() else None),
                "hasKey": hl.has_key(a.vault),
                "risk": a.risk,
                "caps": {"maxLeverage": a.caps.max_leverage, "maxPositionBps": a.caps.max_position_bps,
                         "dailyStopBps": a.caps.daily_stop_bps},
                "controls": controls.public(a.id),
                "defaultTpPct": copier.default_tp(a.id),   # the pool take profit, used while controls.tpPct is unset
                "mode": modes.get(a.id),
                "dip": dips.view(a.id),
                "leaderInfo": [leader_info(a, l, benches, standins, copied) for l in a.leaders],
                "nft": chain.nft, "transferLocked": jobs.locks.state.get(a.id, True), "creator": chain.creator_of(a.id),
                "modeLocked": modes.is_set(a.id) or modes.ever_pool_funded(a.id)
                              or (bool(int(a.vault, 16)) and a.vault.lower() not in withdrawer.keys
                                  and not (keys and keys.has_usable(a.id))),
                "withdrawals": modes.get(a.id) == "own" and withdrawer.enabled(a.vault),
                "payments": (payments.public(a.id, copier.equity.get(a.id)) if modes.get(a.id) == "own"
                             else payments.public(a.id, copier.equity.get(a.id), pool_pay) if cfg.pool_payments
                             else None),
            })
        return out

    def copy_signals_view(q):
        """What leader trades led to over the last N days (default 7): copied, or why not. ?agent= for one agent."""
        import time as _t
        days = max(1, min(14, int(q.get("days", "7") or 7)))
        since = int((_t.time() - days * 86400) * 1000)
        if q.get("agent"):
            aid = int(q["agent"])
            return {"days": days, "counts": db.signal_counts(aid, since), "recent": db.recent_signals(aid, 50)}
        return {"days": days, "counts": db.signal_counts(None, since),
                "byAgent": {str(k): v for k, v in db.signal_counts_by_agent(since).items()}}

    status_cache: dict = {"at": 0.0, "body": None}

    def status_view():
        import time as _t
        if _t.time() - status_cache["at"] > 15 or status_cache["body"] is None:
            body = chain.status()
            body["dryRun"] = cfg.dry_run
            body["hlTestnet"] = cfg.hl_testnet
            status_cache.update(at=_t.time(), body=body)
        # copy health: fresh trades that expired before their agent handled them (should stay ~0)
        return {**status_cache["body"], "copyWorkers": cfg.copy_workers, "missedSignals": copier.missed_signals,
                "copySignals7d": db.signal_counts(None, int((_t.time() - 7 * 86400) * 1000))}

    settled_reports = SettledReports(db, controls)
    settled = settled_reports.apply

    def refresh_hwm(body: dict):
        """Read every agent's ledger now so recent top-ups raise the marks before the Mac settles."""
        ids = {int(i) for i in body.get("agent_ids") or []}
        accts = {a.id: a.vault for a in copier.agents.values() if int(a.vault, 16) and (not ids or a.id in ids)}
        for agent_id, account in accts.items():
            deposits.check_one(agent_id, account)
        return {"ok": True, "checked": len(accts)}

    def settle_own(body: dict):
        """Own-funds fee, charged by the keeper under the withdrawal lock when it holds the agent's key."""
        a = copier.agents.get(int(body["agent_id"]))
        if not a or modes.get(a.id) != "own":
            return {"handled": False, "reason": "not an own-funds agent"}
        return withdrawer.settle_fee(a, float(body.get("min_profit") or 0))

    def _signed(body: dict, text_for) -> tuple:
        """Common checks for deployer-signed requests: fresh time, signer == on-chain deployer."""
        import time as _t
        from eth_account import Account as _Acct
        from eth_account.messages import encode_defunct
        agent_id, t_ms, sig = int(body["agentId"]), int(body["time"]), str(body["signature"])
        a = copier.agents.get(agent_id)
        if not a:
            copier.sync_agents()  # just deployed: fetch it now
            a = copier.agents.get(agent_id)
        if not a:
            raise ValueError("unknown agent")
        if abs(_t.time() * 1000 - t_ms) > 10 * 60 * 1000:
            raise ValueError("signature expired: try again")
        signer = _Acct.recover_message(encode_defunct(text=text_for(agent_id, t_ms)), signature=sig)
        _require_holder(a, signer)
        return a, t_ms

    def _require_holder(a, signer: str) -> str:
        """Check against the chain right now, not the cached copy: with agents as NFTs, control moves
        with the token, and a seller must not be able to act in the minutes before the next sync."""
        import time as _t
        try:
            owner = chain.owner_of(a.id)
        except Exception as e:  # noqa: BLE001 - fail closed
            raise ValueError(f"couldn't check who controls this agent right now, try again ({e})") from e
        copier.owner_fresh_at[a.id] = _t.time()
        if owner.lower() != a.deployer.lower():
            old = a.deployer
            a.deployer = owner
            on_owner_change(a, old, owner)
        if signer.lower() != owner.lower():
            raise ValueError("only this agent's holder can do that")
        return owner

    def save_mode(body: dict):
        mode = str(body["mode"])
        a, t_ms = _signed(body, lambda i, t: mode_message(i, mode, t))
        if mode == "own" and int(a.vault, 16) and a.vault.lower() not in withdrawer.keys and not (keys and keys.has_usable(a.id)):
            raise ValueError("this agent is already set up as a pool agent; deploy a new one for your own funds")
        modes.set_once(a.id, mode, t_ms)
        log.info("agent %s funding mode set to %s by its deployer", a.id, mode)
        return {"ok": True, "mode": mode}

    def withdraw(body: dict):
        amount = str(body.get("amount", "all"))
        if amount != "all":
            amount = f"{float(amount):.2f}"
            if float(amount) <= 0:
                raise ValueError("amount must be positive")
        a, t_ms = _signed(body, lambda i, t: withdraw_message(i, amount, t))
        if modes.get(a.id) != "own":
            raise ValueError("only own-funds agents can withdraw; pool agents hold treasury money")
        if t_ms <= modes.last_withdraw_ms(a.id):
            raise ValueError("already handled a newer withdrawal")
        plan = withdrawer.withdraw(a, None if amount == "all" else float(amount), t_ms)
        return {"ok": True, "amount": plan["amount"], "fee": plan["fee"], "dryRun": plan.get("dryRun", False)}

    def save_controls(body: dict):
        """Deployer-signed settings from the site. The wallet signs controls_message(); we check
        the signer is the agent's on-chain deployer, the time is fresh, and it's newer than the last."""
        import json as _json
        import time as _t
        from eth_account import Account as _Acct
        from eth_account.messages import encode_defunct
        agent_id = int(body["agentId"])
        payload, t_ms, sig = str(body["payload"]), int(body["time"]), str(body["signature"])
        a = copier.agents.get(agent_id)
        if not a:
            raise ValueError("unknown agent")
        if abs(_t.time() * 1000 - t_ms) > 10 * 60 * 1000:
            raise ValueError("signature expired: try again")
        row = controls.row(agent_id)
        if row and t_ms <= (row["signed_ms"] or 0):
            raise ValueError("already applied a newer change")
        signer = _Acct.recover_message(encode_defunct(text=controls_message(agent_id, payload, t_ms)), signature=sig)
        _require_holder(a, signer)
        settings = validate_controls(_json.loads(payload), a.caps.max_leverage)
        equity = copier.equity.get(agent_id)
        if equity is None and int(a.vault, 16):
            equity = hl.book(a.vault).account_value
        controls.save(agent_id, settings, t_ms, equity)
        log.info("agent %s settings updated by deployer: %s", agent_id, settings)
        copier._enqueue(("all", agent_id))  # apply now
        if (row and _json.loads(row["settings"] or "{}").get("standIns", True)) != settings["standIns"] or not row:
            threading.Thread(target=leader_perf.refresh_standins, daemon=True).start()  # stand-ins on/off
        return {"ok": True, "controls": controls.public(agent_id)}

    def dip_sell(body: dict):
        """Holder-signed: sell the agent's dip-bought HYPE/KNTQ now, and optionally claim the cash to their wallet."""
        import hashlib as _h
        import json as _json
        import time as _t
        payload = str(body["payload"])
        a, t_ms = _signed(body, lambda i, t: dip_sell_message(i, payload, t))
        req = validate_dip_sell(_json.loads(payload))
        sig = _h.sha256(str(body["signature"]).encode()).hexdigest()
        if db.q("SELECT 1 FROM dip_requests WHERE sig=?", (sig,)):
            raise ValueError("already done: sign a new request")
        db.x("INSERT INTO dip_requests(sig, at) VALUES (?,?)", (sig, int(_t.time())))
        out = dips.sell_now(a, req["assets"], req["claim"], a.deployer)
        return {"ok": True, **out, "dip": dips.view(a.id)}

    def close_positions(body: dict):
        """Holder-signed: close one, several or all of the agent's open positions now."""
        import hashlib as _h
        import json as _json
        import time as _t
        payload = str(body["payload"])
        a, _t_ms = _signed(body, lambda i, t: close_message(i, payload, t))
        req = validate_close(_json.loads(payload))
        sig = _h.sha256(str(body["signature"]).encode()).hexdigest()
        if db.q("SELECT 1 FROM close_requests WHERE sig=?", (sig,)):
            raise ValueError("already done: sign a new request")
        db.x("INSERT INTO close_requests(sig, at) VALUES (?,?)", (sig, int(_t.time())))
        done = copier.close_positions(a, None if req["all"] else set(req["coins"]))
        if not done:
            raise ValueError("no open positions to close")
        return {"ok": all(d["ok"] for d in done), "closed": done}

    def dip_claims_admin(body: dict):
        """The Mac's settle-auto: list pending claims (with each agent's account), or report one paid/failed."""
        if body.get("id") is not None:
            return dips.settle_claim(int(body["id"]), bool(body.get("paid")), str(body.get("note") or ""))
        accts = {a.id: a.vault for a in copier.agents.values()}
        return [{**c, "account": accts.get(c["agent_id"])} for c in dips.claims("pending")]

    def save_payments(body: dict):
        """Deployer-signed spending policy (payments.policy_message)."""
        import json as _json
        payload = str(body["payload"])
        a, t_ms = _signed(body, lambda i, t: policy_message(i, payload, t))
        is_pool = modes.get(a.id) != "own"
        if is_pool and not cfg.pool_payments:
            raise ValueError("pool agents can't pay for things yet")
        if t_ms <= payments.signed_ms(a.id):
            raise ValueError("already applied a newer change")
        policy = (validate_policy(_json.loads(payload), pool_pay["dailyUsd"], pool_pay["perPaymentUsd"], pool_pay["services"])
                  if is_pool else validate_policy(_json.loads(payload)))
        policy["owner"] = a.deployer.lower()  # only good while this wallet holds the agent
        payments.save_policy(a.id, policy, t_ms)
        log.info("agent %s payment policy updated by deployer: on=%s daily=$%s per=$%s services=%d", a.id,
                 policy["enabled"], policy["dailyUsd"], policy["perPaymentUsd"], len(policy["services"]))
        return {"ok": True, "payments": payments.public(a.id, copier.equity.get(a.id), pool_pay if is_pool else None)}

    def payment_session(body: dict):
        """One signature lets this browser ask the agent to fetch paid URLs for up to 24h."""
        import time as _t
        from eth_account import Account as _Acct
        from eth_account.messages import encode_defunct
        agent_id, expires, sig = int(body["agentId"]), int(body["expires"]), str(body["signature"])
        a = copier.agents.get(agent_id)
        if not a:
            raise ValueError("unknown agent")
        now = _t.time() * 1000
        if not now < expires <= now + SESSION_MAX_MS + 60_000:
            raise ValueError("session must end within 24 hours")
        signer = _Acct.recover_message(encode_defunct(text=session_message(agent_id, expires)), signature=sig)
        if signer.lower() != chain.owner_of(agent_id).lower():
            raise ValueError("only this agent's holder can do that")
        payments.add_session(agent_id, expires, sig)
        return {"ok": True}

    def pay(body: dict):
        agent_id, url, sig = int(body["agentId"]), str(body["url"]), str(body.get("session", ""))
        a = copier.agents.get(agent_id)
        if not a:
            raise ValueError("unknown agent")
        expires = payments.session_expires(agent_id, sig)
        if not expires:
            raise ValueError("sign in to your agent again (session expired)")
        from eth_account import Account as _Acct
        from eth_account.messages import encode_defunct
        signer = _Acct.recover_message(encode_defunct(text=session_message(agent_id, expires)), signature=sig)
        if signer.lower() != chain.owner_of(agent_id).lower():
            raise ValueError("this agent has a new holder: sign in again")
        return {"ok": True, **payer.pay(a, url)}

    probe_times: list = []

    def probe(body: dict):
        import time as _t
        now = _t.time()
        probe_times[:] = [t for t in probe_times if now - t < 60][-60:]
        if len(probe_times) >= 30:
            raise ValueError("busy: try again in a minute")
        probe_times.append(now)
        return payer.probe(str(body["url"]))

    def sealed_keys(body: dict):
        """Admin: sealed account keys, for `echo.sh sync-keys` (only your Mac can open them)."""
        return keys.sealed() if keys else []

    def x402_summary():
        """Landing page overview: what agents have paid for over x402, and what Echo's own data has sold."""
        from urllib.parse import urlparse
        rows = [r for r in payments.history(5000) if r["status"] == "paid" and r["origin"] != "base"]
        names = {a.id: a.name for a in copier.agents.values()}
        own = urlparse(cfg.public_url or "").hostname

        def host(o):
            h = urlparse(o).hostname or o
            return "Echo Labs" if h and (h == own or h.startswith("echo-keeper")) else h
        return {
            "payments": len(rows), "usd": round(sum(float(r["usd"] or 0) for r in rows), 4),
            "services": len({host(r["origin"]) for r in rows}), "agents": len({r["agentId"] for r in rows}),
            "sales": x402.public() if x402 else {"count": 0, "usd": 0},
            "recent": [{"agentId": r["agentId"], "name": names.get(r["agentId"], f"AGENT-{r['agentId']}"),
                        "service": host(r["origin"]), "path": urlparse(r["url"]).path, "usd": r["usd"],
                        "rail": "Base" if r["detail"] == "Base" else "Hyperliquid", "time": r["time"], "tx": r["tx"]}
                       for r in rows[:6]],
        }

    # Telegram alerts: holders link their wallet from the site and get their agents' news in a DM
    tg = None
    if cfg.telegram_bot_token:
        def burned_24h():
            import time as _t
            since = (_t.time() - 86400) * 1000
            return sum(b["echo"] for b in buybacks.public()["buys"] if b["time"] >= since)
        tg = TelegramAlerts(db, copier, hl, TelegramAPI(cfg.telegram_bot_token), site_url=cfg.site_url,
                            dump_pct=cfg.telegram_dump_pct, dump_mins=cfg.telegram_dump_mins,
                            daily_hour=cfg.telegram_daily_hour_utc, move_min_usd=cfg.telegram_move_min_usd,
                            burned_24h=burned_24h)
        if tg.start():
            feed.listen(tg.on_feed)
            copier.leader_listeners.append(tg.on_leader_fills)
        else:
            tg = None

    # lab journal: every paper trade with what was known at entry, plus where price went after signals real agents
    # skipped. A training set for the live agents' rules (GET /paper/journal, /paper/journal/summary)
    journal = Journal(db, hl)
    journal.start()
    copier.on_skip = journal.shadow

    # paper-trading lab: simulated agents on live prices, testing settings before real money uses them
    paper = None
    if cfg.paper_lab:
        paper = PaperLab(db, hl, copier._leader_book, journal=journal)
        copier.leader_listeners.append(paper.on_leader_fills)

        def paper_setup():
            import time as _t
            while True:
                try:
                    picks = [l["address"].lower() for l in db.top_leaders(100)
                             if not l.get("slipping") and not l.get("inactive")][:3]
                    for exp in default_experiments():
                        paper.ensure(exp, picks)
                    if paper.leaders() - copier.extra_leaders:
                        copier.extra_leaders |= paper.leaders()
                        copier.rewire()
                except Exception:  # noqa: BLE001
                    log.exception("paper lab setup")
                _t.sleep(600)
        threading.Thread(target=paper_setup, name="paper-setup", daemon=True).start()
        threading.Thread(target=paper.loop, name="paper-lab", daemon=True).start()
        log.info("paper-trading lab on")

    # AI paper traders: six personalities, $10k paper each, deciding their own perps trades from crypto + macro
    ai = None
    if cfg.ai_lab and cfg.anthropic_api_key:
        ai = AILab(db, hl, ChatLLM(cfg.anthropic_api_key, cfg.ai_lab_model or cfg.chat_model),
                   every_min=cfg.ai_lab_every_min, web_search=cfg.chat_web_search, journal=journal)
        ai.start()

    def tg_link(body: dict):
        if not tg:
            raise ValueError("Telegram alerts aren't set up yet")
        return tg.link_code(body)

    breakdowns = Breakdowns(hl, copier)
    chat = Chat(db, ChatLLM(cfg.anthropic_api_key if cfg.chat else "", cfg.chat_model),
                ChatTools(hl, db, agents_view=agents_view, breakdowns=breakdowns, leader_perf=leader_perf, site_url=cfg.site_url),
                owner_of=chain.owner_of, user_daily=cfg.chat_daily_per_holder, global_daily=cfg.chat_daily_total,
                web_search=cfg.chat_web_search)
    if chat.enabled:
        log.info("chat on: holders can talk to their agents (%s, %d messages/holder/day)", cfg.chat_model, cfg.chat_daily_per_holder)
    routes = {
        "/x402-summary": x402_summary,
        "/breakdown": breakdowns.all,
        "/feed": lambda q: (db.recent_feed_of(q["type"], max(1, min(50, int(q.get("n", "20") or 20))))
                            if q.get("type") else db.recent_feed(50)),
        # why each agent fill happened (one line per fill), for the agent terminal's activity list
        "/trade-reasons": lambda q: db.reasons_for(int(q.get("agent", "0")), 500),
        "/copy-signals": copy_signals_view,
        "/leaders": lambda: [{**l, "copied": leader_perf.view()["leaders"].get(l["address"])}
                             for l in db.top_leaders(100)],
        "/leader-scorecard": lambda: {**leader_perf.view(), "benched": {
            a: {**b, "until": b["until"] * 1000, "since": b["since"] * 1000} for a, b in db.bench_rows().items()}},
        "/agents": agents_view,
        "/tg": lambda: tg.public() if tg else {"enabled": False, "bot": None},
        "/paper": lambda: paper.public() if paper else [],
        # every paper trade with its entry features and outcome (?source=paper|ai, ?status=open|closed, ?limit= up to 5000)
        "/paper/journal": lambda q: journal.rows(q.get("source") or None, int(q.get("limit", "500") or 500), q.get("status") or None),
        # which of those features separate winners from losers, and what skipped live signals would have done
        "/paper/journal/summary": lambda q: journal.summary(q.get("source") or None),
        "/paper/ai": lambda: ai.public() if ai else None,
        "/status": status_view,
        "/payments": lambda: payments.history(500),
        "/backrooms": lambda: backrooms.public(200),
        "/buybacks": lambda: {**buybacks.public(), "poolBurn": pool_burn.public()},
        "/funding-plan": lambda: [
            {"epoch": r["epoch"], "agent_id": r["agent_id"], "amount_wei": r["amount_wei"], "tx": r["tx"],
             "status": r["status"]}
            for r in db.q("SELECT * FROM funding_plan ORDER BY epoch DESC, agent_id LIMIT 1000")
        ],
    }
    # MCP: the same read-only data for Claude, ChatGPT, Cursor and other MCP clients (POST /mcp)
    mcp = EchoMCP(routes, ChatTools(hl, db, agents_view=agents_view, breakdowns=breakdowns, leader_perf=leader_perf,
                                    site_url=cfg.site_url), db)
    serve(cfg.port, feed, routes, post_routes={"/admin/settled": settled, "/admin/sealed-keys": sealed_keys,
                                "/admin/refresh-hwm": refresh_hwm, "/admin/settle-own": settle_own,
                                "/admin/dip-claims": dip_claims_admin,
                                "/admin/export": TrainingExport(db, hl, lambda: list(copier.agents.values())).bundle},
          admin_token=cfg.admin_token,
       public_post_routes={"/agents/settings": save_controls, "/agents/mode": save_mode,
                           "/agents/withdraw": withdraw, "/agents/payments": save_payments,
                           "/agents/payments/session": payment_session, "/agents/pay": pay,
                           "/agents/probe": probe, "/agents/dip-sell": dip_sell, "/tg/link-code": tg_link,
                           "/agents/close": close_positions,
                           "/agents/chat/session": chat.start_session, "/agents/chat/history": chat.get_history,
                           "/agents/chat/send": chat.send, "/agents/chat/poll": chat.poll,
                           "/agents/chat/action": chat.action_result, "/agents/chat/forget": chat.forget},
       x402=x402, mcp=mcp)


if __name__ == "__main__":
    main()
