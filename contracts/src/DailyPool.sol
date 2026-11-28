// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Owned} from "./Owned.sol";

interface IActiveRegistry {
    function agentCount() external view returns (uint256);
    function isActive(uint256 id) external view returns (bool);
}

/// @title DailyPool
/// @notice Holds the 40% of creator fees meant for agents. Once per day it splits its whole balance
///         equally across every active agent and sends it to the funding wallet, which bridges it
///         Elysium -> HyperEVM -> HyperCore and deposits each agent's share into its vault.
/// @dev If no agent is active, nothing moves and the balance rolls into the next day.
///      Division dust also rolls over.
contract DailyPool is Owned {
    uint256 public constant EPOCH = 1 days;

    IActiveRegistry public immutable registry;
    address public fundingWallet;
    uint256 public maxScan = 5_000;

    mapping(uint256 => bool) public distributed; // epoch => done
    mapping(uint256 => uint256) public totalFunded; // agentId => lifetime HYPE from the pool

    event Received(address indexed from, uint256 amount);
    event AgentFunded(uint256 indexed epoch, uint256 indexed agentId, uint256 amount);
    event Distributed(uint256 indexed epoch, uint256 amount, uint256 activeAgents, uint256 perAgent);
    event FundingWalletSet(address wallet);
    event MaxScanSet(uint256 maxScan);

    error AlreadyDistributed();
    error TooManyAgents();

    constructor(address _owner, address _operator, address _registry, address _fundingWallet)
        Owned(_owner, _operator)
    {
        if (_registry == address(0) || _fundingWallet == address(0)) revert ZeroAddress();
        registry = IActiveRegistry(_registry);
        fundingWallet = _fundingWallet;
    }

    receive() external payable {
        emit Received(msg.sender, msg.value);
    }

    function currentEpoch() public view returns (uint256) {
        return block.timestamp / EPOCH;
    }

    /// @notice Run today's distribution. Callable once per epoch (UTC day).
    function distribute() external onlyOperator whenNotPaused nonReentrant {
        uint256 epoch = currentEpoch();
        if (distributed[epoch]) revert AlreadyDistributed();
        distributed[epoch] = true;

        uint256 n = registry.agentCount();
        if (n > maxScan) revert TooManyAgents();

        uint256[] memory ids = new uint256[](n);
        uint256 k;
        for (uint256 i = 1; i <= n; ++i) {
            if (registry.isActive(i)) ids[k++] = i;
        }

        uint256 bal = address(this).balance;
        if (k == 0 || bal < k) {
            emit Distributed(epoch, 0, k, 0);
            return;
        }

        uint256 per = bal / k;
        uint256 total = per * k;
        for (uint256 j; j < k; ++j) {
            totalFunded[ids[j]] += per;
            emit AgentFunded(epoch, ids[j], per);
        }
        emit Distributed(epoch, total, k, per);
        _send(fundingWallet, total);
    }

    /// @notice Preview: how many agents would be paid and how much each, if run now.
    function preview() external view returns (uint256 activeAgents, uint256 perAgent) {
        uint256 n = registry.agentCount();
        for (uint256 i = 1; i <= n; ++i) {
            if (registry.isActive(i)) ++activeAgents;
        }
        if (activeAgents > 0) perAgent = address(this).balance / activeAgents;
    }

    function setFundingWallet(address wallet) external onlyOwner {
        if (wallet == address(0)) revert ZeroAddress();
        fundingWallet = wallet;
        emit FundingWalletSet(wallet);
    }

    function setMaxScan(uint256 m) external onlyOwner {
        maxScan = m;
        emit MaxScanSet(m);
    }
}
