// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Test} from "forge-std/Test.sol";
import {AgentRegistryV2} from "../src/AgentRegistryV2.sol";
import {AgentArt} from "../src/AgentArt.sol";
import {Owned} from "../src/Owned.sol";
import {DailyPool} from "../src/DailyPool.sol";
import {ProfitSplitter} from "../src/ProfitSplitter.sol";

/// Exposes the raw metadata JSON so tests can parse it.
contract RegistryHarness is AgentRegistryV2 {
    constructor(address o, address k, address f, uint256 fee, address r, uint96 bps)
        AgentRegistryV2(o, k, f, fee, r, bps)
    {}

    function json(uint256 id) external view returns (string memory) {
        return _json(id);
    }

    function b64(bytes memory data) external pure returns (string memory) {
        return _base64(data);
    }

    function xml(string memory n) external pure returns (string memory) {
        return _xmlEscape(n);
    }

    function svg(uint256 id) external view returns (string memory) {
        return _svgOf(id);
    }
}

contract GoodReceiver {
    function onERC721Received(address, address, uint256, bytes calldata) external pure returns (bytes4) {
        return this.onERC721Received.selector;
    }
}

contract NotAReceiver {}

contract AgentRegistryV2Test is Test {
    event Locked(uint256 tokenId);
    event BatchMetadataUpdate(uint256 _fromTokenId, uint256 _toTokenId);

    RegistryHarness reg;
    DailyPool pool;
    ProfitSplitter splitter;

    address dev = makeAddr("dev");
    address keeper = makeAddr("keeper");
    address funding = makeAddr("funding");
    address buyback = makeAddr("buyback");
    address alice = makeAddr("alice");
    address bob = makeAddr("bob");
    address carol = makeAddr("carol");
    address leaderA = makeAddr("leaderA");
    address leaderB = makeAddr("leaderB");
    address vaultA = makeAddr("vaultA");

    uint256 constant FEE = 0.5 ether;

    function setUp() public {
        vm.warp(1_780_000_000);
        reg = new RegistryHarness(dev, keeper, dev, FEE, buyback, 500);
        address artV1 = address(new AgentArt());
        vm.prank(dev);
        reg.setArt(artV1);
        pool = new DailyPool(dev, keeper, address(reg), funding);
        splitter = new ProfitSplitter(dev, keeper, address(reg), buyback, dev);
        vm.deal(alice, 100 ether);
        vm.deal(bob, 100 ether);
        vm.deal(keeper, 1_000 ether);
    }

    // ---------------------------------------------------------------- helpers

    function _leaders1() internal view returns (address[] memory l) {
        l = new address[](1);
        l[0] = leaderA;
    }

    function _leaders2() internal view returns (address[] memory l) {
        l = new address[](2);
        l[0] = leaderA;
        l[1] = leaderB;
    }

    function _seal() internal {
        uint256 n = reg.agentCount();
        vm.prank(dev);
        reg.sealImports(n);
    }

    /// Deploys, then has the keeper unlock it (as it does for a pool agent or an empty own-funds one).
    function _deploy(address who) internal returns (uint256 id) {
        id = _deployLocked(who);
        vm.prank(keeper);
        reg.setTransferLock(id, false);
    }

    function _deployLocked(address who) internal returns (uint256 id) {
        vm.prank(who);
        id = reg.deploy{value: FEE}("ORACLE-01", _leaders1(), AgentRegistryV2.Risk.Balanced);
    }

    function _snap(AgentRegistryV2.Status st, AgentRegistryV2.Risk r, uint64 created, uint64 active, address vault,
        string memory n, address[] memory l) internal pure returns (AgentRegistryV2.Snapshot memory) {
        return AgentRegistryV2.Snapshot(st, r, created, active, vault, n, l);
    }

    /// Raw bytes as a string, even when they aren't valid UTF-8 (the compiler refuses that for literals).
    function _raw(bytes memory b) internal pure returns (string memory) {
        return string(b);
    }

    function _live(uint256 id) internal {
        vm.prank(keeper);
        reg.activate(id, vaultA);
    }

    // ---------------------------------------------------------------- deploy + ERC-721 basics

    function test_deploys_are_closed_until_imports_are_sealed() public {
        vm.prank(alice);
        vm.expectRevert(AgentRegistryV2.ImportsOpen.selector);
        reg.deploy{value: FEE}("X", _leaders1(), AgentRegistryV2.Risk.Balanced);
    }

    function test_deploy_mints_the_agent_token_to_the_deployer() public {
        _seal();
        uint256 devBefore = dev.balance;
        uint256 id = _deploy(alice);
        assertEq(id, 1);
        assertEq(reg.ownerOf(1), alice);
        assertEq(reg.balanceOf(alice), 1);
        assertEq(reg.deployerOf(1), alice);
        assertEq(reg.creatorOf(1), alice);
        assertEq(reg.getAgent(1).deployer, alice);
        assertEq(dev.balance - devBefore, FEE);
        assertEq(uint8(reg.getAgent(1).status), uint8(AgentRegistryV2.Status.Pending));
    }

    function test_deploy_checks_fee_name_and_leaders() public {
        _seal();
        vm.startPrank(alice);
        vm.expectRevert(AgentRegistryV2.BadFee.selector);
        reg.deploy{value: 1}("X", _leaders1(), AgentRegistryV2.Risk.Balanced);
        vm.expectRevert(AgentRegistryV2.BadName.selector);
        reg.deploy{value: FEE}("", _leaders1(), AgentRegistryV2.Risk.Balanced);
        vm.expectRevert(AgentRegistryV2.BadName.selector);
        reg.deploy{value: FEE}("012345678901234567890123456789012", _leaders1(), AgentRegistryV2.Risk.Balanced);
        address[] memory dup = new address[](2);
        dup[0] = leaderA;
        dup[1] = leaderA;
        vm.expectRevert(AgentRegistryV2.BadLeaders.selector);
        reg.deploy{value: FEE}("X", dup, AgentRegistryV2.Risk.Balanced);
        vm.stopPrank();
    }

    function test_ownerOf_unknown_token_reverts() public {
        vm.expectRevert(AgentRegistryV2.NoAgent.selector);
        reg.ownerOf(7);
        assertEq(reg.deployerOf(7), address(0)); // v1 behaviour: zero for unknown agents
    }

    // ---------------------------------------------------------------- control follows the token

    function test_holder_controls_the_agent_and_control_moves_with_the_token() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(alice);
        reg.transferFrom(alice, bob, id);

        assertEq(reg.ownerOf(id), bob);
        assertEq(reg.balanceOf(alice), 0);
        assertEq(reg.balanceOf(bob), 1);
        assertEq(reg.deployerOf(id), bob);
        assertEq(reg.getAgent(id).deployer, bob);
        assertEq(reg.creatorOf(id), alice); // the creator is history, not control

        vm.prank(alice);
        vm.expectRevert(AgentRegistryV2.NotDeployer.selector);
        reg.setLeaders(id, _leaders2());
        vm.prank(alice);
        vm.expectRevert(AgentRegistryV2.NotDeployer.selector);
        reg.retire(id);

        vm.prank(bob);
        reg.setLeaders(id, _leaders2());
        assertEq(reg.getAgent(id).leaders.length, 2);
        vm.prank(bob);
        reg.retire(id);
        assertEq(uint8(reg.getAgent(id).status), uint8(AgentRegistryV2.Status.Retired));
    }

    function test_an_approved_marketplace_can_move_the_token_but_never_control_the_agent() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(alice);
        reg.setApprovalForAll(carol, true);
        vm.prank(carol);
        vm.expectRevert(AgentRegistryV2.NotDeployer.selector);
        reg.setLeaders(id, _leaders2());
        vm.prank(carol);
        vm.expectRevert(AgentRegistryV2.NotDeployer.selector);
        reg.retire(id);
        vm.prank(carol);
        reg.transferFrom(alice, bob, id);
        assertEq(reg.ownerOf(id), bob);
    }

    function test_single_approval_works_once_and_is_cleared_by_the_transfer() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(alice);
        reg.approve(carol, id);
        assertEq(reg.getApproved(id), carol);
        vm.prank(carol);
        reg.transferFrom(alice, bob, id);
        assertEq(reg.getApproved(id), address(0));
        vm.prank(carol);
        vm.expectRevert(AgentRegistryV2.NotAuthorized.selector);
        reg.transferFrom(bob, carol, id);
    }

    function test_strangers_cannot_move_or_approve() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(carol);
        vm.expectRevert(AgentRegistryV2.NotAuthorized.selector);
        reg.transferFrom(alice, carol, id);
        vm.prank(carol);
        vm.expectRevert(AgentRegistryV2.NotAuthorized.selector);
        reg.approve(carol, id);
        vm.prank(alice);
        vm.expectRevert(AgentRegistryV2.WrongFrom.selector);
        reg.transferFrom(bob, carol, id);
        vm.prank(alice);
        vm.expectRevert(Owned.ZeroAddress.selector);
        reg.transferFrom(alice, address(0), id);
    }

    function test_safe_transfer_checks_contract_recipients() public {
        _seal();
        uint256 id = _deploy(alice);
        NotAReceiver bad = new NotAReceiver();
        vm.prank(alice);
        vm.expectRevert();
        reg.safeTransferFrom(alice, address(bad), id);
        GoodReceiver good = new GoodReceiver();
        vm.prank(alice);
        reg.safeTransferFrom(alice, address(good), id);
        assertEq(reg.ownerOf(id), address(good));
    }

    // ---------------------------------------------------------------- own-funds lock

    function test_a_locked_agent_cannot_change_hands() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.expectEmit(true, true, true, true);
        emit Locked(id);
        vm.prank(keeper);
        reg.setTransferLock(id, true);
        assertTrue(reg.locked(id));

        vm.prank(alice);
        vm.expectRevert(AgentRegistryV2.TokenLocked.selector);
        reg.transferFrom(alice, bob, id);
        vm.prank(alice);
        reg.setApprovalForAll(carol, true);
        vm.prank(carol);
        vm.expectRevert(AgentRegistryV2.TokenLocked.selector);
        reg.transferFrom(alice, bob, id);

        vm.prank(keeper);
        reg.setTransferLock(id, false);
        assertFalse(reg.locked(id));
        vm.prank(alice);
        reg.transferFrom(alice, bob, id);
        assertEq(reg.ownerOf(id), bob);
    }

    function test_only_the_keeper_or_owner_sets_locks() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(alice);
        vm.expectRevert(Owned.NotOperator.selector);
        reg.setTransferLock(id, false);
        vm.prank(dev);
        reg.setTransferLock(id, true);
        assertTrue(reg.transferLocked(id));
        vm.prank(keeper);
        vm.expectRevert(AgentRegistryV2.NoAgent.selector);
        reg.setTransferLock(99, true);
    }

    function test_pause_freezes_transfers() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(dev);
        reg.setPaused(true);
        assertFalse(reg.locked(id)); // a global, temporary pause isn't reported per token (no ERC-5192 events)
        vm.prank(alice);
        vm.expectRevert(Owned.IsPaused.selector);
        reg.transferFrom(alice, bob, id);
    }

    function test_new_tokens_are_minted_locked_until_the_keeper_unlocks_them() public {
        _seal();
        vm.expectEmit(true, true, true, true);
        emit Locked(1);
        uint256 id = _deployLocked(alice);
        assertTrue(reg.locked(id));
        assertTrue(reg.transferLocked(id));
        vm.prank(alice);
        vm.expectRevert(AgentRegistryV2.TokenLocked.selector);
        reg.transferFrom(alice, bob, id);
        assertEq(vm.parseJsonString(reg.json(id), ".attributes[5].value"), "No (locked)");
    }

    function test_retired_agents_can_never_change_hands() public {
        _seal();
        uint256 id = _deploy(alice);
        assertFalse(reg.locked(id));
        vm.expectEmit(true, true, true, true);
        emit Locked(id);
        vm.prank(alice);
        reg.retire(id);
        assertTrue(reg.locked(id));
        vm.prank(alice);
        vm.expectRevert(AgentRegistryV2.TokenLocked.selector);
        reg.transferFrom(alice, bob, id);
        vm.prank(keeper);
        vm.expectRevert(AgentRegistryV2.BadStatus.selector);
        reg.setTransferLock(id, false);
        assertEq(vm.parseJsonString(reg.json(id), ".attributes[5].value"), "No (retired)");

        // retired by the keeper (setStatus) locks it too
        uint256 id2 = _deploy(bob);
        _live(id2);
        vm.prank(keeper);
        reg.setStatus(id2, AgentRegistryV2.Status.Retired);
        assertTrue(reg.locked(id2));
    }

    function test_getApproved_reverts_for_unknown_tokens() public {
        vm.expectRevert(AgentRegistryV2.NoAgent.selector);
        reg.getApproved(1);
    }

    function test_changing_caps_refreshes_every_tokens_metadata() public {
        _seal();
        _deploy(alice);
        _deploy(bob);
        vm.expectEmit(true, true, true, true);
        emit BatchMetadataUpdate(1, 2);
        vm.prank(dev);
        reg.setCaps(AgentRegistryV2.Risk.Balanced, AgentRegistryV2.Caps(4, 900, 500));
        assertEq(vm.parseJsonUint(reg.json(1), ".attributes[2].value"), 4);
    }

    // ---------------------------------------------------------------- migration

    function test_import_keeps_ids_holders_and_state_then_seals() public {
        vm.startPrank(dev);
        reg.importAgent(1, alice, _snap(AgentRegistryV2.Status.Live, AgentRegistryV2.Risk.Conservative,
            uint64(block.timestamp - 3 days), uint64(block.timestamp - 1 hours), vaultA, "mew", _leaders2()));
        reg.importAgent(2, bob, _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Degen,
            uint64(block.timestamp - 1 days), 0, address(0), "riskrider", _leaders1()));
        vm.expectRevert(AgentRegistryV2.CountMismatch.selector); // v1 had 3: one is missing
        reg.sealImports(3);
        reg.sealImports(2);
        vm.stopPrank();
        assertTrue(reg.locked(1) && reg.locked(2)); // imported tokens start locked too

        assertEq(reg.agentCount(), 2);
        assertEq(reg.ownerOf(1), alice);
        assertEq(reg.ownerOf(2), bob);
        AgentRegistryV2.Agent memory a = reg.getAgent(1);
        assertEq(a.name, "mew");
        assertEq(a.vault, vaultA);
        assertEq(a.leaders.length, 2);
        assertEq(uint8(a.status), uint8(AgentRegistryV2.Status.Live));
        assertTrue(reg.isActive(1));

        uint256 id = _deploy(bob);
        assertEq(id, 3); // new agents continue after the imported ids
    }

    function test_import_rules() public {
        vm.startPrank(dev);
        vm.expectRevert(AgentRegistryV2.BadImport.selector); // must start at 1
        reg.importAgent(2, alice, _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Balanced, 1, 0, address(0), "x", _leaders1()));
        vm.expectRevert(AgentRegistryV2.BadImport.selector); // a live agent needs its vault
        reg.importAgent(1, alice, _snap(AgentRegistryV2.Status.Live, AgentRegistryV2.Risk.Balanced, 1, 1, address(0), "x", _leaders1()));
        vm.expectRevert(AgentRegistryV2.BadImport.selector);
        reg.importAgent(1, address(0), _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Balanced, 1, 0, address(0), "x", _leaders1()));
        vm.expectRevert(AgentRegistryV2.BadTime.selector);
        reg.importAgent(1, alice, _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Balanced, uint64(block.timestamp + 1), 0, address(0), "x", _leaders1()));
        reg.sealImports(0);
        vm.expectRevert(AgentRegistryV2.ImportsClosed.selector);
        reg.importAgent(1, alice, _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Balanced, 1, 0, address(0), "x", _leaders1()));
        vm.expectRevert(AgentRegistryV2.ImportsClosed.selector);
        reg.sealImports(0);
        vm.stopPrank();

        vm.prank(alice);
        vm.expectRevert(Owned.NotOwner.selector);
        reg.importAgent(1, alice, _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Balanced, 1, 0, address(0), "x", _leaders1()));
    }

    // ---------------------------------------------------------------- keeper paths (same as v1)

    function test_keeper_activation_status_and_activity() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(alice);
        vm.expectRevert(Owned.NotOperator.selector);
        reg.activate(id, vaultA);
        _live(id);
        assertTrue(reg.isActive(id));
        vm.warp(block.timestamp + 12 hours + 1);
        assertFalse(reg.isActive(id));
        uint256[] memory ids = new uint256[](1);
        uint64[] memory ts = new uint64[](1);
        ids[0] = id;
        ts[0] = uint64(block.timestamp);
        vm.prank(keeper);
        reg.recordActivity(ids, ts);
        assertTrue(reg.isActive(id));
        vm.prank(keeper);
        reg.setStatus(id, AgentRegistryV2.Status.Stopped);
        assertFalse(reg.isActive(id));
        vm.prank(alice);
        reg.retire(id);
        vm.prank(keeper);
        vm.expectRevert(AgentRegistryV2.BadStatus.selector);
        reg.setStatus(id, AgentRegistryV2.Status.Live);
    }

    // ---------------------------------------------------------------- pool + profit split against v2

    function test_profit_share_goes_to_whoever_holds_the_agent_at_settlement() public {
        _seal();
        uint256 id = _deploy(alice);
        _live(id);
        uint256 profit = 10 ether;
        uint256 out = splitter.outAmount(profit);

        vm.prank(keeper);
        splitter.settle{value: out}(id, profit); // alice holds it: alice is credited
        vm.prank(alice);
        reg.transferFrom(alice, bob, id);
        vm.prank(keeper);
        splitter.settle{value: out}(id, profit); // bob holds it now

        vm.warp(block.timestamp + 7 days + 1);
        (uint256 aliceUnlocked,) = splitter.pending(alice);
        (uint256 bobUnlocked,) = splitter.pending(bob);
        assertEq(aliceUnlocked, 2 ether); // 20% of the profit settled while she held it stays hers
        assertEq(bobUnlocked, 2 ether);
        uint256 before = alice.balance;
        vm.prank(alice);
        splitter.claim(10);
        assertEq(alice.balance - before, 2 ether);
    }

    function test_daily_pool_pays_active_agents_on_v2() public {
        _seal();
        uint256 a = _deploy(alice);
        uint256 b = _deploy(bob);
        _live(a);
        _live(b);
        vm.deal(address(pool), 10 ether);
        uint256 before = funding.balance;
        vm.prank(keeper);
        pool.distribute();
        assertEq(funding.balance - before, 10 ether);
    }

    // ---------------------------------------------------------------- royalties + interfaces

    function test_royalty_is_5_percent_to_the_buyback_wallet_and_capped() public {
        (address to, uint256 amt) = reg.royaltyInfo(1, 2 ether);
        assertEq(to, buyback);
        assertEq(amt, 0.1 ether);
        vm.prank(dev);
        vm.expectRevert(AgentRegistryV2.BadRoyalty.selector);
        reg.setRoyalty(buyback, 1_001);
        vm.prank(alice);
        vm.expectRevert(Owned.NotOwner.selector);
        reg.setRoyalty(alice, 100);
    }

    function test_supports_the_right_interfaces() public view {
        assertTrue(reg.supportsInterface(0x01ffc9a7));
        assertTrue(reg.supportsInterface(0x80ac58cd));
        assertTrue(reg.supportsInterface(0x5b5e139f));
        assertTrue(reg.supportsInterface(0x2a55205a));
        assertTrue(reg.supportsInterface(0xb45a3c0e));
        assertTrue(reg.supportsInterface(0x49064906));
        assertFalse(reg.supportsInterface(0xffffffff));
    }

    // ---------------------------------------------------------------- on-chain metadata

    function test_metadata_is_valid_json_with_the_agents_traits() public {
        _seal();
        uint256 id = _deploy(alice);
        _live(id);
        string memory j = reg.json(id);
        assertEq(vm.parseJsonString(j, ".name"), "ORACLE-01 #1");
        assertEq(vm.parseJsonString(j, ".external_url"), "https://echolabs.app/agent/1");
        assertEq(vm.parseJsonString(j, ".attributes[0].value"), "Live");
        assertEq(vm.parseJsonString(j, ".attributes[1].value"), "Balanced");
        assertEq(vm.parseJsonUint(j, ".attributes[2].value"), 5);
        assertEq(vm.parseJsonString(j, ".attributes[5].value"), "Yes");
        // tokenURI is exactly the base64 of that JSON
        assertEq(reg.tokenURI(id), string.concat("data:application/json;base64,", vm.toBase64(bytes(j))));
    }

    function test_hostile_names_cannot_break_the_json_or_the_svg() public {
        _seal();
        string memory evil = 'a"},"x":"<script>&\\';
        vm.prank(alice);
        uint256 id = reg.deploy{value: FEE}(evil, _leaders1(), AgentRegistryV2.Risk.Degen);
        string memory j = reg.json(id);
        // the JSON parses and shows the name exactly as typed: the quote didn't end the string
        assertEq(vm.parseJsonString(j, ".name"), string.concat(evil, " #1"));
        assertEq(vm.parseJsonString(j, ".external_url"), "https://echolabs.app/agent/1");
        // in the SVG it's inert text
        assertEq(reg.xml(evil), "a&quot;},&quot;x&quot;:&quot;&lt;script&gt;&amp;\\");
    }

    function test_new_names_must_be_printable_ascii() public {
        _seal();
        vm.startPrank(alice);
        vm.expectRevert(AgentRegistryV2.BadName.selector);
        reg.deploy{value: FEE}(unicode"m\u00e9w", _leaders1(), AgentRegistryV2.Risk.Degen);
        vm.expectRevert(AgentRegistryV2.BadName.selector);
        reg.deploy{value: FEE}(_raw(hex"e280ae6576696c"), _leaders1(), AgentRegistryV2.Risk.Degen); // right-to-left trick
        vm.expectRevert(AgentRegistryV2.BadName.selector);
        reg.deploy{value: FEE}("tab\there", _leaders1(), AgentRegistryV2.Risk.Degen);
        vm.stopPrank();
    }

    function test_imported_non_ascii_or_broken_names_still_give_valid_metadata() public {
        vm.startPrank(dev);
        reg.importAgent(1, alice, _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Balanced,
            1, 0, address(0), unicode"c\u00e9t", _leaders1()));
        reg.importAgent(2, alice, _snap(AgentRegistryV2.Status.Pending, AgentRegistryV2.Risk.Balanced,
            1, 0, address(0), _raw(hex"61ff62"), _leaders1())); // not valid UTF-8
        reg.sealImports(2);
        vm.stopPrank();
        assertEq(reg.getAgent(1).name, unicode"c\u00e9t"); // stored as it was on v1
        assertEq(vm.parseJsonString(reg.json(1), ".name"), "c??t #1");
        assertEq(vm.parseJsonString(reg.json(2), ".name"), "a?b #2");
    }

    function test_base64_matches_the_reference_encoder(bytes memory data) public view {
        vm.assume(data.length < 400);
        assertEq(reg.b64(data), vm.toBase64(data));
    }

    // ---------------------------------------------------------------- the art: the agent's face from the site

    function _has(string memory s, string memory sub) internal pure returns (bool) {
        return vm.indexOf(s, sub) != type(uint256).max;
    }

    function test_art_is_the_agents_face_from_the_site() public {
        _seal();
        uint256 id = _deploy(alice); // id 1 -> the site's face 1
        _live(id);
        string memory s = reg.svg(id);
        assertTrue(_has(s, unicode" /#\\ "), "top");
        assertTrue(_has(s, unicode"[^ ^]"), "eyes");
        assertTrue(_has(s, unicode"[- -]"), "blink frame");
        assertTrue(_has(s, unicode" /_\\ "), "mouth");
        assertTrue(_has(s, "<animate"), "blinks");
        assertTrue(_has(s, unicode">● LIVE<"), "status");
        assertTrue(_has(s, ">ORACLE-01<"), "name");
        assertTrue(_has(s, ">AGENT #1<"), "number");
        assertTrue(_has(s, unicode">BALANCED · 5x MAX<"), "risk chip");
        assertTrue(_has(s, ">TRADEABLE<"), "tradeable chip");
        assertTrue(_has(s, "echolabs.app/agent/1"), "link");
        // the image in the metadata is exactly this SVG
        assertTrue(_has(reg.json(id), string.concat("data:image/svg+xml;base64,", vm.toBase64(bytes(s)))));
    }

    function test_art_escapes_face_characters_and_follows_the_agent() public {
        _seal();
        _deploy(alice);
        _deploy(alice);
        uint256 id = _deploy(alice); // id 3 -> face 3, drawn with < and >
        string memory s = reg.svg(id);
        assertTrue(_has(s, unicode" &lt;|&gt; "), "top escaped");
        assertTrue(_has(s, unicode"&lt;* *&gt;"), "eyes escaped");
        assertFalse(_has(s, "<|>"), "no raw angle brackets");
        assertTrue(_has(s, ">SETTING UP<"), "pending");

        _live(id);
        vm.prank(keeper);
        reg.setTransferLock(id, true);
        assertTrue(_has(reg.svg(id), ">LOCKED<"), "locked");

        vm.prank(keeper);
        reg.setStatus(id, AgentRegistryV2.Status.Stopped);
        assertTrue(_has(reg.svg(id), unicode">■ STOPPED<"), "stopped");

        vm.prank(alice);
        reg.retire(id);
        s = reg.svg(id);
        assertTrue(_has(s, ">RETIRED<"), "retired");
        assertTrue(_has(s, ">NOT TRADEABLE<"), "retired can't trade");
    }

    function test_art_faces_cycle_like_the_site_and_long_names_shrink() public {
        _seal();
        vm.startPrank(alice);
        for (uint256 i; i < 8; ++i) {
            reg.deploy{value: FEE}("X", _leaders1(), AgentRegistryV2.Risk.Degen);
        }
        uint256 id = reg.deploy{value: FEE}("abcdefghijklmnopqrstuvwxyz012345", _leaders1(), AgentRegistryV2.Risk.Conservative);
        vm.stopPrank();
        // agent 9 has the same face as agent 1 (id % 8), like Echo.avatar on the site
        assertTrue(_has(reg.svg(id), unicode"[^ ^]"));
        assertTrue(_has(reg.svg(7), unicode"(e e)"));
        assertTrue(_has(reg.svg(8), unicode"(o o)"));
        assertTrue(_has(reg.svg(id), 'font-size="32"'), "32 characters fit");
        assertTrue(_has(reg.svg(id), unicode">CONSERVATIVE · 2x MAX<"));
        assertTrue(_has(reg.svg(1), unicode">DEGEN · 10x MAX<"));
    }

    function test_only_the_owner_sets_the_art_and_every_token_refreshes() public {
        _seal();
        _deploy(alice);
        vm.prank(alice);
        vm.expectRevert(Owned.NotOwner.selector);
        reg.setArt(alice);
        address next = address(new AgentArt());
        vm.expectEmit(address(reg));
        emit BatchMetadataUpdate(1, 1);
        vm.prank(dev);
        reg.setArt(next);
        assertEq(reg.art(), next);
        // with no art set the metadata still works, just without an image
        vm.prank(dev);
        reg.setArt(address(0));
        assertEq(vm.parseJsonString(reg.json(1), ".image"), "data:image/svg+xml;base64,");
    }

    /// Writes a few cards to contracts/nft-preview/ (gitignored) so the art can be checked by eye.
    function test_write_art_previews() public {
        _seal();
        string[8] memory names =
            ["mew", "riskrider", "cat01", "slow trad3r", "kite", "night-shift-ops", "0xDEADBEEF", "a name that is thirty chars!!"];
        vm.createDir("nft-preview", true);
        for (uint256 i; i < 8; ++i) {
            vm.prank(alice);
            uint256 id = reg.deploy{value: FEE}(names[i], _leaders1(), AgentRegistryV2.Risk(i % 3));
            if (i != 3) _live(id);
            if (i % 2 == 0) {
                vm.prank(keeper);
                reg.setTransferLock(id, false);
            }
            if (i == 2) {
                vm.prank(keeper);
                reg.setStatus(id, AgentRegistryV2.Status.Stopped);
            }
            if (i == 5) {
                vm.prank(alice);
                reg.retire(id);
            }
            vm.writeFile(string.concat("nft-preview/agent-", vm.toString(id), ".svg"), reg.svg(id));
        }
    }

    function test_locked_shows_in_traits() public {
        _seal();
        uint256 id = _deploy(alice);
        vm.prank(keeper);
        reg.setTransferLock(id, true);
        assertEq(vm.parseJsonString(reg.json(id), ".attributes[5].value"), "No (locked)");
    }

    // ---------------------------------------------------------------- fuzz: balances stay consistent

    function test_transfers_keep_balances_consistent(uint8 hops) public {
        _seal();
        uint256 id = _deploy(alice);
        address[3] memory who = [alice, bob, carol];
        address cur = alice;
        for (uint256 i; i < hops % 12; ++i) {
            address next = who[(i + 1) % 3];
            vm.prank(cur);
            reg.transferFrom(cur, next, id);
            cur = next;
        }
        assertEq(reg.ownerOf(id), cur);
        assertEq(reg.balanceOf(alice) + reg.balanceOf(bob) + reg.balanceOf(carol), 1);
        assertEq(reg.balanceOf(cur), 1);
    }
}
