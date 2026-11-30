// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {AgentRegistry} from "../src/AgentRegistry.sol";
import {AgentRegistryV2} from "../src/AgentRegistryV2.sol";
import {AgentArt} from "../src/AgentArt.sol";
import {DailyPool} from "../src/DailyPool.sol";
import {ProfitSplitter} from "../src/ProfitSplitter.sol";

/// Agents as NFTs: deploys AgentRegistryV2 with its AgentArt (+ a DailyPool and ProfitSplitter that read it), copies every
/// v1 agent across with the same id and holder, then hands ownership to the dev wallet.
///
///   forge script script/DeployV2.s.sol --rpc-url elysium --broadcast
///
/// Env: V2_DEPLOYER_KEY, OLD_REGISTRY, DEV_WALLET, OPERATOR, FUNDING_WALLET, BUYBACK_WALLET,
///      [ROYALTY_BPS=500], [CLAIM_DELAY_S=172800], [DRY_RUN=false]
/// V2_DEPLOYER_KEY only pays gas and is the temporary owner while it imports; ownership moves to
/// DEV_WALLET at the end.
/// The v1 registry must already be paused (no v1 deploy can slip in after the snapshot). v2 is left
/// paused: no deploys, leader changes or transfers until the keeper runs on it and the dev wallet
/// unpauses it (./echo.sh v2-switch). Every token is minted locked until the keeper unlocks it.
contract DeployV2 is Script {
    function run() external returns (address registryV2, address poolV2, address splitterV2) {
        AgentRegistry old = AgentRegistry(vm.envAddress("OLD_REGISTRY"));
        address dev = vm.envAddress("DEV_WALLET");
        address operator = vm.envAddress("OPERATOR");
        address funding = vm.envAddress("FUNDING_WALLET");
        address buyback = vm.envAddress("BUYBACK_WALLET");
        uint96 royaltyBps = uint96(vm.envOr("ROYALTY_BPS", uint256(500)));
        uint64 claimDelay = uint64(vm.envOr("CLAIM_DELAY_S", uint256(48 hours)));

        if (!vm.envOr("DRY_RUN", false)) require(old.paused(), "pause the v1 registry first");

        uint256 pk = vm.envUint("V2_DEPLOYER_KEY");
        address me = vm.addr(pk);
        vm.startBroadcast(pk);
        AgentRegistryV2 reg = new AgentRegistryV2(me, operator, old.feeRecipient(), old.deployFee(), buyback, royaltyBps);
        reg.setPaused(true);
        reg.setArt(address(new AgentArt()));

        // same caps and active window as v1
        for (uint8 r; r < 3; ++r) {
            (uint8 lev, uint16 pos, uint16 stop) = old.caps(AgentRegistry.Risk(r));
            reg.setCaps(AgentRegistryV2.Risk(r), AgentRegistryV2.Caps(lev, pos, stop));
        }
        if (old.activeWindow() != reg.activeWindow()) reg.setActiveWindow(old.activeWindow());

        uint256 n = old.agentCount();
        for (uint256 id = 1; id <= n; ++id) {
            AgentRegistry.Agent memory a = old.getAgent(id);
            reg.importAgent(
                id,
                a.deployer,
                AgentRegistryV2.Snapshot({
                    status: AgentRegistryV2.Status(uint8(a.status)),
                    risk: AgentRegistryV2.Risk(uint8(a.risk)),
                    createdAt: a.createdAt,
                    lastActiveAt: a.lastActiveAt,
                    vault: a.vault,
                    name: a.name,
                    leaders: a.leaders
                })
            );
        }
        reg.sealImports(n);

        DailyPool pool = new DailyPool(dev, operator, address(reg), funding);
        ProfitSplitter splitter = new ProfitSplitter(me, operator, address(reg), buyback, dev);
        splitter.setClaimDelay(claimDelay);
        splitter.setOwner(dev);
        reg.setOwner(dev);
        vm.stopBroadcast();

        // read back: every agent matches v1
        for (uint256 id = 1; id <= n; ++id) {
            AgentRegistry.Agent memory a = old.getAgent(id);
            AgentRegistryV2.Agent memory b = reg.getAgent(id);
            require(b.deployer == a.deployer && b.vault == a.vault && uint8(b.status) == uint8(a.status), "mismatch");
            require(keccak256(bytes(b.name)) == keccak256(bytes(a.name)) && b.leaders.length == a.leaders.length, "mismatch");
        }

        console2.log("Imported agents ", n);
        console2.log("AgentRegistryV2 ", address(reg));
        console2.log("AgentArt        ", reg.art());
        console2.log("DailyPool v2    ", address(pool));
        console2.log("ProfitSplitter2 ", address(splitter));
        console2.log("v2 is paused. Next: ./echo.sh v2-switch after the next daily payout");
        return (address(reg), address(pool), address(splitter));
    }
}
