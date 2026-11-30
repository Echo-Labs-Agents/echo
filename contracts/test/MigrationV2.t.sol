// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {AgentRegistry} from "../src/AgentRegistry.sol";
import {AgentRegistryV2} from "../src/AgentRegistryV2.sol";
import {DailyPool} from "../src/DailyPool.sol";
import {ProfitSplitter} from "../src/ProfitSplitter.sol";
import {DeployV2} from "../script/DeployV2.s.sol";

/// Runs the real migration script against a v1 registry with agents in every state.
contract MigrationV2Test is Test {
    address dev = makeAddr("dev");
    address keeper = makeAddr("keeper");
    address funding = makeAddr("funding");
    address buyback = makeAddr("buyback");
    address alice = makeAddr("alice");
    address bob = makeAddr("bob");
    address leaderA = makeAddr("leaderA");
    address leaderB = makeAddr("leaderB");

    AgentRegistry old;

    function setUp() public {
        vm.warp(1_780_000_000);
        old = new AgentRegistry(dev, keeper, dev, 0.5 ether);
        vm.deal(alice, 10 ether);
        vm.deal(bob, 10 ether);
        address[] memory l1 = new address[](1);
        l1[0] = leaderA;
        address[] memory l2 = new address[](2);
        l2[0] = leaderA;
        l2[1] = leaderB;

        vm.prank(alice);
        old.deploy{value: 0.5 ether}("mew", l2, AgentRegistry.Risk.Conservative); // 1: live
        vm.prank(bob);
        old.deploy{value: 0.5 ether}("riskrider", l1, AgentRegistry.Risk.Degen); // 2: stopped
        vm.prank(alice);
        old.deploy{value: 0.5 ether}("niglet", l1, AgentRegistry.Risk.Degen); // 3: retired
        vm.prank(bob);
        old.deploy{value: 0.5 ether}("cat01", l2, AgentRegistry.Risk.Balanced); // 4: still pending
        vm.startPrank(keeper);
        old.activate(1, makeAddr("v1"));
        old.activate(2, makeAddr("v2"));
        old.activate(3, makeAddr("v3"));
        old.setStatus(2, AgentRegistry.Status.Stopped);
        vm.stopPrank();
        vm.prank(alice);
        old.retire(3);
        vm.prank(dev);
        old.setCaps(AgentRegistry.Risk.Degen, AgentRegistry.Caps(8, 1_500, 1_000));
        vm.warp(block.timestamp + 1 hours);
        vm.prank(dev);
        old.setPaused(true); // step 1 of the cutover: nothing new can appear on v1

        vm.setEnv("V2_DEPLOYER_KEY", vm.toString(uint256(0xA11CE)));
        vm.setEnv("OLD_REGISTRY", vm.toString(address(old)));
        vm.setEnv("DEV_WALLET", vm.toString(dev));
        vm.setEnv("OPERATOR", vm.toString(keeper));
        vm.setEnv("FUNDING_WALLET", vm.toString(funding));
        vm.setEnv("BUYBACK_WALLET", vm.toString(buyback));
    }

    function test_migration_copies_every_agent_and_hands_ownership_to_dev() public {
        (address r, address p, address s) = new DeployV2().run();
        AgentRegistryV2 reg = AgentRegistryV2(r);

        assertEq(reg.agentCount(), 4);
        assertTrue(reg.importsSealed());
        assertTrue(reg.paused()); // nothing moves on v2 until the keeper has switched
        assertEq(reg.owner(), dev);
        assertEq(reg.operator(), keeper);
        assertEq(reg.deployFee(), 0.5 ether);
        assertEq(reg.feeRecipient(), dev);
        (address to, uint256 royalty) = reg.royaltyInfo(4, 100 ether);
        assertEq(to, buyback);
        assertEq(royalty, 5 ether);

        for (uint256 id = 1; id <= 4; ++id) {
            AgentRegistry.Agent memory a = old.getAgent(id);
            AgentRegistryV2.Agent memory b = reg.getAgent(id);
            assertEq(reg.ownerOf(id), a.deployer);
            assertEq(b.vault, a.vault);
            assertEq(uint8(b.status), uint8(a.status));
            assertEq(uint8(b.risk), uint8(a.risk));
            assertEq(b.createdAt, a.createdAt);
            assertEq(b.lastActiveAt, a.lastActiveAt);
            assertEq(b.name, a.name);
            assertEq(b.leaders.length, a.leaders.length);
            for (uint256 k; k < a.leaders.length; ++k) {
                assertEq(b.leaders[k], a.leaders[k]);
            }
            assertEq(reg.isActive(id), old.isActive(id));
            assertTrue(reg.locked(id)); // every imported token starts locked until the keeper unlocks it
        }
        assertEq(reg.balanceOf(alice), 2);
        assertEq(reg.balanceOf(bob), 2);
        (uint8 lev,,) = reg.caps(AgentRegistryV2.Risk.Degen);
        assertEq(lev, 8); // caps copied, including the changed ones

        DailyPool pool = DailyPool(payable(p));
        assertEq(address(pool.registry()), r);
        assertEq(pool.owner(), dev);
        ProfitSplitter splitter = ProfitSplitter(s);
        assertEq(address(splitter.registry()), r);
        assertEq(splitter.owner(), dev);
        assertEq(splitter.claimDelay(), 48 hours);

        // deploys open once the dev wallet unpauses v2, and continue at id 5
        vm.deal(alice, 1 ether);
        address[] memory l = new address[](1);
        l[0] = leaderA;
        vm.prank(alice);
        vm.expectRevert();
        reg.deploy{value: 0.5 ether}("fresh", l, AgentRegistryV2.Risk.Balanced);
        vm.prank(dev);
        reg.setPaused(false);
        vm.prank(alice);
        assertEq(reg.deploy{value: 0.5 ether}("fresh", l, AgentRegistryV2.Risk.Balanced), 5);
    }

    function test_migration_refuses_while_v1_is_still_open() public {
        vm.prank(dev);
        old.setPaused(false);
        DeployV2 d = new DeployV2();
        vm.expectRevert(bytes("pause the v1 registry first"));
        d.run();
    }
}
