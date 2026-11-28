// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Owned} from "./Owned.sol";

/// @title FeeRouter
/// @notice Takes $ECHO creator fees (native HYPE) and splits them:
///         40% -> DailyPool (funds active agents), 60% -> dev wallet (treasury + development).
/// @dev Either point Montra's creator-fee recipient here (if Montra allows a contract recipient),
///      or have the dev wallet send each fee claim here. receive() only accepts and logs, so it
///      works even with a 2300-gas transfer; anyone can call route() to push the split out.
contract FeeRouter is Owned {
    uint256 public constant BPS = 10_000;

    uint256 public poolBps = 4_000;
    address public pool;
    address public devWallet;

    event FeesReceived(address indexed from, uint256 amount);
    event Routed(uint256 total, uint256 toPool, uint256 toDev);
    event ConfigSet(address pool, address devWallet, uint256 poolBps);

    error BadBps();

    constructor(address _owner, address _pool, address _devWallet) Owned(_owner, address(0)) {
        if (_pool == address(0) || _devWallet == address(0)) revert ZeroAddress();
        pool = _pool;
        devWallet = _devWallet;
        emit ConfigSet(_pool, _devWallet, poolBps);
    }

    receive() external payable {
        emit FeesReceived(msg.sender, msg.value);
    }

    /// @notice Push everything held here out: poolBps to the pool, the rest to the dev wallet.
    function route() external nonReentrant whenNotPaused {
        uint256 total = address(this).balance;
        uint256 toPool = (total * poolBps) / BPS;
        uint256 toDev = total - toPool;
        emit Routed(total, toPool, toDev);
        _send(pool, toPool);
        _send(devWallet, toDev);
    }

    function setConfig(address _pool, address _devWallet, uint256 _poolBps) external onlyOwner {
        if (_pool == address(0) || _devWallet == address(0)) revert ZeroAddress();
        if (_poolBps > BPS) revert BadBps();
        pool = _pool;
        devWallet = _devWallet;
        poolBps = _poolBps;
        emit ConfigSet(_pool, _devWallet, _poolBps);
    }
}
