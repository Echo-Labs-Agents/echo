"""Operator CLI. Runs on your Mac (through ./echo.sh), never on Railway.

    status                          agents on-chain + what the keeper service sees
    new-agent <agent_id> [--execute]
                                    give a deployed agent its own Hyperliquid account:
                                    create account -> activate it with a little USDC from the
                                    funding wallet -> approve a trade-only API wallet ->
                                    AgentRegistry.activate(agent_id, account)
    keys-json                       HL_AGENT_KEYS for Railway (account -> API wallet key)
    scout                           score leaders now
    distribute-now                  run today's DailyPool payout now
    settle-withdraw [--execute]     move 60% of each agent's new profit to the funding wallet
    settle-finalize <hype_wei> [--execute]
                                    split HYPE that arrived on Elysium across pending
                                    settlements and call ProfitSplitter.settle
    settle-auto [--execute]         the whole settlement, automatically and resumably (see
                                    settle_pipeline.py); run hourly by launchd on this Mac

Agent account keys (which can withdraw) live only in the local keystore file
(AGENT_KEYSTORE, chmod 600). Railway only ever gets the API wallet keys.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import stat
import sys
import time
import urllib.request

from eth_account import Account
from hyperliquid.exchange import Exchange

from . import config, scout
from .chain import Chain
from .db import DB
from .hl import HL, action_ok
from .sizing import own_fee, settle_args_from_hype, settleable_profit, withdraw_for_profit

log = logging.getLogger("cli")

ACTIVATION_USD = float(os.environ.get("ACTIVATION_USD", "2"))


# ---------------------------------------------------------------- keystore

def _keystore_path() -> str:
    return os.environ.get("AGENT_KEYSTORE", "./agents.json")


def load_keystore() -> dict[str, dict]:
    p = _keystore_path()
    if not os.path.exists(p):
        return {}
    with open(p) as f:
        return json.load(f)


def save_keystore(ks: dict[str, dict]) -> None:
    p = _keystore_path()
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(ks, f, indent=2)
    os.chmod(tmp, stat.S_IRUSR | stat.S_IWUSR)
    os.replace(tmp, p)


# ---------------------------------------------------------------- helpers

def _chain(cfg: config.Config, dry: bool) -> Chain:
    return Chain(cfg.elysium_rpc, cfg.chain_id, cfg.operator_key, cfg.registry, cfg.pool,
                 cfg.router, cfg.splitter, dry_run=dry)


def _funding() -> Account:
    key = os.environ.get("FUNDING_KEY", "").strip()
    if not key:
        sys.exit("FUNDING_KEY is not set")
    return Account.from_key(key)


def _service(path: str, body: dict | None = None):
    url = os.environ.get("KEEPER_URL", "").rstrip("/")
    if not url:
        return None
    headers = {"User-Agent": "echo-cli", "Content-Type": "application/json"}
    data = None
    if body is not None:
        headers["X-Admin-Token"] = os.environ.get("ADMIN_TOKEN", "")
        data = json.dumps(body).encode()
    req = urllib.request.Request(f"{url}{path}", data=data, headers=headers, method="POST" if data else "GET")
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r)


# ---------------------------------------------------------------- commands

def cmd_status(cfg, db, args):
    chain = _chain(cfg, True)
    ks = load_keystore()
    svc = {a["id"]: a for a in (_service("/agents") or [])}
    for a in chain.agents():
        s = svc.get(a.id, {})
        print(json.dumps({
            "id": a.id, "name": a.name, "status": a.status, "account": a.vault, "leaders": a.leaders,
            "inKeystore": str(a.id) in ks, "keeperHasKey": s.get("hasKey"),
            "equity": s.get("equity"), "hwm_usd": s.get("hwm_usd"),
        }))
    epoch = chain.pool.functions.currentEpoch().call()
    active, per = chain.pool.functions.preview().call()
    print(f"pool: epoch {epoch}, distributed={chain.pool.functions.distributed(epoch).call()}, "
          f"would pay {active} agents {per / 1e18:.4f} HYPE each")


def cmd_new_agent(cfg, db, args):
    chain = _chain(cfg, not args.execute)
    agent = next((a for a in chain.agents() if a.id == args.agent_id), None)
    if not agent:
        sys.exit(f"agent {args.agent_id} not found in the registry")
    if agent.status != "Pending":
        sys.exit(f"agent {args.agent_id} is {agent.status}, expected Pending")

    hl = HL(cfg.hl_testnet, with_ws=False)
    funding = _funding()
    float_usd = hl.withdrawable(funding.address)
    print(f"agent {agent.id} {agent.name} (deployer {agent.deployer})")
    print(f"funding wallet {funding.address} has ${float_usd:,.2f} USDC on Hyperliquid perps")
    if float_usd < ACTIVATION_USD:
        sys.exit(f"funding wallet needs at least ${ACTIVATION_USD} USDC on Hyperliquid to activate the account")

    ks = load_keystore()
    entry = ks.get(str(agent.id))
    if not entry:
        acct = Account.create()
        entry = {"account": acct.address, "account_key": acct.key.hex() if acct.key.hex().startswith("0x") else "0x" + acct.key.hex()}
        if args.execute:
            ks[str(agent.id)] = entry
            save_keystore(ks)
    account = entry["account"]
    if not args.execute:
        print(f"dry run: would create a new Hyperliquid account for this agent, send it ${ACTIVATION_USD} USDC "
              f"from the funding wallet, approve a trade-only API wallet, and activate it on-chain. Add --execute.")
        return
    print(f"agent account: {account}")

    if not entry.get("activated"):
        resp = Exchange(funding, hl.url).usd_transfer(ACTIVATION_USD, account)
        print("activate:", json.dumps(resp))
        if not action_ok(resp):
            sys.exit("activation transfer failed")
        entry["activated"] = True
        save_keystore(ks)
        time.sleep(2)

    if not entry.get("api_key"):
        acct = Account.from_key(entry["account_key"])
        result, api_key = Exchange(acct, hl.url).approve_agent(f"echo-{agent.id}")
        print("approve:", json.dumps(result))
        if not action_ok(result):
            sys.exit("API wallet approval failed")
        entry["api_key"] = api_key
        entry["api_address"] = Account.from_key(api_key).address
        save_keystore(ks)

    if not entry.get("manual_mode"):
        # Hyperliquid's default "unified" account keeps USDC in one shared spot/perps pool, which
        # reports perps equity as 0. The keeper sizes trades from perps equity, so switch each
        # agent account to classic separate balances ("Manual" in the app, "disabled" in the API).
        acct = Account.from_key(entry["account_key"])
        ex = Exchange(acct, hl.url)
        try:
            if hasattr(ex, "user_set_abstraction"):
                r = ex.user_set_abstraction(acct.address, "disabled")
            else:
                r = Exchange(Account.from_key(entry["api_key"]), hl.url, account_address=account).agent_set_abstraction("i")
            print("account mode -> manual:", json.dumps(r))
            if action_ok(r):
                entry["manual_mode"] = True
                save_keystore(ks)
        except Exception as e:  # noqa: BLE001
            print(f"could not switch the account to manual mode ({e}). Do it in the Hyperliquid app: "
                  f"Portfolio -> Account Type -> Manual, signed in as {account}.")

    tx = chain.activate(agent.id, account)
    print(f"AgentRegistry.activate({agent.id}, {account}): {tx}")
    print("Now push the new API key to Railway: ./echo.sh railway-keys")


def cmd_keys_json(cfg, db, args):
    ks = load_keystore()
    print(json.dumps({e["account"].lower(): e["api_key"] for e in ks.values() if e.get("api_key")}))


def cmd_scout(cfg, db, args):
    hl = HL(cfg.hl_testnet, with_ws=False)
    rows = scout.refresh(hl, cfg.hl_testnet)
    db.save_leaders(rows)
    for r in rows[:20]:
        print(f"{r['score']:6.1f}  {'SLIP' if r['slipping'] else '    '}  {r['address']}  "
              f"roi30d={r.get('roi30d')}  dd={r.get('maxDrawdown30d')}")


def cmd_distribute(cfg, db, args):
    ch = _chain(cfg, False)
    if ch.distributed_today():
        sys.exit("today's payout already ran (one per UTC day); the next one is at 00:00 UTC")
    active, bal = ch.pool_ready()
    print(f"pool: {bal / 1e18:.4f} HYPE, {active} active agent(s)")
    if (active == 0 or bal < active) and not args.force:
        sys.exit("not running it: with an empty pool or no active agents it would use up today's only payout "
                 "and pay nobody. Add --force if you really want that.")
    tx, funded = ch.distribute()
    print(f"tx={tx} funded={len(funded)}  (the keeper service picks up AgentFunded on its own daily run;"
          f" run this only if the service is down)")


def cmd_settle_withdraw(cfg, db, args):
    """For each agent: profit = equity - high-water mark. Withdraw 60% of it to the funding wallet;
    40% stays in the agent. Reports the new high-water mark to the keeper service."""
    funding = _funding()
    _withdraw_profits(cfg, db, funding.address, args.execute)
    if not args.execute:
        print("dry run: add --execute to withdraw")
    else:
        print("Next: sell the USDC for HYPE, bridge it to the operator wallet on Elysium, then settle-finalize.")


def _settlement_cols(db) -> None:
    for col in ("hwm_usd REAL", "hwm_from REAL", "acked INTEGER DEFAULT 1"):
        try:
            db.x(f"ALTER TABLE settlements ADD COLUMN {col}")
        except Exception:  # noqa: BLE001 - already there
            pass


def _report(db, row) -> bool:
    """Tell the keeper about one withdrawal (new mark relative to the mark we read). Safe to repeat."""
    try:
        _service("/admin/settled", {"agent_id": int(row["agent_id"]), "hwm_usd": row["hwm_usd"],
                                    "hwm_from": row["hwm_from"], "withdrawn_usd": row["withdrawn_usd"],
                                    "key": f"settle-{row['id']}-{row['created']}"})
    except Exception as e:  # noqa: BLE001
        print(f"  couldn't report agent {row['agent_id']}'s new high-water mark yet ({e}); next run retries")
        return False
    db.x("UPDATE settlements SET acked=1 WHERE id=?", (row["id"],))
    return True


def _settle_own(cfg, hl, db, agent_id: int, entry: dict, equity: float, hwm: float, execute: bool) -> None:
    """Own-funds agent: the deployer keeps 80% of new profit (it stays in the agent); 10% goes to the
    buyback wallet and 10% to the dev wallet, sent on Hyperliquid. No ProfitSplitter involved.
    The keeper charges it when it holds the agent's key (under its withdrawal lock, so a withdrawal at
    the same moment can't charge the same profit twice); otherwise it's done here."""
    profit = settleable_profit(equity, hwm, cfg.min_profit_usd)
    if not profit:
        print(f"agent {agent_id} (own funds): equity ${equity:,.2f} vs hwm ${hwm:,.2f}, nothing to settle")
        return
    fee, buyback, dev = own_fee(profit)
    bw, dw = os.environ.get("BUYBACK_WALLET", ""), os.environ.get("DEV_WALLET", "")
    print(f"agent {agent_id} (own funds): profit ${profit:,.2f} -> fee ${fee:,.2f} "
          f"(${buyback:,.2f} buybacks to {bw}, ${dev:,.2f} dev to {dw}); deployer keeps the rest in the agent")
    if not execute:
        return
    r = _service("/admin/settle-own", {"agent_id": agent_id, "min_profit": cfg.min_profit_usd}) or {}
    if r.get("handled"):
        print(f"  charged by the keeper: fee ${float(r.get('fee') or 0):,.2f}" + (f" ({r['reason']})" if r.get("reason") else ""))
        return
    if not (bw and dw):
        sys.exit("BUYBACK_WALLET and DEV_WALLET must be set")
    ex = Exchange(Account.from_key(entry["account_key"]), hl.url)
    paid = 0.0
    for to, usd in ((bw, buyback), (dw, dev)):
        resp = ex.usd_transfer(usd, to)
        print(json.dumps(resp))
        if not action_ok(resp):
            break
        paid += usd
    if paid <= 0:
        return
    # record first, then report (retried next run if the keeper doesn't answer): a lost report must
    # never mean the same profit is charged again
    _settlement_cols(db)
    db.x("INSERT INTO settlements(agent_id, profit_usd, withdrawn_usd, created, status, hwm_usd, hwm_from, acked) "
         "VALUES (?,?,?,?,?,?,?,0)", (agent_id, profit, paid, int(time.time()), "own_fee", equity - paid, hwm))
    _report(db, db.q("SELECT * FROM settlements ORDER BY id DESC LIMIT 1")[0])


def _withdraw_profits(cfg, db, dest: str, execute: bool) -> tuple[list[int], float]:
    """settle-auto's withdrawal step: pool agents send 60% of new profit to `dest` (the operator wallet);
    own-funds agents pay their fee to the buyback and dev wallets. Returns (settlement row ids, USDC total).

    Safe to interrupt: each withdrawal is written down before it's reported to the keeper, a report that
    didn't get through is retried on the next run, and an agent with an unreported withdrawal is skipped
    until it's reported (so the same profit is never withdrawn twice)."""
    _settlement_cols(db)
    hl = HL(cfg.hl_testnet, with_ws=False)
    ks = load_keystore()
    if execute:
        for row in db.q("SELECT * FROM settlements WHERE acked=0 ORDER BY id"):
            _report(db, row)
        try:
            _service("/admin/refresh-hwm", {})  # count deposits made in the last couple of minutes first
        except Exception as e:  # noqa: BLE001
            raise RuntimeError(f"couldn't refresh high-water marks on the keeper: {e}") from e
    svc = {a["id"]: a for a in (_service("/agents") or [])}
    if not svc:
        raise RuntimeError("KEEPER_URL not reachable: the service holds the high-water marks")
    waiting = {r["agent_id"] for r in db.q("SELECT agent_id FROM settlements WHERE acked=0")}
    ids, total = [], 0.0
    for agent_id, entry in ks.items():
        s = svc.get(int(agent_id))
        if not s or s.get("hwm_usd") is None or not entry.get("account_key"):
            continue
        if int(agent_id) in waiting:
            print(f"agent {agent_id}: last withdrawal not reported to the keeper yet, skipped")
            continue
        try:
            account = entry["account"]
            equity = hl.book(account).account_value
            if s.get("mode") == "own":
                _settle_own(cfg, hl, db, int(agent_id), entry, equity, s["hwm_usd"], execute)
                continue
            profit = settleable_profit(equity, s["hwm_usd"], cfg.min_profit_usd)
            if not profit:
                continue
            out = round(withdraw_for_profit(profit), 2)
            free = hl.withdrawable(account)
            print(f"agent {agent_id}: profit ${profit:,.2f} -> withdraw ${out:,.2f} to {dest} (free ${free:,.2f})")
            if out > free or not execute:
                if out > free:
                    print("  not enough free margin right now; tomorrow's run tries again")
                continue
            resp = Exchange(Account.from_key(entry["account_key"]), hl.url).usd_transfer(out, dest)
            if not action_ok(resp):
                print(f"  withdrawal refused: {json.dumps(resp)}")
                continue
            db.x("INSERT INTO settlements(agent_id, profit_usd, withdrawn_usd, created, hwm_usd, hwm_from, acked) "
                 "VALUES (?,?,?,?,?,?,0)", (int(agent_id), profit, out, int(time.time()), equity - out, s["hwm_usd"]))
            row = db.q("SELECT * FROM settlements ORDER BY id DESC LIMIT 1")[0]
            ids.append(row["id"])
            total += out
            _report(db, row)
        except Exception as e:  # noqa: BLE001 - one agent's trouble shouldn't strand what's already withdrawn
            print(f"agent {agent_id}: {e}")
    return ids, round(total, 2)


def _pay_dip_claims(cfg, db, execute: bool) -> None:
    """Pay holders' dip-buy claims: USDC from the agent's spot balance to the holder's Hyperliquid address,
    signed with the agent's account key (only this Mac has it). Each payment is written down here before
    it's reported, so a report that fails is retried next run without paying twice."""
    db.x("CREATE TABLE IF NOT EXISTS dip_payouts (claim_id INTEGER PRIMARY KEY, agent_id INTEGER, usd REAL, "
         "recipient TEXT, paid_at INTEGER, reported INTEGER DEFAULT 0)")
    for r in db.q("SELECT * FROM dip_payouts WHERE reported=0"):          # paid earlier, report didn't land
        try:
            _service("/admin/dip-claims", {"id": r["claim_id"], "paid": True, "note": "paid"})
            db.x("UPDATE dip_payouts SET reported=1 WHERE claim_id=?", (r["claim_id"],))
        except Exception as e:  # noqa: BLE001
            print(f"dip claim {r['claim_id']}: paid, report still pending ({e})")
    try:
        claims = _service("/admin/dip-claims", {}) or []
    except Exception as e:  # noqa: BLE001
        print(f"dip claims: keeper not reachable ({e})")
        return
    if not claims:
        return
    hl = HL(cfg.hl_testnet, with_ws=False)
    ks = load_keystore()
    usdc = next(t for t in hl.info.spot_meta()["tokens"] if t["name"] == "USDC")
    token = f"USDC:{usdc['tokenId']}"
    for c in claims:
        cid, aid, usd, to = int(c["id"]), int(c["agent_id"]), float(c["usd"]), str(c["recipient"])
        if db.q("SELECT 1 FROM dip_payouts WHERE claim_id=?", (cid,)):
            continue                                                       # already paid: just reporting
        entry = ks.get(str(aid)) or {}
        account = c.get("account") or entry.get("account")
        print(f"dip claim {cid}: agent {aid} pays ${usd:,.2f} to {to}")
        if not entry.get("account_key") or not account:
            print("  no account key on this Mac yet (run sync-keys); next run tries again")
            continue
        if entry.get("account", "").lower() != str(account).lower():
            print("  keystore account doesn't match the agent's account: skipped")
            continue
        have = hl.spot_balance(account, "USDC")
        if have + 1e-6 < usd:
            print(f"  only ${have:,.2f} USDC in the agent's spot balance: claim returned to its bucket")
            if execute:
                _service("/admin/dip-claims", {"id": cid, "paid": False, "note": f"spot USDC {have:.2f} < {usd:.2f}"})
            continue
        if not execute:
            continue
        resp = Exchange(Account.from_key(entry["account_key"]), hl.url).spot_transfer(usd, to, token)
        if not action_ok(resp):
            print(f"  payment refused: {json.dumps(resp)} (next run tries again)")
            continue
        db.x("INSERT INTO dip_payouts(claim_id, agent_id, usd, recipient, paid_at) VALUES (?,?,?,?,?)",
             (cid, aid, usd, to, int(time.time())))
        try:
            _service("/admin/dip-claims", {"id": cid, "paid": True, "note": "paid"})
            db.x("UPDATE dip_payouts SET reported=1 WHERE claim_id=?", (cid,))
            print("  paid")
        except Exception as e:  # noqa: BLE001
            print(f"  paid; report to the keeper failed, retried next run ({e})")


def cmd_dip_claims(cfg, db, args):
    """Pay pending dip-buy claims now (settle-auto also does this every run). Dry run unless --execute."""
    if args.execute and os.environ.get("SEAL_PRIVATE_KEY_FILE"):
        cmd_sync_keys(cfg, db, args)
    _pay_dip_claims(cfg, db, args.execute)
    if not args.execute:
        print("dry run: add --execute to pay")


def cmd_settle_auto(cfg, db, args):
    """Run the whole settlement pipeline once (hourly from launchd). Dry run unless --execute."""
    from .settle_pipeline import MIN_BUYBACK_USD, Pipeline, RealOps, split_arrived
    hl = HL(cfg.hl_testnet, with_ws=False)
    op_key = os.environ.get("OPERATOR_KEY", "").strip()
    bb_key = os.environ.get("BUYBACK_KEY", "").strip()
    enso = os.environ.get("ENSO_API_KEY", "").strip()
    if not (op_key and enso):
        sys.exit("OPERATOR_KEY and ENSO_API_KEY must be set")
    mk = lambda key: RealOps(key, hl, cfg.hyperevm_rpc, cfg.elysium_rpc, cfg.chain_id, enso, cfg.bridge_max_fee_bps)
    ops = {"settle": mk(op_key)}
    if bb_key:
        ops["buyback"] = mk(bb_key)
    chain = _chain(cfg, not args.execute)

    def finalize(b):
        rows = [dict(r) for r in db.q("SELECT * FROM settlements WHERE batch_id=? AND status='withdrawn'", (b["id"],))]
        for sid, aid, share in split_arrived(rows, int(b["arrived"])):
            profit_wei, value_wei = settle_args_from_hype(share)
            tx = chain.settle(aid, profit_wei, value_wei)
            db.x("UPDATE settlements SET status='settled', tx=? WHERE id=?", (tx, sid))
            print(f"agent {aid}: settled {value_wei / 1e18:.4f} HYPE on the ProfitSplitter ({tx})")

    p = Pipeline(db, ops, finalize, args.execute)
    if not args.execute:
        for lane in ops:
            b = p.active(lane)
            print(f"{lane}: " + (f"batch {b['id']} at '{b['status']}' (${b['usdc']:.2f})" if b else "no batch in progress"))
        print(f"operator wallet {ops['settle'].address} (settlements)")
        _withdraw_profits(cfg, db, ops["settle"].address, False)
        _pay_dip_claims(cfg, db, False)
        if "buyback" in ops:
            print(f"buyback wallet {ops['buyback'].address}: ${ops['buyback'].perp_usdc():.2f} USDC on Hyperliquid"
                  f" (moved to Elysium when it's at least ${MIN_BUYBACK_USD:.0f})")
        print("dry run: add --execute to run it")
        return

    if os.environ.get("SEAL_PRIVATE_KEY_FILE"):
        cmd_sync_keys(cfg, db, args)
    try:
        _pay_dip_claims(cfg, db, True)     # holders' dip-buy claims: small, independent of the settlement lanes
    except Exception as e:  # noqa: BLE001 - never let this block settlements
        print(f"dip claims: {e}")
    for lane in ops:                       # finish what's in flight first
        b = p.active(lane)
        if b:
            p.advance(b, wait_s=1200)
    if not p.active("settle") and not p.started_today("settle"):
        ids, total = _withdraw_profits(cfg, db, ops["settle"].address, True)  # raises only before moving anything
        p.mark_started("settle")
        if total > 0:
            b = p.start("settle", total)
            for i in ids:
                db.x("UPDATE settlements SET batch_id=? WHERE id=?", (b["id"], i))
            p.advance(b, wait_s=1200)
        else:
            print("no pool agent has enough new profit to settle today")
    if "buyback" in ops and not p.active("buyback") and not p.started_today("buyback"):
        p.mark_started("buyback")
        usdc = int((ops["buyback"].perp_usdc() - 0.5) * 100) / 100   # leave a little behind
        if usdc >= MIN_BUYBACK_USD:
            p.advance(p.start("buyback", usdc), wait_s=1200)
    for lane in ops:
        b = p.active(lane)
        print(f"{lane}: " + (f"batch {b['id']} waiting at '{b['status']}', next run continues it" if b else "nothing in flight"))


def cmd_sync_keys(cfg, db, args):
    """Pull the account keys the keeper created (sealed to your seal.pem) into the local keystore,
    so settlement can use them. Only this Mac's seal.pem can open them."""
    from .keystore import unseal
    path = os.environ.get("SEAL_PRIVATE_KEY_FILE", "")
    if not path or not os.path.exists(path):
        sys.exit("SEAL_PRIVATE_KEY_FILE not found: run ./echo.sh seal-setup first")
    private_pem = open(path).read()
    rows = _service("/admin/sealed-keys", {}) or []
    ks = load_keystore()
    added = 0
    for r in rows:
        k = str(r["agentId"])
        if k in ks and ks[k].get("account_key"):
            continue
        key = unseal(private_pem, r["sealed"])
        if Account.from_key(key).address.lower() != r["account"].lower():
            print(f"agent {k}: sealed key doesn't match its account, skipped")
            continue
        ks[k] = {"account": r["account"], "account_key": key, "activated": True, "manual_mode": True, "auto": True}
        added += 1
    save_keystore(ks)
    print(f"{added} new agent key(s) synced ({len(rows)} on the keeper)")


def cmd_account_keys_json(cfg, db, args):
    """Account keys (can move funds) for OWN-FUNDS agents only, for automatic withdrawals."""
    svc = _service("/agents") or []
    own = {a["account"].lower() for a in svc if a.get("mode") == "own"}
    ks = load_keystore()
    print(json.dumps({e["account"].lower(): e["account_key"] for e in ks.values()
                      if e.get("account_key") and e["account"].lower() in own}))


def cmd_pool_keys_json(cfg, db, args):
    """Account keys for POOL agents, only for POOL_PAYMENTS (Echo-approved services, platform caps).
    Kept out of HL_ACCOUNT_KEYS on purpose: those enable withdrawals, these must not."""
    svc = _service("/agents") or []
    pool = {a["account"].lower() for a in svc if a.get("mode") != "own" and a.get("account")}
    ks = load_keystore()
    print(json.dumps({e["account"].lower(): e["account_key"] for e in ks.values()
                      if e.get("account_key") and e["account"].lower() in pool}))


def cmd_settle_finalize(cfg, db, args):
    rows = db.q("SELECT * FROM settlements WHERE status='withdrawn' ORDER BY id")
    if not rows:
        print("nothing to finalize")
        return
    total_usd = sum(r["withdrawn_usd"] for r in rows)
    chain = _chain(cfg, not args.execute)
    for r in rows:
        share = int(args.hype_wei * (r["withdrawn_usd"] / total_usd))
        profit_wei, value_wei = settle_args_from_hype(share)
        print(f"settlement {r['id']} agent {r['agent_id']}: settle(profit={profit_wei}, value={value_wei})")
        tx = chain.settle(r["agent_id"], profit_wei, value_wei)
        if args.execute and tx:
            db.x("UPDATE settlements SET status='settled', tx=? WHERE id=?", (tx, r["id"]))
    if not args.execute:
        print("dry run: add --execute to send")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    p = argparse.ArgumentParser(prog="keeper.cli")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("status")
    s = sub.add_parser("new-agent")
    s.add_argument("agent_id", type=int)
    s.add_argument("--execute", action="store_true")
    sub.add_parser("keys-json")
    sub.add_parser("account-keys-json")
    sub.add_parser("pool-keys-json")
    sub.add_parser("sync-keys")
    sub.add_parser("scout")
    s = sub.add_parser("distribute-now")
    s.add_argument("--force", action="store_true")
    s = sub.add_parser("settle-withdraw")
    s.add_argument("--execute", action="store_true")
    s = sub.add_parser("settle-finalize")
    s.add_argument("hype_wei", type=int)
    s.add_argument("--execute", action="store_true")
    s = sub.add_parser("settle-auto")
    s.add_argument("--execute", action="store_true")
    s = sub.add_parser("dip-claims")
    s.add_argument("--execute", action="store_true")
    args = p.parse_args()

    cfg = config.load(require_chain=args.cmd not in ("keys-json", "account-keys-json", "pool-keys-json", "sync-keys"))
    db = DB(os.environ.get("CLI_DB_PATH", "./echo-cli.db"))
    {
        "status": cmd_status,
        "new-agent": cmd_new_agent,
        "keys-json": cmd_keys_json,
        "scout": cmd_scout,
        "distribute-now": cmd_distribute,
        "account-keys-json": cmd_account_keys_json,
        "pool-keys-json": cmd_pool_keys_json,
        "sync-keys": cmd_sync_keys,
        "settle-withdraw": cmd_settle_withdraw,
        "settle-finalize": cmd_settle_finalize,
        "settle-auto": cmd_settle_auto,
        "dip-claims": cmd_dip_claims,
    }[args.cmd](cfg, db, args)


if __name__ == "__main__":
    main()
