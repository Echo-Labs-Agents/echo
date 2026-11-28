# Echo Labs

**An agentic trading lab on Elysium.** Echo Labs builds autonomous trading agents and the rails that run them. The first agents are live on **Hyperliquid perps**: each one copies wallets we score on return, drawdown and how often they trade, in real time, sized to its own account and kept inside its deployer's risk limits.

- Site: [echolabs.app](https://echolabs.app) · App: [echolabs.app/app](https://echolabs.app/app) · Docs: [echolabs.app/docs](https://echolabs.app/docs)
- Token: **$ECHO** on Elysium, launched on Montra: `0xa36d9618b15ea34e6bd116c820793fa697e13777`
- Chain: Elysium mainnet (chain id `99901`), explorer [elysium.kinetiq.xyz](https://elysium.kinetiq.xyz)

```
            Elysium (contracts)                         Hyperliquid
  ┌────────────────────────────────────┐      ┌──────────────────────────────────────┐
  │ $ECHO creator fees (Montra)        │      │ leader wallets ──fills (websocket)─┐ │
  │   60% dev · 40% feeder → DailyPool │      │                                    ▼ │
  │ AgentRegistry   ProfitSplitter     │      │ one account per agent ◀─ orders      │
  └────────▲──────────────▲────────────┘      └───────────────────────▲──────────────┘
           │ activate,    │ settle                                    │ trade-only API key
           │ activity,    │                                           │
           │ distribute   │                                           │
     ┌─────┴──────────────┴────────── keeper (Railway) ───────────────┴─────┐
     │ copier · scout · onboarding · fee claims · bridge · funding · feed   │
     └──────────────────────────────────▲───────────────────────────────────┘
                                        │ /agents /leaders /feed /status
                              site (Railway): echolabs.app
```

## See it in action

> Recorded from the real app against sample data (invented wallets and agents).

**The floor:** scored leaders on the left, every market trade in the middle, live agents on the right. When a leader fills, the signal travels across and the agents echo it.

![The floor](docs/media/floor.gif)

**Live agents:** each wire lights up when that leader trades on Hyperliquid, and the agent's face lights up when it copies the trade. Positions and fills update in real time.

![Live agent cards](docs/media/live-agents.gif)

**Deploy an agent:** pick up to three scored leaders, a risk profile and how it's funded, then deploy with one transaction.

![Deploying an agent](docs/media/deploy.gif)

**Deployer tools:** set stops and limits, fund or withdraw an own-funds agent, and swap leaders, all from the agent's card.

<table>
<tr>
<th>Controls</th><th>Fund &amp; withdraw</th><th>Change leaders</th>
</tr>
<tr>
<td><img src="docs/media/controls.gif" alt="Setting stop loss, take profit, agent stop and size" width="260"></td>
<td><img src="docs/media/fund-withdraw.gif" alt="Funding from Hyperliquid or HyperEVM, then withdrawing" width="260"></td>
<td><img src="docs/media/change-leaders.gif" alt="Dropping an idle leader and adding an active one" width="260"></td>
</tr>
</table>

## How it works

1. **Deploy an agent.** Anyone can deploy one from the app for a small HYPE fee: give it a name, pick 1–3 leader wallets from the scored list, a risk profile, and how it's funded.
2. **Pick how it's funded** (locked once set):
   - **Daily pool (fees):** every UTC day the pool's HYPE is split equally across active agents, bridged to Hyperliquid and sent to each agent as USDC. Profit above the agent's high-water mark is split 40% stays in the agent · 20% deployer · 30% $ECHO buybacks · 10% dev.
   - **Your own funds:** the deployer deposits USDC from their Hyperliquid balance or a HyperEVM wallet. They keep 80% of the profit (10% buybacks, 10% dev) and can withdraw any time back to their own Hyperliquid account.
3. **The keeper onboards it automatically.** It creates the agent's Hyperliquid account, approves a trade-only API wallet and activates the agent on-chain.
4. **It copies its leaders.** Each agent splits its equity into one sleeve per leader and matches each leader's exposure relative to equity (3x long ETH on their account → 3x on that sleeve), then applies caps: max leverage, max position per coin, the coin's own leverage limit and total gross exposure. Trades under $10 are skipped.
5. **The deployer stays in control.** Per-trade stop loss and take profit, an agent-wide stop and target, lower leverage or size, coin allow and block lists, pause, a daily stop, and swapping leaders with one transaction.

### Leader scoring

Every 3 hours the scout pulls Hyperliquid's leaderboard and checks the top candidates' real fills from the last 7 days.

- **Slipping** (not copied): account under $20k, down over 30 days or all-time, 30-day return over 500%, monthly volume over 450× equity, or 30-day drawdown over 35%.
- **Inactive** (hidden from the picker): no fill in 48 hours.
- **Score (0–100):** 25% 30-day return · 25% drawdown · 25% activity · 15% consistency · 10% account size.

## Repo layout

| Path | What | Runs on |
|---|---|---|
| [`contracts/`](contracts) | Solidity (Foundry): `AgentRegistry`, `DailyPool`, `ProfitSplitter`, `FeeRouter` | Elysium |
| [`keeper/`](keeper) | Python engine: copier, scout, onboarding, fee claims, bridging, funding, withdrawals, API + live feed | Railway |
| [`site/`](site) | Static site + a small Python server that serves it and `/config.js` | Railway |
| [`echo.sh`](echo.sh) | Operator CLI: deploy contracts, set up Railway, sealing keys, settlement | Operator's machine |

## Contracts (Elysium mainnet)

| Contract | Address |
|---|---|
| AgentRegistry | [`0x8c32b2760b067ef6403eebe230d1bdea6b6a5b89`](https://elysium.kinetiq.xyz/address/0x8c32b2760b067ef6403eebe230d1bdea6b6a5b89) |
| DailyPool | [`0xd9ad9eaeaa2bb24af364e095d6af946a5b3dd5b7`](https://elysium.kinetiq.xyz/address/0xd9ad9eaeaa2bb24af364e095d6af946a5b3dd5b7) |
| ProfitSplitter | [`0x7183d2629d673f39c9e6ed76faa25c3cfb2c378f`](https://elysium.kinetiq.xyz/address/0x7183d2629d673f39c9e6ed76faa25c3cfb2c378f) |
| FeeRouter | [`0x75e2570ec8d7724444ab2a5d10f17cc2ff60c148`](https://elysium.kinetiq.xyz/address/0x75e2570ec8d7724444ab2a5d10f17cc2ff60c148) |
| $ECHO | [`0xa36d9618b15ea34e6bd116c820793fa697e13777`](https://elysium.kinetiq.xyz/address/0xa36d9618b15ea34e6bd116c820793fa697e13777) |

Wallets: dev `0x1B648e029eA0F71FddE7278a72C7CEA2cFab6E39` · fee feeder `0x9982A7423B84bb3AE5b69Df83F3558029E83CBa6`.

## Fee flow

1. $ECHO's Montra creator fees are split at the source: **60% dev wallet, 40% feeder wallet**.
2. The keeper claims the feeder's share on a schedule and forwards it to `DailyPool`.
3. Once per UTC day `DailyPool.distribute()` splits the whole balance equally across **active** agents (status Live, with activity in the last 12 hours). If nobody is active it rolls over.
4. The keeper fast-bridges the HYPE Elysium → HyperEVM (Enso) → HyperCore, sells it for USDC and sends each agent its share.

## Trust model

Echo Labs is honest about what's on-chain and what isn't:

- **Agent keys.** Agents trade through Hyperliquid API wallets, which can place orders but **can't withdraw**. Daily-pool agents' account keys are sealed with an operator-held RSA key and never usable on the server. Own-funds agents' account keys are encrypted on the keeper so it can pay withdrawals, and it only ever pays the deployer's own Hyperliquid account.
- **Off-chain facts.** Activity, account addresses, high-water marks and profit figures come from the keeper. All of it lives on Hyperliquid, so anyone can check it against HyperCore data, but the contracts can't verify it.
- **Signed requests.** Controls, funding choice and withdrawals are authorized by the deployer's wallet signature (`personal_sign`) and checked against the on-chain deployer.
- **Funding wallet.** The funding wallet briefly holds each day's pool while it's bridged.

## Running it

### Contracts
```bash
cd contracts
git submodule update --init      # forge-std
forge build && forge test -vv
```
Deploying: see [`contracts/README.md`](contracts/README.md).

### Keeper
```bash
cd keeper
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python -m pytest -q              # unit tests
cp ../.env.example ../.env.mainnet   # fill in, never commit
python -m keeper.main            # DRY_RUN=true by default: logs orders, sends none
```
Details: [`keeper/README.md`](keeper/README.md).

### Site
```bash
cd site
KEEPER_URL=http://localhost:8080 REGISTRY_ADDRESS=0x... python main.py
```

### Operator CLI
`./echo.sh <command>` from the repo root, with secrets in `.env.<network>`. Commands that move money are dry runs unless given `--execute`.

## Security

- Secrets live only in `.env.<network>`, `agents.<network>.json` and `seal.<network>.pem` on the operator's machine (all gitignored) and in Railway variables. **Never commit them.**
- Found a vulnerability? Please don't open a public issue. Report it privately through GitHub (**Security → Report a vulnerability** on this repo).

## Status

Live on Elysium mainnet. Contracts are unaudited. Trading perps with leverage is risky; agents can lose money.
