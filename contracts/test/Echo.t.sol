// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {AgentRegistry} from "../src/AgentRegistry.sol";
import {DailyPool} from "../src/DailyPool.sol";
import {FeeRouter} from "../src/FeeRouter.sol";
import {ProfitSplitter} from "../src/ProfitSplitter.sol";

contract EchoTest is Test {
    AgentRegistry registry;
    DailyPool pool;
    FeeRouter router;
    ProfitSplitter splitter;

    address dev = makeAddr("dev");
    address keeper = makeAddr("keeper");
    address funding = makeAddr("funding");
    address buyback = makeAddr("buyback");
    address alice = makeAddr("alice");
    address bob = makeAddr("bob");
    address leaderA = makeAddr("leaderA");
    address leaderB = makeAddr("leaderB");

    uint256 constant FEE = 5 ether;

    function setUp() public {
        vm.warp(1_780_000_000); // a realistic 2026 timestamp
        registry = new AgentRegistry(dev, keeper, dev, FEE);
        pool = new DailyPool(dev, keeper, address(registry), funding);
        router = new FeeRouter(dev, address(pool), dev);
        splitter = new ProfitSplitter(dev, keeper, address(registry), buyback, dev);
        vm.deal(alice, 100 ether);
        vm.deal(bob, 100 ether);
        vm.deal(keeper, 1_000 ether);
    }

    function _leaders1() internal view returns (address[] memory l) {
        l = new address[](1);
        l[0] = leaderA;
    }

    function _deploy(address who) internal returns (uint256 id) {
        vm.prank(who);
        id = registry.deploy{value: FEE}("ORACLE-01", _leaders1(), AgentRegistry.Risk.Balanced);
    }

    // ---------------------------------------------------------------- FeeRouter

    function test_router_splits_40_60() public {
        uint256 devBefore = dev.balance;
        vm.deal(address(this), 10 ether);
        (bool ok,) = address(router).call{value: 10 ether}("");
        assertTrue(ok);
        router.route();
        assertEq(address(pool).balance, 4 ether);
        assertEq(dev.balance - devBefore, 6 ether);
    }

    // ---------------------------------------------------------------- Registry

    function test_deploy_sends_fee_and_stores_agent() public {
        uint256 devBefore = dev.balance;
        uint256 id = _deploy(alice);
        assertEq(id, 1);
        assertEq(dev.balance - devBefore, FEE);
        AgentRegistry.Agent memory a = registry.getAgent(id);
        assertEq(a.deployer, alice);
        assertEq(a.leaders.length, 1);
        assertEq(uint256(a.status), uint256(AgentRegistry.Status.Pending));
        assertFalse(registry.isActive(id));
    }

    function test_deploy_rejects_wrong_fee_and_bad_leaders() public {
        vm.startPrank(alice);
        vm.expectRevert(AgentRegistry.BadFee.selector);
        registry.deploy{value: 1 ether}("X", _leaders1(), AgentRegistry.Risk.Degen);

        address[] memory dup = new address[](2);
        dup[0] = leaderA;
        dup[1] = leaderA;
        vm.expectRevert(AgentRegistry.BadLeaders.selector);
        registry.deploy{value: FEE}("X", dup, AgentRegistry.Risk.Degen);

        address[] memory four = new address[](4);
        vm.expectRevert(AgentRegistry.BadLeaders.selector);
        registry.deploy{value: FEE}("X", four, AgentRegistry.Risk.Degen);
        vm.stopPrank();
    }

    function test_active_window() public {
        uint256 id = _deploy(alice);
        vm.prank(keeper);
        registry.activate(id, makeAddr("vault1"));
        assertTrue(registry.isActive(id));

        vm.warp(block.timestamp + 12 hours + 1);
        assertFalse(registry.isActive(id));

        uint256[] memory ids = new uint256[](1);
        uint64[] memory ts = new uint64[](1);
        ids[0] = id;
        ts[0] = uint64(block.timestamp - 1 hours);
        vm.prank(keeper);
        registry.recordActivity(ids, ts);
        assertTrue(registry.isActive(id));

        vm.prank(keeper);
        registry.setStatus(id, AgentRegistry.Status.Stopped);
        assertFalse(registry.isActive(id));
    }

    function test_only_keeper_activates() public {
        uint256 id = _deploy(alice);
        vm.prank(alice);
        vm.expectRevert();
        registry.activate(id, makeAddr("vault1"));
    }

    // ---------------------------------------------------------------- DailyPool

    function test_pool_splits_equally_across_active_only() public {
        uint256 a1 = _deploy(alice);
        uint256 a2 = _deploy(bob);
        uint256 a3 = _deploy(bob); // stays Pending -> not active
        vm.startPrank(keeper);
        registry.activate(a1, makeAddr("v1"));
        registry.activate(a2, makeAddr("v2"));
        vm.stopPrank();

        vm.deal(address(pool), 10 ether);
        vm.prank(keeper);
        pool.distribute();

        assertEq(funding.balance, 10 ether);
        assertEq(pool.totalFunded(a1), 5 ether);
        assertEq(pool.totalFunded(a2), 5 ether);
        assertEq(pool.totalFunded(a3), 0);
    }

    function test_pool_once_per_day_and_rolls_over() public {
        vm.deal(address(pool), 3 ether);
        vm.prank(keeper);
        pool.distribute(); // nobody active -> nothing moves
        assertEq(address(pool).balance, 3 ether);

        vm.prank(keeper);
        vm.expectRevert(DailyPool.AlreadyDistributed.selector);
        pool.distribute();

        vm.warp(block.timestamp + 1 days);
        uint256 id = _deploy(alice);
        vm.prank(keeper);
        registry.activate(id, makeAddr("v1"));
        vm.prank(keeper);
        pool.distribute();
        assertEq(funding.balance, 3 ether);
    }

    // ---------------------------------------------------------------- ProfitSplitter

    function test_settle_splits_profit() public {
        uint256 id = _deploy(alice);
        uint256 devBefore = dev.balance;
        uint256 profit = 100 ether;

        vm.prank(keeper);
        splitter.settle{value: 60 ether}(id, profit);

        assertEq(buyback.balance, 30 ether);
        assertEq(dev.balance - devBefore, 10 ether);
        (uint256 unlocked, uint256 locked) = splitter.pending(alice);
        assertEq(unlocked, 0);
        assertEq(locked, 20 ether);
    }

    function test_settle_rejects_wrong_amount() public {
        uint256 id = _deploy(alice);
        vm.prank(keeper);
        vm.expectRevert(ProfitSplitter.BadAmount.selector);
        splitter.settle{value: 50 ether}(id, 100 ether);
    }

    function test_deployer_claims_after_delay() public {
        uint256 id = _deploy(alice);
        vm.startPrank(keeper);
        splitter.settle{value: 60 ether}(id, 100 ether);
        splitter.payLeaderCut{value: 1 ether}(id);
        vm.stopPrank();

        vm.prank(alice);
        vm.expectRevert(ProfitSplitter.NothingToClaim.selector);
        splitter.claim(10);

        vm.warp(block.timestamp + 7 days);
        uint256 before = alice.balance;
        vm.prank(alice);
        splitter.claim(10);
        assertEq(alice.balance - before, 21 ether);
    }
}
