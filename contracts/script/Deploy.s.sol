// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Script, console2} from "forge-std/Script.sol";
import {AgentRegistry} from "../src/AgentRegistry.sol";
import {DailyPool} from "../src/DailyPool.sol";
import {FeeRouter} from "../src/FeeRouter.sol";
import {ProfitSplitter} from "../src/ProfitSplitter.sol";

/// forge script script/Deploy.s.sol --rpc-url elysium --broadcast --private-key $DEPLOYER_KEY
/// Env: DEV_WALLET, DEPLOYER_ADDRESS, OPERATOR, FUNDING_WALLET, BUYBACK_WALLET, DEPLOY_FEE_WEI
contract Deploy is Script {
    function run() external {
        address dev = vm.envAddress("DEV_WALLET");
        address deployer = vm.envAddress("DEPLOYER_ADDRESS");
        address operator = vm.envAddress("OPERATOR");
        address funding = vm.envAddress("FUNDING_WALLET");
        address buyback = vm.envAddress("BUYBACK_WALLET");
        uint256 deployFee = vm.envUint("DEPLOY_FEE_WEI");

        vm.startBroadcast();
        // Deployer owns them for a moment so it can pause them, then hands ownership to the dev wallet.
        AgentRegistry registry = new AgentRegistry(deployer, operator, dev, deployFee);
        DailyPool pool = new DailyPool(deployer, operator, address(registry), funding);
        FeeRouter router = new FeeRouter(deployer, address(pool), dev);
        ProfitSplitter splitter = new ProfitSplitter(deployer, operator, address(registry), buyback, dev);

        // Launch paused: no agent deploys, fee routing, pool payouts or settlements until the
        // dev wallet calls setPaused(false) on each.
        registry.setPaused(true);
        pool.setPaused(true);
        router.setPaused(true);
        splitter.setPaused(true);

        registry.setOwner(dev);
        pool.setOwner(dev);
        router.setOwner(dev);
        splitter.setOwner(dev);
        vm.stopBroadcast();

        console2.log("AgentRegistry  ", address(registry));
        console2.log("DailyPool      ", address(pool));
        console2.log("FeeRouter      ", address(router));
        console2.log("ProfitSplitter ", address(splitter));
    }
}
