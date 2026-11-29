// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {EchoBuyback, IPoolManagerLite} from "../src/EchoBuyback.sol";

contract MockToken {
    mapping(address => uint256) public balanceOf;

    function mint(address to, uint256 a) external {
        balanceOf[to] += a;
    }

    function transfer(address to, uint256 a) external returns (bool) {
        balanceOf[msg.sender] -= a;
        balanceOf[to] += a;
        return true;
    }
}

interface IUnlockCallback {
    function unlockCallback(bytes calldata data) external returns (bytes memory);
}

/// Behaves like v4's PoolManager for one swap: unlock -> callback, swap returns a delta, the caller must
/// settle exactly what it owes in native currency, and take moves the output token.
contract MockPoolManager {
    uint160 public sqrtP = uint160(1 << 96);
    bytes32 public expectSlot;
    int128 public d0;
    int128 public d1;
    address public synced = address(1);
    uint256 public paid;
    uint160 public lastLimit;
    int256 public lastAmount;
    bool public lastZeroForOne;

    function setSlot(bytes32 s) external {
        expectSlot = s;
    }

    function setDelta(int128 a0, int128 a1) external {
        d0 = a0;
        d1 = a1;
    }

    function unlock(bytes calldata data) external returns (bytes memory r) {
        paid = 0;
        r = IUnlockCallback(msg.sender).unlockCallback(data);
        require(paid == uint256(uint128(-d0)), "not settled");
    }

    function swap(IPoolManagerLite.PoolKey memory, IPoolManagerLite.SwapParams memory p, bytes calldata)
        external
        returns (int256 delta)
    {
        lastLimit = p.sqrtPriceLimitX96;
        lastAmount = p.amountSpecified;
        lastZeroForOne = p.zeroForOne;
        int128 a0 = d0;
        int128 a1 = d1;
        assembly {
            delta := or(shl(128, a0), and(sub(shl(128, 1), 1), a1))
        }
    }

    function sync(address c) external {
        synced = c;
    }

    function settle() external payable returns (uint256) {
        require(synced == address(0), "sync native first");
        paid += msg.value;
        return msg.value;
    }

    function take(address c, address to, uint256 a) external {
        MockToken(c).transfer(to, a);
    }

    function extsload(bytes32 slot) external view returns (bytes32) {
        require(slot == expectSlot, "wrong slot");
        return bytes32(uint256(sqrtP));
    }
}

contract EchoBuybackTest is Test {
    // the real $ECHO pool on Elysium (Montra, Uniswap v4)
    bytes32 constant POOL_ID = 0x365869809adc8c9bc414e4cc9bd296629efdbefee54660b3d2f68797fcf05553;
    address constant ECHO = 0xA36D9618b15EA34e6BD116c820793fa697E13777;
    address constant HOOKS = 0x6b1216A40B65c83e9c9e18a562C446697B8cf8EC;
    uint24 constant FEE = 8388608;
    int24 constant SPACING = 200;
    address constant DEAD = 0x000000000000000000000000000000000000dEaD;

    MockPoolManager pm;
    EchoBuyback bb;

    receive() external payable {} // the operator (this test) receives refunds

    function setUp() public {
        pm = new MockPoolManager();
        vm.etch(ECHO, address(new MockToken()).code);
        MockToken(ECHO).mint(address(pm), 1_000_000 ether);
        bb = new EchoBuyback(address(pm), ECHO, FEE, SPACING, HOOKS, POOL_ID, address(this), 2 ether, 200);
        pm.setSlot(keccak256(abi.encodePacked(POOL_ID, bytes32(uint256(6)))));
        vm.deal(address(this), 10 ether);
    }

    function test_buys_and_burns_everything() public {
        pm.setDelta(-1 ether, 5000 ether);
        uint256 out = bb.buyAndBurn{value: 1 ether}(0);
        assertEq(out, 5000 ether);
        assertEq(MockToken(ECHO).balanceOf(DEAD), 5000 ether);
        assertEq(MockToken(ECHO).balanceOf(address(bb)), 0);
        assertEq(MockToken(ECHO).balanceOf(address(this)), 0);
        assertEq(address(pm).balance, 1 ether);
        assertEq(bb.totalSpent(), 1 ether);
        assertEq(bb.totalBurned(), 5000 ether);
        assertEq(bb.buys(), 1);
        assertTrue(pm.lastZeroForOne());
        assertEq(pm.lastAmount(), -1 ether); // exact input
    }

    function test_price_limit_from_pool_state() public {
        pm.setDelta(-1 ether, 1 ether);
        bb.buyAndBurn{value: 1 ether}(0);
        // 2% max price move -> sqrtPrice may fall ~1%
        assertEq(pm.lastLimit(), uint160((uint256(1 << 96) * 19_800) / 20_000));
    }

    function test_partial_fill_refunds_unused_hype() public {
        pm.setDelta(-0.4 ether, 2000 ether);
        uint256 before = address(this).balance;
        bb.buyAndBurn{value: 1 ether}(0);
        assertEq(address(this).balance, before - 0.4 ether);
        assertEq(address(bb).balance, 0);
        assertEq(bb.totalSpent(), 0.4 ether);
    }

    function test_only_operator() public {
        pm.setDelta(-1 ether, 1 ether);
        address other = address(0xBEEF);
        vm.deal(other, 1 ether);
        vm.prank(other);
        vm.expectRevert(EchoBuyback.NotOperator.selector);
        bb.buyAndBurn{value: 1 ether}(0);
    }

    function test_cap_per_buy() public {
        vm.expectRevert(EchoBuyback.BadAmount.selector);
        bb.buyAndBurn{value: 2 ether + 1}(0);
        vm.expectRevert(EchoBuyback.BadAmount.selector);
        bb.buyAndBurn{value: 0}(0);
    }

    function test_min_out() public {
        pm.setDelta(-1 ether, 100 ether);
        vm.expectRevert(EchoBuyback.Slippage.selector);
        bb.buyAndBurn{value: 1 ether}(101 ether);
    }

    function test_rejects_odd_deltas() public {
        pm.setDelta(1 ether, 100 ether); // pool would owe us HYPE: not a buy
        vm.expectRevert(EchoBuyback.BadDelta.selector);
        bb.buyAndBurn{value: 1 ether}(0);
        pm.setDelta(-1.5 ether, 100 ether); // asks for more than we sent
        vm.expectRevert(EchoBuyback.BadDelta.selector);
        bb.buyAndBurn{value: 1 ether}(0);
    }

    function test_callback_only_from_manager_during_a_buy() public {
        vm.expectRevert(EchoBuyback.NotManager.selector);
        bb.unlockCallback(abi.encode(uint256(1), uint256(0), uint160(1)));
        vm.prank(address(pm));
        vm.expectRevert(EchoBuyback.NotManager.selector);
        bb.unlockCallback(abi.encode(uint256(1), uint256(0), uint160(1)));
    }

    function test_wrong_pool_settings_cant_deploy() public {
        vm.expectRevert(EchoBuyback.BadPool.selector);
        new EchoBuyback(address(pm), ECHO, 3000, SPACING, HOOKS, POOL_ID, address(this), 2 ether, 200);
        vm.expectRevert(EchoBuyback.BadAmount.selector);
        new EchoBuyback(address(pm), ECHO, FEE, SPACING, HOOKS, POOL_ID, address(this), 2 ether, 2500);
    }
}
