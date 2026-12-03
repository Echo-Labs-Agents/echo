#!/usr/bin/env bash
# Echo setup runner. Run from ~/dev/echo on your Mac.
#
#   ./echo.sh keys              fresh wallets + .env.<network> (asks for your RPC URL)
#   ./echo.sh balances          HYPE balances on Elysium for every wallet
#   ./echo.sh deploy            forge test, deploy the 4 contracts (paused), save their addresses
#   ./echo.sh verify            verify the contracts on the Elysium explorer
#   ./echo.sh keeper-setup      python venv + keeper deps + keeper unit tests
#   ./echo.sh keeper-local      run the keeper on this Mac in DRY_RUN
#   ./echo.sh railway           push the keeper to Railway (DRY_RUN) with its variables
#   ./echo.sh keeper-deploy     redeploy the keeper code to Railway
#   ./echo.sh site              create/deploy the echo-site service (the public website)
#   ./echo.sh feeder            create the pool-feeder wallet (40% Montra fee slot) and push it to the keeper
#   ./echo.sh bridge            turn on the automatic Elysium -> HyperEVM fast bridge (asks for your Enso API key)
#   ./echo.sh seal-setup        one-time: turn on automatic agent setup (keys sealed to this Mac)
#   ./echo.sh sync-keys         pull the account keys the keeper created (sealed) for settlement
#   ./echo.sh new-agent <id>    give a deployed agent its own Hyperliquid account (+ trade-only API key)
#   ./echo.sh evm-usdc <id>     move USDC that was sent to an agent on HyperEVM into its Hyperliquid perps
#   ./echo.sh railway-keys      push agent API keys to Railway after new-agent
#   ./echo.sh pool-payments '<json>'   let pool agents pay x402 services from Echo's approved list
#   ./echo.sh pool-payments-off  turn pool agent payments off and remove their keys from Railway
#   ./echo.sh claim-delay 48 [--execute]  shorten how long deployer payouts wait before claiming (dry run without --execute)
#   ./echo.sh buyback-discover     find $ECHO's Uniswap v4 pool on Elysium and save its settings
#   ./echo.sh new-buyback-wallet   make a fresh buyback wallet (keeps the old one as OLD_BUYBACK_*)
#   ./echo.sh buyback-deploy       deploy EchoBuyback (buys $ECHO and burns it)
#   ./echo.sh buyback-test [hype] [--execute]  simulate (or do) a small buy-and-burn
#   ./echo.sh buyback-on           switch the keeper's daily buy-and-burn on
#   ./echo.sh settle-auto [--execute]  settle agents' profit + move buyback USDC to Elysium (dry run without --execute)
#   ./echo.sh settle-schedule      run settle-auto --execute every hour on this Mac (launchd)
#   ./echo.sh dip-claims [--execute]   pay holders' dip-buy claims now (settle-auto also does it every run)
#   ./echo.sh settle-unschedule    stop the hourly settlement
#   ./echo.sh v2-deploy [--execute]   agents as NFTs: pause v1, deploy v2 (paused) with every agent, fees to the new pool (dry run without --execute)
#   ./echo.sh v2-verify            verify the v2 contracts on the Elysium explorer
#   ./echo.sh v2-switch [--execute]   after the next daily payout: move keeper + site to v2, unpause it (dry run without --execute)
#   ./echo.sh export-training     save all trading data (lab journal, paper + AI trades, copy signals, live fills) to training/
#   ./echo.sh status            agents on-chain + what the keeper sees
#   ./echo.sh settle-withdraw   move 60% of each agent's new profit to the funding wallet
#   ./echo.sh settle-finalize <hype_wei>   split HYPE on Elysium across settlements (ProfitSplitter)
#
# Network: testnet by default. NETWORK=mainnet ./echo.sh <step> for mainnet.
# Secrets live in .env.<network> and agents.<network>.json (chmod 600, gitignored). Never paste them into chat.

set -euo pipefail
NETWORK="${NETWORK:-testnet}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
ENV="$ROOT/.env.$NETWORK"

# ------------------------------------------------------------------ agents as NFTs (v2)
# Cutover, in order:
#   1. ./echo.sh v2-deploy --execute   pauses v1 (no new v1 agents), deploys v2 PAUSED with every agent
#                                      imported and every token locked, points fees at the new pool
#   2. wait for the next daily payout (00:00 UTC): the old pool pays out what it already holds
#   3. ./echo.sh v2-switch --execute   syncs statuses, moves the keeper + site to v2, unpauses v2

lc() { printf %s "$1" | tr A-F a-f; }
ccall() { cast call "$@" --rpc-url "$ELYSIUM_RPC_URL" | cut -d' ' -f1; }

# owner_tx ADDR "sig(types)" args...: send as the contract owner if DEPLOYER_KEY owns it, else explain how
owner_tx() {
  local addr="$1" sig="$2"; shift 2
  local owner dep
  owner=$(cast call "$addr" "owner()(address)" --rpc-url "$ELYSIUM_RPC_URL")
  dep=$(cast wallet address --private-key "$DEPLOYER_KEY" 2>/dev/null || true)
  if [ "$(lc "$dep")" = "$(lc "$owner")" ]; then
    cast send "$addr" "$sig" "$@" --private-key "$DEPLOYER_KEY" --rpc-url "$ELYSIUM_RPC_URL" | grep -E "^(status|transactionHash)"
  else
    echo "  Send this from the owner wallet ($owner):"
    # the explorer only loads checksummed addresses
    echo "    $EXPLORER/address/$(cast to-check-sum-address "$addr") -> Contract -> Write contract -> ${sig%%(*}($*)"
    echo "    or raw calldata to $addr: $(cast calldata "$sig" "$@")"
    read -r -p "  Press Enter once it's confirmed... " _
  fi
}

cmd_v2_deploy() {
  need forge "install Foundry"; need cast "install Foundry"; load
  [ -n "${REGISTRY_ADDRESS:-}" ] || die "REGISTRY_ADDRESS (v1) isn't set in $ENV"
  if [ -n "${REGISTRY_V2_ADDRESS:-}" ]; then
    # a v2 that was deployed but never switched to, and has fallen behind v1 (v1 was unpaused and got new
    # agents), can't take them: imports are sealed. It stays paused forever; deploy a fresh one.
    local v1n v2n
    v1n=$(ccall "$REGISTRY_ADDRESS" "agentCount()(uint256)"); v2n=$(ccall "$REGISTRY_V2_ADDRESS" "agentCount()(uint256)")
    [ "$v1n" != "$v2n" ] || die "v2 is already deployed ($REGISTRY_V2_ADDRESS) with all $v1n agents. Next: ./echo.sh v2-switch after the daily payout"
    say "The v2 deployed earlier ($REGISTRY_V2_ADDRESS) has $v2n agents; v1 now has $v1n"
    echo "  It was never switched to and can't take the new agents, so it gets replaced. It stays paused and unused."
    if [ "${1:-}" != "--execute" ]; then
      echo "  With --execute its addresses are kept as *_V2_STALE_ADDRESS in $ENV and a fresh v2 is deployed."
    else
      setvar REGISTRY_V2_STALE_ADDRESS "$REGISTRY_V2_ADDRESS"; setvar POOL_V2_STALE_ADDRESS "${POOL_V2_ADDRESS:-}"; setvar SPLITTER_V2_STALE_ADDRESS "${SPLITTER_V2_ADDRESS:-}"
      setvar REGISTRY_V2_ADDRESS ""; setvar POOL_V2_ADDRESS ""; setvar SPLITTER_V2_ADDRESS ""; setvar ART_V2_ADDRESS ""
    fi
    if [ -n "${POOL_V2_ADDRESS:-}" ]; then
      local stale_bal; stale_bal=$(cast balance "$POOL_V2_ADDRESS" --rpc-url "$ELYSIUM_RPC_URL" 2>/dev/null || echo 0)
      [ "$stale_bal" = "0" ] || echo "  ! the old v2 pool ($POOL_V2_ADDRESS) holds $(cast from-wei "$stale_bal") HYPE: the operator can call distribute() on it, which sends it to the funding wallet"
    fi
    unset REGISTRY_V2_ADDRESS POOL_V2_ADDRESS SPLITTER_V2_ADDRESS
  fi
  cd "$ROOT/contracts"
  say "Contract tests first"
  if ! forge test >/dev/null 2>&1; then forge test -vv | tail -60; die "tests fail: not deploying"; fi
  echo "  all passing"
  export V2_DEPLOYER_KEY="$DEPLOYER_KEY" OLD_REGISTRY="$REGISTRY_ADDRESS" DEV_WALLET="$DEV_WALLET" OPERATOR="$OPERATOR" \
         FUNDING_WALLET="$FUNDING_WALLET" BUYBACK_WALLET="$BUYBACK_WALLET"
  if [ "${1:-}" != "--execute" ]; then
    say "Dry run: simulating against mainnet (nothing is sent)"
    DRY_RUN=true forge script script/DeployV2.s.sol --rpc-url "$ELYSIUM_RPC_URL"
    echo
    echo "With --execute this will:"
    echo "  1. pause the v1 registry: no new agents or leader changes until v2-switch (copying, payouts, funding carry on)"
    echo "  2. deploy v2 paused, import all $(ccall "$REGISTRY_ADDRESS" "agentCount()(uint256)") agents, every token locked"
    echo "  3. point the FeeRouter at the new pool (the old pool still pays what it holds at 00:00 UTC)"
    echo
    echo "v1 stays paused (no new agents or leader changes) until ./echo.sh v2-switch --execute, which needs"
    echo "today's payout to be done. Run this shortly before 00:00 UTC and the switch right after it, so the pause"
    echo "is short. Don't unpause v1 in between: new v1 agents can't be added to v2 afterwards."
    return
  fi

  say "1/3 Pausing the v1 registry"
  [ "$(cast call "$REGISTRY_ADDRESS" "paused()(bool)" --rpc-url "$ELYSIUM_RPC_URL")" = "true" ] \
    || owner_tx "$REGISTRY_ADDRESS" "setPaused(bool)" true
  [ "$(cast call "$REGISTRY_ADDRESS" "paused()(bool)" --rpc-url "$ELYSIUM_RPC_URL")" = "true" ] || die "v1 isn't paused yet"

  say "2/3 Deploying v2 and importing every agent"
  forge script script/DeployV2.s.sol --rpc-url "$ELYSIUM_RPC_URL" --broadcast || die "deploy failed (v1 stays paused: re-run, or unpause it with setPaused(false))"
  local run="broadcast/DeployV2.s.sol/$CHAIN_ID/run-latest.json"
  [ -f "$run" ] || die "no $run: nothing was broadcast"
  eval "$(python3 - "$run" <<'PY'
import json, sys
names = {"AgentRegistryV2": "REGISTRY_V2_ADDRESS", "DailyPool": "POOL_V2_ADDRESS", "ProfitSplitter": "SPLITTER_V2_ADDRESS", "AgentArt": "ART_V2_ADDRESS"}
for tx in json.load(open(sys.argv[1]))["transactions"]:
    if tx.get("transactionType") == "CREATE" and tx.get("contractName") in names:
        print(f'{names[tx["contractName"]]}={tx["contractAddress"]}')
PY
)"
  for k in REGISTRY_V2_ADDRESS POOL_V2_ADDRESS SPLITTER_V2_ADDRESS; do
    [ -n "${!k:-}" ] || die "couldn't read $k from $run"
    setvar "$k" "${!k}"
    echo "$k=${!k}   $EXPLORER/address/$(cast to-check-sum-address "${!k}")"
  done
  # check what actually landed on-chain (the script's own checks ran against its simulation)
  local n1 n2
  n1=$(ccall "$REGISTRY_ADDRESS" "agentCount()(uint256)"); n2=$(ccall "$REGISTRY_V2_ADDRESS" "agentCount()(uint256)")
  [ "$n1" = "$n2" ] || die "v1 has $n1 agents, v2 has $n2"
  [ "$(cast call "$REGISTRY_V2_ADDRESS" "importsSealed()(bool)" --rpc-url "$ELYSIUM_RPC_URL")" = "true" ] || die "v2 imports aren't sealed"
  [ "$(cast call "$REGISTRY_V2_ADDRESS" "paused()(bool)" --rpc-url "$ELYSIUM_RPC_URL")" = "true" ] || die "v2 isn't paused"
  [ "$(lc "$(cast call "$POOL_V2_ADDRESS" "registry()(address)" --rpc-url "$ELYSIUM_RPC_URL")")" = "$(lc "$REGISTRY_V2_ADDRESS")" ] || die "new pool isn't wired to v2"
  [ "$(lc "$(cast call "$SPLITTER_V2_ADDRESS" "registry()(address)" --rpc-url "$ELYSIUM_RPC_URL")")" = "$(lc "$REGISTRY_V2_ADDRESS")" ] || die "new splitter isn't wired to v2"
  echo "  on-chain check: $n2 agents imported, sealed, paused, pool + splitter wired to v2"

  say "3/3 Fees to the new pool"
  local pool_bps router_dev
  pool_bps=$(ccall "$ROUTER_ADDRESS" "poolBps()(uint256)")
  router_dev=$(cast call "$ROUTER_ADDRESS" "devWallet()(address)" --rpc-url "$ELYSIUM_RPC_URL")
  owner_tx "$ROUTER_ADDRESS" "setConfig(address,address,uint256)" "$POOL_V2_ADDRESS" "$router_dev" "$pool_bps"
  say "Deployed. Live copying, funding and today's payout carry on as normal."
  echo "Next: after the next daily payout (00:00 UTC), run ./echo.sh v2-switch --execute"
  echo "Keep v1 paused until then: new v1 agents can't be added to v2 afterwards."
  echo "Optional now: ./echo.sh v2-verify"
}

cmd_v2_verify() {
  need forge "install Foundry"; load
  [ -n "${REGISTRY_V2_ADDRESS:-}" ] || die "run ./echo.sh v2-deploy --execute first"
  cd "$ROOT/contracts"
  local dep fee_to fee
  dep=$(cast wallet address --private-key "$DEPLOYER_KEY")
  fee_to=$(cast call "${REGISTRY_V1_ADDRESS:-$REGISTRY_ADDRESS}" "feeRecipient()(address)" --rpc-url "$ELYSIUM_RPC_URL")
  fee=$(ccall "${REGISTRY_V1_ADDRESS:-$REGISTRY_ADDRESS}" "deployFee()(uint256)")
  V=(--verifier blockscout --verifier-url "$EXPLORER/api/" --chain "$CHAIN_ID" --watch)
  forge verify-contract "$REGISTRY_V2_ADDRESS" src/AgentRegistryV2.sol:AgentRegistryV2 "${V[@]}" \
    --constructor-args "$(cast abi-encode 'c(address,address,address,uint256,address,uint96)' "$dep" "$OPERATOR" "$fee_to" "$fee" "$BUYBACK_WALLET" "${ROYALTY_BPS:-500}")"
  forge verify-contract "$POOL_V2_ADDRESS" src/DailyPool.sol:DailyPool "${V[@]}" \
    --constructor-args "$(cast abi-encode 'c(address,address,address,address)' "$DEV_WALLET" "$OPERATOR" "$REGISTRY_V2_ADDRESS" "$FUNDING_WALLET")"
  forge verify-contract "$SPLITTER_V2_ADDRESS" src/ProfitSplitter.sol:ProfitSplitter "${V[@]}" \
    --constructor-args "$(cast abi-encode 'c(address,address,address,address,address)' "$dep" "$OPERATOR" "$REGISTRY_V2_ADDRESS" "$BUYBACK_WALLET" "$DEV_WALLET")"
  local art_addr; art_addr=$(cast call "$REGISTRY_V2_ADDRESS" "art()(address)" --rpc-url "$ELYSIUM_RPC_URL")
  forge verify-contract "$art_addr" src/AgentArt.sol:AgentArt "${V[@]}"
}

cmd_v2_switch() {
  need cast "install Foundry"; need railway "brew install railway"; need curl "install curl"; load
  [ -n "${REGISTRY_V2_ADDRESS:-}" ] || die "run ./echo.sh v2-deploy --execute first"
  [ "$(lc "$REGISTRY_ADDRESS")" != "$(lc "$REGISTRY_V2_ADDRESS")" ] || die "already switched to v2"
  [ -n "${KEEPER_URL:-}" ] || die "KEEPER_URL is empty in $ENV"
  local epoch done_today n1 n2 router_pool i s1 s2 fixes=()
  epoch=$(ccall "$POOL_ADDRESS" "currentEpoch()(uint256)")
  done_today=$(cast call "$POOL_ADDRESS" "distributed(uint256)(bool)" "$epoch" --rpc-url "$ELYSIUM_RPC_URL")
  # an empty old pool has nothing left to pay out (and never will pay "today"): nothing to wait for
  [ "$done_today" = "true" ] || [ "$(cast balance "$POOL_ADDRESS" --rpc-url "$ELYSIUM_RPC_URL")" != "0" ] || done_today=true
  n1=$(ccall "$REGISTRY_ADDRESS" "agentCount()(uint256)")
  n2=$(ccall "$REGISTRY_V2_ADDRESS" "agentCount()(uint256)")
  router_pool=$(cast call "$ROUTER_ADDRESS" "pool()(address)" --rpc-url "$ELYSIUM_RPC_URL")
  say "Switching to agents as NFTs"
  echo "  today's payout from the old pool done: $done_today"
  echo "  agents: v1 $n1, v2 $n2"
  echo "  fees going to: $router_pool $( [ "$(lc "$router_pool")" = "$(lc "$POOL_V2_ADDRESS")" ] && echo "(new pool)" || echo "(NOT the new pool)")"
  [ "$n1" = "$n2" ] || die "agent counts differ: v1 wasn't paused before the import. Unpause v1, clear REGISTRY_V2_ADDRESS and redeploy"
  [ "$(lc "$router_pool")" = "$(lc "$POOL_V2_ADDRESS")" ] || die "point the FeeRouter at $POOL_V2_ADDRESS first (step 3 of v2-deploy)"
  # anything that changed on v1 since the import (a retire, a stop or resume) is copied to v2
  for ((i = 1; i <= n1; i++)); do
    s1=$(cast call "$REGISTRY_ADDRESS" "getAgent(uint256)((address,uint8,uint8,uint64,uint64,address,string,address[]))" "$i" --rpc-url "$ELYSIUM_RPC_URL" | python3 -c "import sys;print(sys.stdin.read().strip('()').split(',')[1].strip())")
    s2=$(cast call "$REGISTRY_V2_ADDRESS" "getAgent(uint256)((address,uint8,uint8,uint64,uint64,address,string,address[]))" "$i" --rpc-url "$ELYSIUM_RPC_URL" | python3 -c "import sys;print(sys.stdin.read().strip('()').split(',')[1].strip())")
    if [ "$s1" != "$s2" ]; then fixes+=("$i:$s1:$s2"); fi
  done
  echo "  statuses changed on v1 since the import: ${#fixes[@]} (0=pending 1=live 2=stopped 3=retired)"
  for f in ${fixes[@]+"${fixes[@]}"}; do echo "    agent ${f%%:*}: v2 ${f##*:} -> v1 $(echo "$f" | cut -d: -f2)"; done
  echo "  then: keeper + site move to v2, and v2 is unpaused"
  if [ "${1:-}" != "--execute" ]; then
    [ "$done_today" = "true" ] || echo "  ! wait for today's payout (00:00 UTC) before --execute"
    echo "Dry run: nothing changed. Re-run with --execute."; return
  fi
  [ "$done_today" = "true" ] || die "wait for today's payout from the old pool first"
  read -r -p "Type SWITCH to continue: " ok; [ "$ok" = SWITCH ] || die "cancelled"

  say "1/3 Copying status changes to v2"
  for f in ${fixes[@]+"${fixes[@]}"}; do
    i=${f%%:*}; s1=$(echo "$f" | cut -d: -f2); s2=${f##*:}
    if [ "$s2" = "0" ] || [ "$s2" = "3" ] || [ "$s1" = "0" ]; then
      echo "  agent $i: v2 is ${s2}, v1 is ${s1}: the keeper settles this one (activation) or it's already final"; continue
    fi
    owner_tx "$REGISTRY_V2_ADDRESS" "setStatus(uint256,uint8)" "$i" "$s1"
  done

  say "2/3 Keeper + site to v2"
  setvar REGISTRY_V1_ADDRESS "$REGISTRY_ADDRESS"; setvar POOL_V1_ADDRESS "$POOL_ADDRESS"; setvar SPLITTER_V1_ADDRESS "$SPLITTER_ADDRESS"
  SPLITTER_V1_ADDRESS="$SPLITTER_ADDRESS"
  setvar REGISTRY_ADDRESS "$REGISTRY_V2_ADDRESS"; setvar POOL_ADDRESS "$POOL_V2_ADDRESS"; setvar SPLITTER_ADDRESS "$SPLITTER_V2_ADDRESS"
  ( cd "$ROOT/keeper" && railway service echo-keeper >/dev/null 2>&1; railway variables --set "REGISTRY_ADDRESS=$REGISTRY_V2_ADDRESS" \
      --set "POOL_ADDRESS=$POOL_V2_ADDRESS" --set "SPLITTER_ADDRESS=$SPLITTER_V2_ADDRESS" >/dev/null ) || die "couldn't update the keeper's variables"
  ( cd "$ROOT/site" && railway service echo-site >/dev/null 2>&1; railway variables --set "REGISTRY_ADDRESS=$REGISTRY_V2_ADDRESS" >/dev/null ) \
    || echo "  ! set REGISTRY_ADDRESS=$REGISTRY_V2_ADDRESS on the echo-site service yourself"
  echo "  waiting for the keeper to restart on v2 (up to 10 min)..."
  local t=0 got=""
  while [ $t -lt 600 ]; do
    got=$(curl -fsS "$KEEPER_URL/status" 2>/dev/null | python3 -c "import sys,json;print(json.load(sys.stdin).get('registry',''))" 2>/dev/null || true)
    [ "$(lc "$got")" = "$(lc "$REGISTRY_V2_ADDRESS")" ] && break
    sleep 15; t=$((t + 15))
  done
  [ "$(lc "$got")" = "$(lc "$REGISTRY_V2_ADDRESS")" ] || die "the keeper isn't on v2 yet (check: railway logs). v2 stays paused; re-run when it is"
  echo "  keeper is on v2"

  say "3/3 Unpausing v2"
  owner_tx "$REGISTRY_V2_ADDRESS" "setPaused(bool)" false
  say "Done. Agents are NFTs: $EXPLORER/token/$REGISTRY_V2_ADDRESS"
  echo "Tokens unlock over the next minute or two as the keeper checks each agent (own-funds agents with money stay locked)."
  echo "Deployer payouts credited before today stay claimable on the old ProfitSplitter (${SPLITTER_V1_ADDRESS:-$SPLITTER_ADDRESS})."
}

case "$NETWORK" in
  testnet) CHAIN_ID=99801; HL_TESTNET=true;  EXPLORER=https://testnet.elysium.kinetiq.xyz; DEFAULT_FEE=100000000000000000 ;;
  mainnet) CHAIN_ID=99901; HL_TESTNET=false; EXPLORER=https://elysium.kinetiq.xyz;         DEFAULT_FEE=5000000000000000000 ;;
  *) echo "NETWORK must be testnet or mainnet"; exit 1 ;;
esac

say()  { printf "\n\033[1;36m== %s\033[0m\n" "$*"; }
die()  { printf "\033[1;31m%s\033[0m\n" "$*"; exit 1; }
need() { command -v "$1" >/dev/null || die "missing '$1' ($2)"; }
load() { [ -f "$ENV" ] || die "no $ENV yet: run ./echo.sh keys"; set -a; . "$ENV"; set +a; }

setvar() {  # setvar KEY VALUE  -> writes/replaces KEY=VALUE in $ENV
  python3 - "$ENV" "$1" "$2" <<'PY'
import sys, re
path, key, val = sys.argv[1:]
lines = open(path).read().splitlines()
out, done = [], False
for l in lines:
    if re.match(rf"^{re.escape(key)}=", l):
        out.append(f"{key}={val}"); done = True
    else:
        out.append(l)
if not done:
    out.append(f"{key}={val}")
open(path, "w").write("\n".join(out) + "\n")
PY
}

newwallet() {  # prints "address key" (cast prints to stderr on newer Foundry, so capture both)
  local out a k
  out=$(cast wallet new 2>&1)
  a=$(printf "%s\n" "$out" | awk '/Address:/{print $2}')
  k=$(printf "%s\n" "$out" | awk '/Private key:/{print $3}')
  [[ "$a" =~ ^0x[0-9a-fA-F]{40}$ && "$k" =~ ^0x[0-9a-fA-F]{64}$ ]] || die "could not read a new wallet from 'cast wallet new'"
  echo "$a $k"
}

cmd_keys() {
  need cast "install Foundry"
  if [ -f "$ENV" ]; then
    if grep -qE '^DEPLOYER_KEY=0x[0-9a-fA-F]{64}$' "$ENV"; then
      die "$ENV already has wallets. Delete it yourself if you really want new ones."
    fi
    mv "$ENV" "$ENV.incomplete.$(date +%s)"   # earlier run that saved no keys
  fi
  read -r -p "Elysium $NETWORK RPC URL: " RPC
  [ -n "$RPC" ] || die "RPC URL required"
  got=$(cast chain-id --rpc-url "$RPC") || die "RPC not reachable"
  [ "$got" = "$CHAIN_ID" ] || die "RPC is chain $got, expected $CHAIN_ID ($NETWORK)"

  read -r -p "Dev wallet address (owner + gets 60% of fees). Blank = use the new deployer wallet: " DEVW

  read -r DEP_A DEP_K <<<"$(newwallet)"
  read -r OP_A  OP_K  <<<"$(newwallet)"
  read -r FUN_A FUN_K <<<"$(newwallet)"
  read -r BUY_A BUY_K <<<"$(newwallet)"
  DEVW="${DEVW:-$DEP_A}"

  umask 077
  cat >"$ENV" <<EOF
# Echo $NETWORK — generated $(date -u +%FT%TZ). SECRETS. Do not commit or share.
NETWORK=$NETWORK
ELYSIUM_RPC_URL=$RPC
ELYSIUM_CHAIN_ID=$CHAIN_ID
DEPLOYER_ADDRESS=$DEP_A
DEPLOYER_KEY=$DEP_K
DEV_WALLET=$DEVW
OPERATOR=$OP_A
OPERATOR_KEY=$OP_K
FUNDING_WALLET=$FUN_A
FUNDING_KEY=$FUN_K
BUYBACK_WALLET=$BUY_A
BUYBACK_KEY=$BUY_K
DEPLOY_FEE_WEI=$DEFAULT_FEE
HL_TESTNET=$HL_TESTNET
ADMIN_TOKEN=
KEEPER_URL=
REGISTRY_ADDRESS=
POOL_ADDRESS=
ROUTER_ADDRESS=
SPLITTER_ADDRESS=
EOF
  chmod 600 "$ENV"
  say "Wrote $ENV"
  echo "Fund these with $NETWORK HYPE on Elysium:"
  echo "  deployer  $DEP_A   (gas for 4 deploys)"
  echo "  operator  $OP_A   (keeper gas, small)"
  [ "$NETWORK" = testnet ] && echo "Faucet: $EXPLORER/faucet   Bridge from HyperEVM testnet: $EXPLORER/bridge"
  echo "Then: ./echo.sh balances && ./echo.sh deploy"
}

cmd_balances() {
  need cast "install Foundry"; load
  for w in DEPLOYER_ADDRESS DEV_WALLET OPERATOR FUNDING_WALLET BUYBACK_WALLET; do
    printf "%-17s %s  %s HYPE\n" "$w" "${!w}" "$(cast balance "${!w}" --ether --rpc-url "$ELYSIUM_RPC_URL")"
  done
}

cmd_deploy() {
  need forge "install Foundry"; load
  bal=$(cast balance "$DEPLOYER_ADDRESS" --rpc-url "$ELYSIUM_RPC_URL")
  [ "$bal" != "0" ] || die "deployer $DEPLOYER_ADDRESS has no HYPE on $NETWORK"
  cd "$ROOT/contracts"
  say "forge test"
  forge test
  if [ "$NETWORK" = mainnet ]; then
    echo "About to deploy to Elysium MAINNET from $DEPLOYER_ADDRESS. Owner after deploy: $DEV_WALLET. Contracts start paused."
    read -r -p "Type DEPLOY to continue: " ok; [ "$ok" = DEPLOY ] || die "cancelled"
  fi
  say "Deploying to Elysium $NETWORK ($CHAIN_ID)"
  forge script script/Deploy.s.sol --rpc-url "$ELYSIUM_RPC_URL" --broadcast --private-key "$DEPLOYER_KEY"
  RUN="broadcast/Deploy.s.sol/$CHAIN_ID/run-latest.json"
  [ -f "$RUN" ] || die "no $RUN: deploy did not broadcast"
  eval "$(python3 - "$RUN" <<'PY'
import json, sys
names = {"AgentRegistry": "REGISTRY_ADDRESS", "DailyPool": "POOL_ADDRESS",
         "FeeRouter": "ROUTER_ADDRESS", "ProfitSplitter": "SPLITTER_ADDRESS"}
for tx in json.load(open(sys.argv[1]))["transactions"]:
    if tx.get("transactionType") == "CREATE" and tx.get("contractName") in names:
        print(f'{names[tx["contractName"]]}={tx["contractAddress"]}')
PY
)"
  for k in REGISTRY_ADDRESS POOL_ADDRESS ROUTER_ADDRESS SPLITTER_ADDRESS; do
    [ -n "${!k:-}" ] || die "could not read $k from $RUN"
    setvar "$k" "${!k}"
    echo "$k=${!k}   $EXPLORER/explorer/address/${!k}"
  done
  say "Saved addresses to $ENV. All four are PAUSED and owned by $DEV_WALLET."
  echo "Next: ./echo.sh verify, then ./echo.sh keeper-setup"
}

cmd_verify() {
  need forge "install Foundry"; load
  cd "$ROOT/contracts"
  V=(--verifier blockscout --verifier-url "$EXPLORER/api/" --chain "$CHAIN_ID" --watch)
  forge verify-contract "$REGISTRY_ADDRESS" src/AgentRegistry.sol:AgentRegistry "${V[@]}" \
    --constructor-args "$(cast abi-encode 'c(address,address,address,uint256)' "$DEPLOYER_ADDRESS" "$OPERATOR" "$DEV_WALLET" "$DEPLOY_FEE_WEI")"
  forge verify-contract "$POOL_ADDRESS" src/DailyPool.sol:DailyPool "${V[@]}" \
    --constructor-args "$(cast abi-encode 'c(address,address,address,address)' "$DEPLOYER_ADDRESS" "$OPERATOR" "$REGISTRY_ADDRESS" "$FUNDING_WALLET")"
  forge verify-contract "$ROUTER_ADDRESS" src/FeeRouter.sol:FeeRouter "${V[@]}" \
    --constructor-args "$(cast abi-encode 'c(address,address,address)' "$DEPLOYER_ADDRESS" "$POOL_ADDRESS" "$DEV_WALLET")"
  forge verify-contract "$SPLITTER_ADDRESS" src/ProfitSplitter.sol:ProfitSplitter "${V[@]}" \
    --constructor-args "$(cast abi-encode 'c(address,address,address,address,address)' "$DEPLOYER_ADDRESS" "$OPERATOR" "$REGISTRY_ADDRESS" "${OLD_BUYBACK_WALLET:-$BUYBACK_WALLET}" "$DEV_WALLET")"
}

cmd_keeper_setup() {
  cd "$ROOT/keeper"
  [ -d .venv ] || python3 -m venv .venv
  .venv/bin/pip install -q --upgrade pip
  .venv/bin/pip install -q -r requirements.txt
  say "keeper unit tests"
  .venv/bin/python -m unittest discover tests
}

kpy() { load; cd "$ROOT/keeper"; [ -x .venv/bin/python ] || die "run ./echo.sh keeper-setup first"; DB_PATH="$ROOT/keeper/echo-$NETWORK.db" .venv/bin/python "$@"; }

KEYSTORE="$ROOT/agents.$NETWORK.json"

agent_keys_json() { AGENT_KEYSTORE="$KEYSTORE" kpy -m keeper.cli keys-json; }

cli() {  # run a keeper CLI command with the local keystore + service URL
  AGENT_KEYSTORE="$KEYSTORE" CLI_DB_PATH="$ROOT/keeper/echo-cli-$NETWORK.db" kpy -m keeper.cli "$@"
}

ensure_admin_token() {
  load
  if [ -z "${ADMIN_TOKEN:-}" ]; then
    setvar ADMIN_TOKEN "$(python3 -c 'import secrets; print(secrets.token_hex(24))')"
    load
  fi
}

cmd_keeper_local() {
  load
  [ -n "${REGISTRY_ADDRESS:-}" ] || die "deploy first"
  say "keeper on http://localhost:8080 (DRY_RUN: no orders, no transactions). Ctrl-C to stop."
  HL_AGENT_KEYS="$(agent_keys_json)" DRY_RUN=true PORT=8080 kpy -m keeper.main
}

# Only these go to Railway. Agent account keys, deployer and buyback keys stay on this Mac.
RAILWAY_VARS=(ELYSIUM_RPC_URL ELYSIUM_CHAIN_ID REGISTRY_ADDRESS POOL_ADDRESS ROUTER_ADDRESS SPLITTER_ADDRESS
              OPERATOR_KEY FUNDING_KEY HL_TESTNET ADMIN_TOKEN)

cmd_railway() {
  need railway "brew install railway"; ensure_admin_token
  for k in "${RAILWAY_VARS[@]}"; do [ -n "${!k:-}" ] || die "$k is empty in $ENV"; done
  cd "$ROOT/keeper"
  railway status >/dev/null 2>&1 || { say "Link a Railway project (pick 'Create new' -> name it echo-keeper)"; railway init; }
  if ! railway variables >/dev/null 2>&1; then
    say "Creating the echo-keeper service"
    railway add --service echo-keeper || die "couldn't create the service: add an empty service named echo-keeper in the Railway dashboard, then rerun"
    railway service echo-keeper >/dev/null 2>&1 || true
    railway variables >/dev/null 2>&1 || die "service not linked: run 'railway service' in ~/dev/echo/keeper, pick echo-keeper, then rerun"
  fi
  args=()
  for k in "${RAILWAY_VARS[@]}"; do args+=(--set "$k=${!k}"); done
  args+=(--set "HL_AGENT_KEYS=$(agent_keys_json)" --set "DRY_RUN=true" --set "AUTO_FUND=true" --set "DB_PATH=/data/echo.db")
  say "Setting variables (DRY_RUN=true)"
  railway variables "${args[@]}" --skip-deploys >/dev/null
  railway volume add --mount-path /data 2>/dev/null || echo "(volume: add one mounted at /data in the Railway dashboard if this didn't create it)"
  say "Deploying"
  railway up --detach
  dom=$(railway domain 2>/dev/null | grep -Eo 'https://[^ ]+' | head -1 || true)
  if [ -n "$dom" ]; then setvar KEEPER_URL "$dom"; echo "Keeper URL: $dom (saved as KEEPER_URL)"; fi
  echo "Check \$KEEPER_URL/health, /agents, /leaders. Logs: railway logs"
}

cmd_railway_keys() {
  need railway "brew install railway"; load
  cd "$ROOT/keeper"
  n=$(agent_keys_json | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
  # Own-funds agents only: their account keys (can move funds) so the keeper can pay withdrawals.
  # Pool agents' account keys never leave this Mac.
  acct=$(cli account-keys-json) || die "couldn't read agent modes from the keeper (is KEEPER_URL set?)"
  m=$(printf '%s' "$acct" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
  railway variables --set "HL_AGENT_KEYS=$(agent_keys_json)" --set "HL_ACCOUNT_KEYS=$acct" \
    --set "BUYBACK_WALLET=${BUYBACK_WALLET:-}" --set "DEV_WALLET=${DEV_WALLET:-}" >/dev/null
  say "Pushed $n agent API key(s) and $m own-funds account key(s) to Railway (redeploys the keeper)"
}

cmd_new_agent() {
  load; [ -n "${1:-}" ] || die "usage: ./echo.sh new-agent <agent_id>"
  cli new-agent "$1"
  read -r -p "Go ahead for real? (yes/no) " ok; [ "$ok" = yes ] || die "cancelled"
  cli new-agent "$1" --execute
}

cmd_keeper_deploy() { need railway "brew install railway"; load; cd "$ROOT/keeper"; railway up --detach; }

cmd_site() {
  need railway "brew install railway"; load
  [ -n "${KEEPER_URL:-}" ] || die "KEEPER_URL is empty in $ENV: run ./echo.sh railway first"
  cd "$ROOT/site"
  if ! railway status >/dev/null 2>&1; then
    say "Link this folder to your echo-keeper project (pick echo-keeper / production; skip or pick any service)"
    railway link
  fi
  if ! railway service echo-site >/dev/null 2>&1; then
    say "Creating the echo-site service (choose Empty Service, name echo-site, press Esc at variables)"
    railway add --service echo-site || die "couldn't create echo-site: add an empty service named echo-site in the dashboard, then rerun"
    railway service echo-site >/dev/null 2>&1 || true
  fi
  railway status 2>/dev/null | grep -q "echo-site" || die "this folder isn't linked to echo-site: run 'railway service' in ~/dev/echo/site and pick echo-site"
  say "Setting site variables"
  railway variables --set "KEEPER_URL=$KEEPER_URL" --set "REGISTRY_ADDRESS=$REGISTRY_ADDRESS" \
    --set "ELYSIUM_CHAIN_ID=$ELYSIUM_CHAIN_ID" --set "EXPLORER_URL=$EXPLORER" \
    --set "TOKEN_ADDRESS=${TOKEN_ADDRESS:-}" --skip-deploys >/dev/null
  say "Deploying the site"
  railway up --detach
  dom=$(railway domain 2>/dev/null | grep -Eo 'https://[^ ]+' | head -1 || true)
  [ -n "$dom" ] && { setvar SITE_URL "$dom"; echo "Site: $dom (saved as SITE_URL)"; }
}

cmd_feeder() {
  need cast "install Foundry"; load
  if [ -z "${FEEDER_ADDRESS:-}" ]; then
    read -r FA FK <<<"$(newwallet)"
    setvar FEEDER_ADDRESS "$FA"
    setvar FEEDER_KEY "$FK"
    load
    say "Created the pool-feeder wallet"
  fi
  echo "Pool feeder: $FEEDER_ADDRESS"
  echo "Put this address in Montra's 40% slot. The keeper forwards whatever it receives to the DailyPool."
  if command -v railway >/dev/null && (cd "$ROOT/keeper" && railway status >/dev/null 2>&1); then
    (cd "$ROOT/keeper" && railway variables --set "FEEDER_KEY=$FEEDER_KEY" >/dev/null) && echo "Pushed FEEDER_KEY to the keeper on Railway (it redeploys)."
  fi
}

cmd_bridge() {
  load
  need railway "npm i -g @railway/cli"
  if [ -z "${ENSO_API_KEY:-}" ]; then
    printf "Enso API key (input hidden): "; read -rs EK; echo
    [ -n "$EK" ] || die "no key entered"
    setvar ENSO_API_KEY "$EK"; load
  fi
  cd "$ROOT/keeper"
  railway variables --set "ENSO_API_KEY=$ENSO_API_KEY" --set "AUTO_BRIDGE=true" \
    --set "BRIDGE_MAX_FEE_BPS=${BRIDGE_MAX_FEE_BPS:-100}" --set "BRIDGE_MIN_HYPE=${BRIDGE_MIN_HYPE:-0.1}" >/dev/null
  say "Fast bridge on. The keeper redeploys; with DRY_RUN=true it only logs the quotes it would use."
  echo "Also needed for hands-off funding: AUTO_CORE_DEPOSIT=true (after one small HyperEVM -> Hyperliquid test send)."
}

cmd_evm_usdc() {  # USDC sent to an agent's address on HyperEVM -> that agent's Hyperliquid perps
  need cast "install Foundry"; load
  local id="${1:-}"; [ -n "$id" ] || die "usage: ./echo.sh evm-usdc <agent id>"
  local KS="$ROOT/agents.$NETWORK.json" EVM_RPC="${HYPEREVM_RPC_URL:-https://rpc.hyperliquid.xyz/evm}"
  local USDC CDW
  if [ "$NETWORK" = mainnet ]; then
    USDC=0xb88339CB7199b77E23DB6E890353E22632Ba630f; CDW=0x6B9E773128f453f5c2C60935Ee2DE2CBc5390A24
  else
    USDC=0x2B3370eE501B4a559b57D449569354196457D8Ab; CDW=0x0B80659a4076E9E93C7DbE0f10675A16a3e5C206
  fi
  local ACC AK
  ACC=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]]['account'])" "$KS" "$id") || die "agent $id not in $KS"
  AK=$(python3 -c "import json,sys;print(json.load(open(sys.argv[1]))[sys.argv[2]]['account_key'])" "$KS" "$id")
  local bal gas
  bal=$(cast call "$USDC" "balanceOf(address)(uint256)" "$ACC" --rpc-url "$EVM_RPC" | awk '{print $1}')
  gas=$(cast balance "$ACC" --rpc-url "$EVM_RPC")
  echo "agent $id account $ACC on HyperEVM: $(python3 -c "print($bal/1e6)") USDC, $(cast from-wei "$gas") HYPE"
  [ "$bal" -gt 0 ] || die "no USDC on HyperEVM for this agent"
  [ "$gas" -ge 300000000000000 ] || die "needs ~0.002 HYPE on HyperEVM for gas: send it to $ACC (HyperEVM network), then rerun"
  read -r -p "Deposit all of it into the agent's Hyperliquid perps? (yes/no) " ok
  [ "$ok" = yes ] || die "cancelled"
  cast send "$USDC" "approve(address,uint256)" "$CDW" "$bal" --private-key "$AK" --rpc-url "$EVM_RPC" >/dev/null && echo "approved"
  cast send "$CDW" "deposit(uint256,uint32)" "$bal" 0 --private-key "$AK" --rpc-url "$EVM_RPC" | grep -E "^(status|transactionHash)"
  say "Deposited. It shows up in the agent's perps balance within a few seconds."
}

SEAL="$ROOT/seal.$NETWORK.pem"

cmd_seal_setup() {
  # The keeper creates agents' keys itself. Their account keys (which can move funds) are sealed
  # to a public key; the private half (seal.<network>.pem) never leaves this Mac.
  need railway "brew install railway"; load
  if [ ! -f "$SEAL" ]; then
    kpy -c "
from Crypto.PublicKey import RSA
import os
k = RSA.generate(3072)
open('$SEAL', 'wb').write(k.export_key())
os.chmod('$SEAL', 0o600)
"
    say "Created $SEAL (back it up somewhere safe; without it the keeper-made agents' keys can't be opened)"
  fi
  [ -n "${KEYSTORE_SECRET:-}" ] || { setvar KEYSTORE_SECRET "$(python3 -c 'import secrets; print(secrets.token_hex(32))')"; load; }
  PUB=$(kpy -c "
from Crypto.PublicKey import RSA
import base64
print(base64.b64encode(RSA.import_key(open('$SEAL').read()).publickey().export_key()).decode())")
  setvar SEAL_PUBLIC_KEY "$PUB"; load
  # real-crypto self test: seal with the public key, open with seal.pem; encrypt/decrypt with the secret
  SEAL_FILE="$SEAL" kpy -c "
import os
from keeper.keystore import seal, unseal, enc, dec
k = '0x' + os.urandom(32).hex()
assert unseal(open(os.environ['SEAL_FILE']).read(), seal(os.environ['SEAL_PUBLIC_KEY'], k)) == k
assert dec(os.environ['KEYSTORE_SECRET'], enc(os.environ['KEYSTORE_SECRET'], k)) == k
print('crypto self-test ok')
" || die "crypto self-test failed: nothing was pushed"
  cd "$ROOT/keeper"
  railway variables --set "KEYSTORE_SECRET=$KEYSTORE_SECRET" --set "SEAL_PUBLIC_KEY=$SEAL_PUBLIC_KEY" \
    --set "AUTO_ONBOARD=true" --set "BUYBACK_WALLET=${BUYBACK_WALLET:-}" --set "DEV_WALLET=${DEV_WALLET:-}" >/dev/null
  say "Automatic agent setup is on. New deploys go Live by themselves within a few minutes."
}

cmd_sync_keys() { load; SEAL_PRIVATE_KEY_FILE="$SEAL" cli sync-keys; }

cmd_pool_payments() {  # pool agents may pay ONLY these Echo-approved services, within platform caps
  need railway "brew install railway"; load
  local services="${1:-}"
  [ -n "$services" ] || die "usage: NETWORK=mainnet ./echo.sh pool-payments '[{\"origin\":\"https://…\",\"payTo\":\"0x…\"}]'"
  printf '%s' "$services" | python3 -c 'import json,sys; v=json.load(sys.stdin); assert isinstance(v,list) and all(s.get("origin","").startswith("https://") and len(s.get("payTo",""))==42 for s in v)' \
    || die "services must be a JSON list of {\"origin\": \"https://…\", \"payTo\": \"0x…\"}"
  SEAL_PRIVATE_KEY_FILE="$SEAL" cli sync-keys >/dev/null
  # pool agents' account keys go in their OWN variable: never HL_ACCOUNT_KEYS, which enables withdrawals
  local keys n
  keys=$(cli pool-keys-json) || die "couldn't read agents from the keeper (is KEEPER_URL set?)"
  n=$(printf '%s' "$keys" | python3 -c 'import json,sys; print(len(json.load(sys.stdin)))')
  cd "$ROOT/keeper"
  railway variables --set "POOL_PAYMENTS=true" --set "POOL_PAY_SERVICES=$services" --set "HL_POOL_PAY_KEYS=$keys" >/dev/null
  say "Pool payments on for $n pool agent(s); approved services: $services (redeploys the keeper)"
}

cmd_pool_payments_off() {
  need railway "brew install railway"; load
  cd "$ROOT/keeper"
  railway variables --set "POOL_PAYMENTS=false" --set "HL_POOL_PAY_KEYS={}" >/dev/null
  say "Pool payments off; pool agents' keys removed from Railway (redeploys the keeper)"
}

# Shorten how long deployer payouts wait before they can be claimed (ProfitSplitter.setClaimDelay).
# The contract only allows shortening, and only payouts credited after the change use the new delay.
cmd_claim_delay() {
  need cast "install Foundry"; load
  local hours="${1:-}"
  [[ "$hours" =~ ^[0-9]+$ ]] && [ "$hours" -ge 1 ] || die "usage: NETWORK=mainnet ./echo.sh claim-delay <hours> [--execute]   e.g. claim-delay 48"
  [ -n "${SPLITTER_ADDRESS:-}" ] || die "SPLITTER_ADDRESS isn't set in $ENV"
  local secs=$((hours * 3600)) cur owner
  cur=$(cast call "$SPLITTER_ADDRESS" "claimDelay()(uint64)" --rpc-url "$ELYSIUM_RPC_URL") || die "couldn't read the ProfitSplitter"
  cur=${cur%% *}
  owner=$(cast call "$SPLITTER_ADDRESS" "owner()(address)" --rpc-url "$ELYSIUM_RPC_URL")
  say "ProfitSplitter $SPLITTER_ADDRESS"
  echo "  claim delay: $((cur / 3600))h now -> ${hours}h"
  echo "  owner:       $owner"
  [ "$secs" -lt "$cur" ] || die "The delay can only be shortened, and it's already $((cur / 3600))h."
  echo "  Payouts credited after this change unlock ${hours}h after settlement; earlier ones keep their old unlock time."
  echo "  It can't be lengthened again later without deploying a new splitter."
  if [ "${2:-}" != "--execute" ]; then echo "Dry run: nothing sent. Re-run with --execute to send it."; return; fi
  local dep
  dep=$(cast wallet address --private-key "$DEPLOYER_KEY" 2>/dev/null || true)
  if [ "$(printf %s "$dep" | tr A-F a-f)" = "$(printf %s "$owner" | tr A-F a-f)" ]; then
    cast send "$SPLITTER_ADDRESS" "setClaimDelay(uint64)" "$secs" --private-key "$DEPLOYER_KEY" --rpc-url "$ELYSIUM_RPC_URL" \
      | grep -E "^(status|transactionHash)"
    echo "  now: $(( $(cast call "$SPLITTER_ADDRESS" "claimDelay()(uint64)" --rpc-url "$ELYSIUM_RPC_URL" | cut -d' ' -f1) / 3600 ))h"
  else
    echo "The owner isn't a key in $ENV, so send it from the owner wallet ($owner):"
    echo "  $EXPLORER/address/$SPLITTER_ADDRESS -> Write contract -> setClaimDelay($secs)"
    echo "  or raw calldata: $(cast calldata "setClaimDelay(uint64)" "$secs")"
  fi
}

# --- buybacks -----------------------------------------------------------------------------------
setenv() {  # setenv KEY VALUE: replace KEY=... in $ENV, or append it
  python3 - "$ENV" "$1" "$2" <<'EOF'
import sys
path, k, v = sys.argv[1:]
lines = open(path).read().splitlines()
out, done = [], False
for l in lines:
    if l.startswith(k + "="):
        out.append(f"{k}={v}"); done = True
    else:
        out.append(l)
if not done:
    out.append(f"{k}={v}")
open(path, "w").write("\n".join(out) + "\n")
EOF
}

# Find $ECHO's Uniswap v4 pool (fee, tick spacing, hook, pair) from the Initialize event in its launch tx,
# and save it. Reads one transaction receipt, so it works on RPC plans that limit log searches.
cmd_buyback_discover() {
  need cast "install Foundry"; need python3 "install Python 3"; load
  local pm="${POOL_MANAGER:-0xE2e105d3F7209A9DA11f83cCf3E7398a753823F1}"
  local tx="${1:-${ECHO_LAUNCH_TX:-0x4117f2324d0a0761fb5841523a9ce5a51772c873454a61db255eed85f9de04a0}}"
  local token="${ECHO_TOKEN:-0xa36d9618b15ea34e6bd116c820793fa697e13777}"
  local t0 rc
  t0=$(cast keccak "Initialize(bytes32,address,address,uint24,int24,address,uint160,int24)")
  say "Reading \$ECHO's launch tx $tx"
  rc=$(cast receipt "$tx" --json --rpc-url "$ELYSIUM_RPC_URL" 2>&1) || die "couldn't read the receipt: $rc"
  printf %s "$rc" | python3 -c '
import json, sys
pm, t0, token = (x.lower() for x in sys.argv[1:4])
logs = json.load(sys.stdin).get("logs", [])
hits = [l for l in logs if l["topics"] and l["topics"][0].lower() == t0 and l["address"].lower() == pm
        and token[2:] in (l["topics"][2][-40:].lower(), l["topics"][3][-40:].lower())]
if not hits:
    others = sorted({l["address"] for l in logs})
    sys.exit("no Initialize event for $ECHO from that PoolManager in this tx. Contracts that logged: " + ", ".join(others))
l = hits[0]
t, d = l["topics"], l["data"][2:]
w = [d[i:i + 64] for i in range(0, len(d), 64)]
def i24(h):
    v = int(h, 16) & 0xFFFFFF
    return v - (1 << 24) if v >= 1 << 23 else v
print("ECHO_POOL_ID", t[1])
print("ECHO_POOL_CURRENCY0", "0x" + t[2][-40:])
print("ECHO_POOL_CURRENCY1", "0x" + t[3][-40:])
print("ECHO_POOL_FEE", int(w[0], 16))
print("ECHO_POOL_TICK_SPACING", i24(w[1]))
print("ECHO_POOL_HOOKS", "0x" + w[2][-40:])
print("ECHO_LAUNCH_TX", l["transactionHash"])
' "$pm" "$t0" "$token" > /tmp/echo-pool.txt 2>&1 || die "$(cat /tmp/echo-pool.txt 2>/dev/null)"
  setenv BUYBACK_POOL_MANAGER "$pm"
  while read -r k v; do setenv "$k" "$v"; printf "  %-24s %s\n" "$k" "$v"; done < /tmp/echo-pool.txt
  rm -f /tmp/echo-pool.txt
  say "Saved to $ENV. Paste the lines above to Claude."
}

# Make a fresh buyback wallet for automated buy-and-burn. The old one is kept (OLD_BUYBACK_*) so you can
# move what's left. Nothing on Railway or the contracts changes here.
cmd_new_buyback_wallet() {
  need cast "install Foundry"; need python3 "install Python 3"; load
  if grep -q '^OLD_BUYBACK_KEY=' "$ENV"; then
    die "An old buyback wallet is already saved (OLD_BUYBACK_WALLET in $ENV). Move its funds and delete those two lines first."
  fi
  local A K
  read -r A K <<<"$(newwallet)"
  setenv OLD_BUYBACK_WALLET "${BUYBACK_WALLET:-}"
  setenv OLD_BUYBACK_KEY "${BUYBACK_KEY:-}"
  setenv BUYBACK_WALLET "$A"
  setenv BUYBACK_KEY "$K"
  chmod 600 "$ENV"
  say "New buyback wallet: $A"
  echo "  Its key is saved in $ENV (not printed). The old wallet is kept as OLD_BUYBACK_WALLET / OLD_BUYBACK_KEY."
  echo "  Nothing on Railway or the contracts changed yet: that happens when buybacks are switched on."
}

# Deploy EchoBuyback (buy $ECHO from its v4 pool and burn it). Run buyback-discover first.
cmd_buyback_deploy() {
  need forge "install Foundry"; need cast "install Foundry"; load
  for k in BUYBACK_POOL_MANAGER ECHO_POOL_FEE ECHO_POOL_TICK_SPACING ECHO_POOL_HOOKS ECHO_POOL_ID BUYBACK_WALLET; do
    [ -n "${!k:-}" ] || die "$k isn't set: run ./echo.sh buyback-discover and ./echo.sh new-buyback-wallet first"
  done
  local token="${ECHO_TOKEN:-0xa36d9618b15ea34e6bd116c820793fa697e13777}" max="${BUYBACK_MAX_HYPE:-2}" bps="${BUYBACK_SLIPPAGE_BPS:-100}"
  local args=("$BUYBACK_POOL_MANAGER" "$token" "$ECHO_POOL_FEE" "$ECHO_POOL_TICK_SPACING" "$ECHO_POOL_HOOKS" "$ECHO_POOL_ID"
              "$BUYBACK_WALLET" "$(cast to-wei "$max")" "$bps")
  cd "$ROOT/contracts"
  forge test --match-contract EchoBuybackTest -q || die "EchoBuyback tests failed: not deploying"
  say "Deploying EchoBuyback: operator $BUYBACK_WALLET, max $max HYPE per buy, max ${bps} bps price move"
  local out addr
  out=$(forge create src/EchoBuyback.sol:EchoBuyback --rpc-url "$ELYSIUM_RPC_URL" --private-key "$DEPLOYER_KEY" \
        --broadcast --constructor-args "${args[@]}" 2>&1) || die "deploy failed: $out"
  addr=$(printf "%s\n" "$out" | awk '/Deployed to:/{print $3}')
  [[ "$addr" =~ ^0x[0-9a-fA-F]{40}$ ]] || die "couldn't read the address: $out"
  setenv BUYBACK_CONTRACT "$addr"
  echo "  EchoBuyback: $EXPLORER/address/$addr"
  forge verify-contract "$addr" src/EchoBuyback.sol:EchoBuyback --verifier blockscout --verifier-url "$EXPLORER/api/" \
    --chain "$CHAIN_ID" --watch --constructor-args "$(cast abi-encode 'c(address,address,uint24,int24,address,bytes32,address,uint256,uint16)' "${args[@]}")" \
    || echo "  (verification didn't go through; run it again later, the contract works either way)"
  say "Next: send ~0.05 HYPE on Elysium to $BUYBACK_WALLET, then ./echo.sh buyback-test"
}

# Simulate a small buy-and-burn (nothing sent). With --execute, actually do it.
cmd_buyback_test() {
  need cast "install Foundry"; load
  [ -n "${BUYBACK_CONTRACT:-}" ] || die "no BUYBACK_CONTRACT yet: run ./echo.sh buyback-deploy"
  local amt="${1:-0.01}" wei out bal
  [ "$amt" = "--execute" ] && { amt=0.01; set -- 0.01 --execute; }
  wei=$(cast to-wei "$amt")
  bal=$(cast balance "$BUYBACK_WALLET" --ether --rpc-url "$ELYSIUM_RPC_URL")
  say "Buyback wallet $BUYBACK_WALLET holds $bal HYPE on Elysium"
  out=$(cast call "$BUYBACK_CONTRACT" "buyAndBurn(uint256)(uint256)" 0 --from "$BUYBACK_WALLET" --value "$wei" \
        --rpc-url "$ELYSIUM_RPC_URL" 2>&1) || die "Simulation reverted, nothing was sent:
$out"
  echo "  Simulated: $amt HYPE would burn $(cast from-wei "${out%% *}") \$ECHO"
  if [ "${2:-}" != "--execute" ]; then echo "Dry run. To really buy and burn $amt HYPE: ./echo.sh buyback-test $amt --execute"; return; fi
  local min_out
  min_out=$(python3 -c "print(int('${out%% *}') * 98 // 100)")   # same 98%-of-quote floor the keeper uses
  cast send "$BUYBACK_CONTRACT" "buyAndBurn(uint256)" "$min_out" --value "$wei" --private-key "$BUYBACK_KEY" \
    --rpc-url "$ELYSIUM_RPC_URL" | grep -E "^(status|transactionHash)"
  echo "  Burned so far: $(cast from-wei "$(cast call "$BUYBACK_CONTRACT" "totalBurned()(uint256)" --rpc-url "$ELYSIUM_RPC_URL" | cut -d' ' -f1)") \$ECHO"
}

# Switch the keeper's buy-and-burn on and point revenue at the new buyback wallet.
cmd_buyback_on() {
  need railway "brew install railway"; need cast "install Foundry"; load
  [ -n "${BUYBACK_CONTRACT:-}" ] || die "no BUYBACK_CONTRACT yet: run ./echo.sh buyback-deploy and buyback-test first"
  cd "$ROOT/keeper"
  railway variables --set "BUYBACK_WALLET=$BUYBACK_WALLET" --set "BUYBACK_KEY=$BUYBACK_KEY" \
    --set "BUYBACK_CONTRACT=$BUYBACK_CONTRACT" --set "BUYBACKS=true" >/dev/null
  say "Keeper: buy-and-burn on (${BUYBACK_BUYS_PER_DAY:-8} buys a day at random times), revenue now goes to $BUYBACK_WALLET (redeploys the keeper)"
  local dev
  dev=$(cast call "$SPLITTER_ADDRESS" "devWallet()(address)" --rpc-url "$ELYSIUM_RPC_URL")
  echo "Last step, from the ProfitSplitter's owner wallet (0x1B64...6E39 in Rabby):"
  echo "  $EXPLORER/address/$SPLITTER_ADDRESS -> Write contract -> setWallets"
  echo "    _buybackWallet: $BUYBACK_WALLET"
  echo "    _devWallet:     $dev   (unchanged)"
  echo "  or raw calldata: $(cast calldata "setWallets(address,address)" "$BUYBACK_WALLET" "$dev")"
}

# Automatic settlement (keys stay on this Mac): profit -> operator on Hyperliquid -> HYPE -> HyperEVM ->
# Elysium -> ProfitSplitter.settle; plus the buyback wallet's Hyperliquid USDC -> HYPE on Elysium.
cmd_settle_auto() { load; SEAL_PRIVATE_KEY_FILE="$SEAL" cli settle-auto "$@"; }
cmd_dip_claims() { load; SEAL_PRIVATE_KEY_FILE="$SEAL" cli dip-claims "$@"; }  # settle-auto also pays them hourly

SETTLE_PLIST="$HOME/Library/LaunchAgents/app.echolabs.settle.$NETWORK.plist"

cmd_settle_schedule() {
  load
  mkdir -p "$ROOT/logs" "$(dirname "$SETTLE_PLIST")"
  cat > "$SETTLE_PLIST" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>app.echolabs.settle.$NETWORK</string>
  <key>ProgramArguments</key><array>
    <string>/bin/bash</string><string>-lc</string>
    <string>cd '$ROOT' &amp;&amp; echo "--- \$(date -u)" &amp;&amp; NETWORK=$NETWORK ./echo.sh settle-auto --execute</string>
  </array>
  <key>StartInterval</key><integer>3600</integer>
  <key>RunAtLoad</key><true/>
  <key>StandardOutPath</key><string>$ROOT/logs/settle-$NETWORK.log</string>
  <key>StandardErrorPath</key><string>$ROOT/logs/settle-$NETWORK.log</string>
</dict></plist>
EOF
  launchctl unload "$SETTLE_PLIST" 2>/dev/null || true
  launchctl load "$SETTLE_PLIST" || die "launchctl couldn't load $SETTLE_PLIST"
  say "Settlement runs every hour on this Mac while it's awake (log: logs/settle-$NETWORK.log)"
  echo "  Stop it any time: NETWORK=$NETWORK ./echo.sh settle-unschedule"
}

cmd_settle_unschedule() {
  launchctl unload "$SETTLE_PLIST" 2>/dev/null || true
  rm -f "$SETTLE_PLIST"
  say "Hourly settlement removed"
}

cmd_status() { load; cli status; }
cmd_settle_withdraw() { load; SEAL_PRIVATE_KEY_FILE="$SEAL" cli sync-keys; cli settle-withdraw "$@"; }
cmd_settle_finalize() { load; cli settle-finalize "$@"; }

cmd_export_training() {  # every trade, signal and lab record the keeper has, saved under training/<time>/ for future agents
  load
  [ -n "${KEEPER_URL:-}" ] && [ -n "${ADMIN_TOKEN:-}" ] || die "KEEPER_URL and ADMIN_TOKEN must be set in $ENV"
  local dir="$ROOT/training/$(date -u +%Y-%m-%d_%H%M)"
  mkdir -p "$dir"
  echo "Exporting from $KEEPER_URL (agents' Hyperliquid fills too, this can take a minute)..."
  curl -fsS -X POST -H "X-Admin-Token: $ADMIN_TOKEN" -H "Content-Type: application/json" -d '{}' \
    --max-time 900 "$KEEPER_URL/admin/export" -o "$dir/bundle.json" || die "export failed (is ADMIN_TOKEN the same as on Railway?)"
  python3 - "$dir" <<'PY'
import json, os, sys
d = sys.argv[1]
b = json.load(open(os.path.join(d, "bundle.json")))
lines = ["# Echo Labs training data", "", f"Exported {b['exportedAt']} (unix seconds, UTC). One JSON object per line in each file.", "",
         "| file | rows | what a row is |", "|---|---|---|"]
for t, rows in b["tables"].items():
    with open(os.path.join(d, f"{t}.jsonl"), "w") as f:
        for r in rows:
            f.write(json.dumps(r) + "\n")
    lines.append(f"| {t}.jsonl | {len(rows)} | {b['schema'].get(t, '').replace('|', '/')} |")
lines += ["", "Times are unix ms where the column ends in _ms or is `time`, otherwise unix seconds.",
          "Paper and AI trades are simulated on live Hyperliquid prices; live_fills and copy_signals are real money."]
open(os.path.join(d, "README.md"), "w").write("\n".join(lines) + "\n")
print("\n".join(f"  {t}: {n}" for t, n in b["counts"].items()))
PY
  echo "Saved to $dir"
}

case "${1:-}" in
  keys) cmd_keys ;;
  balances) cmd_balances ;;
  deploy) cmd_deploy ;;
  verify) cmd_verify ;;
  keeper-setup) cmd_keeper_setup ;;
  keeper-local) cmd_keeper_local ;;
  railway) cmd_railway ;;
  railway-keys) cmd_railway_keys ;;
  evm-usdc) shift; cmd_evm_usdc "$@" ;;
  seal-setup) cmd_seal_setup ;;
  sync-keys) cmd_sync_keys ;;
  feeder) cmd_feeder ;;
  bridge) cmd_bridge ;;
  keeper-deploy) cmd_keeper_deploy ;;
  site) cmd_site ;;
  new-agent) shift; cmd_new_agent "$@" ;;
  pool-payments) shift; cmd_pool_payments "$@" ;;
  pool-payments-off) cmd_pool_payments_off ;;
  claim-delay) shift; cmd_claim_delay "$@" ;;
  buyback-discover) cmd_buyback_discover ;;
  new-buyback-wallet) cmd_new_buyback_wallet ;;
  buyback-deploy) cmd_buyback_deploy ;;
  buyback-test) shift; cmd_buyback_test "$@" ;;
  buyback-on) cmd_buyback_on ;;
  status) cmd_status ;;
  settle-withdraw) shift; cmd_settle_withdraw "$@" ;;
  settle-finalize) shift; cmd_settle_finalize "$@" ;;
  settle-auto) shift; cmd_settle_auto "$@" ;;
  dip-claims) shift; cmd_dip_claims "$@" ;;
  settle-schedule) cmd_settle_schedule ;;
  settle-unschedule) cmd_settle_unschedule ;;
  v2-deploy) shift; cmd_v2_deploy "$@" ;;
  v2-verify) cmd_v2_verify ;;
  v2-switch) shift; cmd_v2_switch "$@" ;;
  export-training) cmd_export_training ;;
  *) sed -n '2,33p' "$0"; exit 1 ;;
esac
