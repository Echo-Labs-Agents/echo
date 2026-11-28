// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @notice Minimal owner + operator roles, pause switch, reentrancy lock and native-HYPE send helper.
/// owner    = the dev wallet. Sets config, can pause.
/// operator = the Echo keeper (off-chain engine). Reports activity, runs the daily pool, settles profit.
abstract contract Owned {
    address public owner;
    address public operator;
    bool public paused;
    uint256 private _lock = 1;

    event OwnerSet(address indexed owner);
    event OperatorSet(address indexed operator);
    event PausedSet(bool paused);

    error NotOwner();
    error NotOperator();
    error IsPaused();
    error Reentrant();
    error ZeroAddress();
    error SendFailed();

    constructor(address _owner, address _operator) {
        if (_owner == address(0)) revert ZeroAddress();
        owner = _owner;
        operator = _operator;
        emit OwnerSet(_owner);
        emit OperatorSet(_operator);
    }

    modifier onlyOwner() {
        if (msg.sender != owner) revert NotOwner();
        _;
    }

    modifier onlyOperator() {
        if (msg.sender != operator && msg.sender != owner) revert NotOperator();
        _;
    }

    modifier whenNotPaused() {
        if (paused) revert IsPaused();
        _;
    }

    modifier nonReentrant() {
        if (_lock != 1) revert Reentrant();
        _lock = 2;
        _;
        _lock = 1;
    }

    function setOwner(address newOwner) external onlyOwner {
        if (newOwner == address(0)) revert ZeroAddress();
        owner = newOwner;
        emit OwnerSet(newOwner);
    }

    function setOperator(address newOperator) external onlyOwner {
        operator = newOperator;
        emit OperatorSet(newOperator);
    }

    function setPaused(bool p) external onlyOwner {
        paused = p;
        emit PausedSet(p);
    }

    function _send(address to, uint256 amount) internal {
        if (amount == 0) return;
        if (to == address(0)) revert ZeroAddress();
        (bool ok,) = to.call{value: amount}("");
        if (!ok) revert SendFailed();
    }
}
