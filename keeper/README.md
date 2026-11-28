# Echo keeper

The off-chain engine behind Echo. It copies Hyperliquid perps leaders into agent accounts,
enforces each agent's caps, reports activity to the `AgentRegistry`, runs the `DailyPool`
once a day, and serves the live trade feed to the site.

```
            Elysium (contracts)                      Hyperliquid (HyperCore)
  ┌──────────────────────────────────┐      ┌─────────────────────────────────────┐
  │ feeder ──40% of fees──→ DailyPool │      │ leader wallets ──fills (ws)──┐      │
  │ AgentRegistry  ProfitSplitter    │      │                              ▼      │
  └───────▲──────────────▲───────────┘      │ agent accounts ◀─ orders (API key)   │
          │ activity,    │ settle           └──────────────────────▲──────────────┘
          │ distribute   │                                         │
     ┌────┴──────────────┴─────────── keeper (Railway) ────────────┴───┐
     │ copier · scout · jobs · /feed /feed/stream /leaders /agents      │
     └──────────────────────────────────────────────────────────────────┘
     echo.sh on your Mac (agent account keys): new agents · withdraw + settle profit
```

## What runs where

| Where | Keys | Does |
|---|---|---|
| Railway service (`python -m keeper.main`) | `OPERATOR_KEY` (Elysium gas), `FUNDING_KEY` (holds ~one day's pool), `HL_AGENT_KEYS` (trade-only API wallets) | Copies trades, daily stop, records activity, runs the daily pool, swaps the pool's HYPE to USDC and sends each agent its share, scouts leaders, serves the feed |
| Your Mac (`./echo.sh …`) | agent account keys (`agents.<network>.json`), deployer, buyback | Creates each agent's Hyperliquid account, withdraws profit for settlement |

**One plain Hyperliquid account per agent.** Native Hyperliquid vaults now cost 10k USDC to
create and sub-accounts need $100k of volume, so each agent gets its own ordinary account.
The account approves one API wallet; Railway only ever has that API key, which can trade but
can't withdraw. Each agent is either **daily-pool** or **own-funds**, chosen once by its deployer:
- Daily-pool agents: the account key is sealed with `SEAL_PUBLIC_KEY` right after onboarding, so only
  the operator's `seal.<network>.pem` can open it (for profit settlement).
- Own-funds agents: the account key is kept encrypted with `KEYSTORE_SECRET` so the keeper can pay
  withdrawals, only ever to the deployer's own Hyperliquid account.

## How copying works

- Each agent splits its equity into one sleeve per leader and targets the same exposure
  relative to equity as each leader (3x long ETH on their account → 3x on that sleeve).
- Then the caps: per-coin size (`maxPositionBps × maxLeverage` of equity), the coin's own
  leverage limit, and total gross exposure ≤ `maxLeverage × equity`.
- A leader fill triggers a rebalance of that coin; every `RECONCILE_SECS` everything is
  rebalanced, so missed websocket messages fix themselves.
- Trades under $10 and adjustments under 5% are skipped to save fees.
- **Daily stop:** if an agent's 24h trading PnL (deposits and withdrawals excluded) falls past
  its stop, the keeper closes everything and sets it `Stopped`. It resumes the next UTC day.
- **Deployer controls:** per-trade stop loss / take profit, agent-wide stop and target, lower leverage
  or size, coin allow/block lists and pause, all signed by the deployer's wallet (`controls.py`).
- **Leader scoring:** the scout re-scores leaders every 3h: 25% 30d return, 25% drawdown, 25% activity
  (real fills over the last 7 days), 15% consistency, 10% size. It filters out small accounts, HFT-like
  turnover and wallets in drawdown (`slipping`), and hides wallets with no fill in 48h (`inactive`).
  Agents stop echoing a slipping leader; that sleeve goes flat until it recovers or the deployer swaps
  leaders with `AgentRegistry.setLeaders` (the keeper re-aims within a minute).

All of the sizing math is in `keeper/sizing.py` with unit tests: `python -m unittest discover tests`.

## Setup

Everything runs through `../echo.sh` from `~/dev/echo`:

1. `keeper-setup`: venv, deps, unit tests.
2. `railway`: creates the Railway service with a `/data` volume, pushes the variables, deploys in `DRY_RUN`.
3. Put a little USDC on Hyperliquid in the **funding wallet** (used to activate new agent accounts, ~$2 each).
4. New agents onboard themselves (`AUTO_ONBOARD=true`): the keeper creates the account, activates it with
   ~$2 from the funding wallet, approves the API wallet and activates the agent on-chain. Run
   `seal-setup` once beforehand so pool agents' keys are sealed.
5. Watch `KEEPER_URL/agents`, `/feed`, `/funding-plan` and `railway logs` for a few days.
6. Go live: set `DRY_RUN=false` on Railway, and unpause the contracts from the dev wallet.

## Moving money

**Funding agents (fully automatic with `AUTO_BRIDGE` + `AUTO_CORE_DEPOSIT`):**
1. The keeper runs `DailyPool.distribute()` at `DISTRIBUTE_HOUR_UTC`; HYPE lands in the funding wallet on Elysium.
2. With `AUTO_BRIDGE=true` + `ENSO_API_KEY`, the keeper fast-bridges it Elysium → HyperEVM through Enso
   (minutes, small fee). It refuses the slow canonical bridge (~5.5 days), routes over
   `BRIDGE_MAX_FEE_BPS`, and anything that doesn't match what it asked for; if the fee is too high it
   waits for a bigger balance. With `AUTO_BRIDGE=false` you bridge by hand instead.
3. With `AUTO_CORE_DEPOSIT=true` the keeper moves it HyperEVM → HyperCore (HYPE system address).
   Leave it `false` until you've done one small send by hand and seen it arrive.
4. Every `FUND_CHECK_SECS` the keeper checks for the HYPE, sells it for USDC, moves it to perps and
   `usdSend`s each agent its share. Each agent's high-water mark rises by what it received.

**Settling profit (your Mac):**
1. `settle-withdraw` (dry run) then `settle-withdraw --execute`: for each agent above its high-water
   mark by `MIN_PROFIT_USD`, sends 60% of the new profit to the funding wallet; 40% stays.
2. Sell that USDC for HYPE and bridge it to the operator wallet on Elysium.
3. `settle-finalize <hype_wei>` then `--execute`: `ProfitSplitter.settle` per agent (20% deployer
   after 7 days, 30% buybacks, 10% dev).

## Rate limits

Hyperliquid limits REST weight per IP. Each rebalance reads the agent account and its leaders
(leader reads are cached for 3s and shared across agents). With many agents, raise
`RECONCILE_SECS` or run more than one IP.
