# Echo contracts (Elysium)

Copytrade agents on Hyperliquid perps, funded by $ECHO creator fees from Montra.

## Money flows

| Flow | Split | Contract |
|---|---|---|
| $ECHO creator fees (HYPE) | 60% dev wallet · 40% feeder wallet, split by Montra; the keeper forwards the feeder's share | Montra → `DailyPool` |
| Daily pool | Equal share to every **active** agent, once per UTC day | `DailyPool` |
| Profit on treasury money (above high-water mark) | 40% stays in agent · 20% deployer · 30% buybacks · 10% dev | `ProfitSplitter` |
| Profit on own-funds agents | 80% deployer · 10% buybacks · 10% dev, taken by the keeper when profit is withdrawn | off-chain (keeper `withdraw.py`) |

**Active** = status `Live` and an echoed fill (≥ $10) or activation within `activeWindow` (12h, owner can set 1–48h).

## Contracts

- `AgentRegistry`: deploy an agent (pay `deployFee` in HYPE → dev wallet, covers Hyperliquid vault creation), pick up to 3 leader wallets and a risk profile (Conservative 2x/5%/3%, Balanced 5x/10%/6%, Degen 10x/20%/12%: max leverage / max position / daily stop). The keeper activates it with its vault address and reports activity.
- `DailyPool`: holds the 40%. `distribute()` splits the whole balance equally across active agents and sends it to the funding wallet with an `AgentFunded` event per agent. Nobody active means the balance rolls over.
- `FeeRouter`: receives fees, `route()` pushes 40/60. Anyone can call `route()`. Not in the live path: Montra now splits the fees at the source.
- `ProfitSplitter`: keeper sends the 60% that leaves the vault and calls `settle(agentId, profit)`. Deployer credits unlock after `claimDelay` (7 days; can only be shortened).

## Roles

- **owner**: the dev wallet. Config, pause.
- **operator**: the Echo keeper (off-chain engine on Railway). Activates agents, records activity, runs `distribute()`, settles profit.

## Trust assumptions (be upfront about these)

- Activity, vault addresses and profit figures come from the keeper. They're all on Hyperliquid, so anyone can check them against HyperCore data, but the contracts can't verify them.
- High-water marks and HYPE/USDC conversion are tracked by the keeper, off-chain.
- The funding wallet briefly holds each day's pool while it bridges Elysium → HyperEVM → HyperCore.
- Agents trade through Hyperliquid API wallets, which can place orders but can't withdraw.

## Montra

$ECHO launched on Montra with its creator fees split 60% to the dev wallet and 40% to a feeder wallet. The keeper claims the feeder's share (`MONTRA_FEE_CONTRACT`) and forwards it to `DailyPool`, so every hop is visible on-chain.

## Setup

```bash
cd contracts
git submodule update --init   # forge-std
forge build
forge test -vv
```

## Deploy

```bash
export ELYSIUM_RPC_URL=...        # e.g. Alchemy Elysium endpoint
export DEV_WALLET=0x...           # owner + receives 60% of fees, deploy fees, 10% of profit
export OPERATOR=0x...             # keeper hot wallet
export FUNDING_WALLET=0x...       # keeper wallet that bridges the daily pool to HyperCore
export BUYBACK_WALLET=0x...       # wallet that market-buys $ECHO on Montra
export DEPLOY_FEE_WEI=...         # HYPE per agent deploy, enough to cover vault creation

forge script script/Deploy.s.sol --rpc-url elysium --broadcast --private-key $DEPLOYER_KEY
```

Test on Elysium testnet first.
