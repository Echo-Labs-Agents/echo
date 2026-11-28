// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Owned} from "./Owned.sol";

interface IDeployerRegistry {
    function deployerOf(uint256 id) external view returns (address);
}

/// @title ProfitSplitter
/// @notice Splits an agent's new profit on treasury money (above its high-water mark):
///           40% stays in the agent's vault (never leaves HyperCore)
///           20% to the deployer (claimable after claimDelay)
///           30% to $ECHO buybacks
///           10% to the dev wallet
///         The keeper withdraws only the 60% that leaves the vault, converts it to HYPE, bridges it
///         here and calls settle() with the full profit figure.
///         It also passes on Hyperliquid's 10% leader cut from depositors' profits, 100% to the deployer.
contract ProfitSplitter is Owned {
    uint256 public constant BPS = 10_000;
    uint256 public constant RETAINED_BPS = 4_000;
    uint256 public constant DEPLOYER_BPS = 2_000;
    uint256 public constant BUYBACK_BPS = 3_000;
    uint256 public constant DEV_BPS = 1_000;
    uint256 public constant OUT_BPS = DEPLOYER_BPS + BUYBACK_BPS + DEV_BPS; // 6_000

    struct Credit {
        uint128 amount;
        uint64 unlockAt;
    }

    IDeployerRegistry public immutable registry;
    address public buybackWallet;
    address public devWallet;
    uint64 public claimDelay = 7 days;

    mapping(address => Credit[]) internal _credits;
    mapping(address => uint256) public claimCursor;
    mapping(uint256 => uint256) public profitSettled; // agentId => lifetime profit reported

    event ProfitSettled(
        uint256 indexed agentId,
        uint256 profit,
        uint256 retainedInAgent,
        uint256 toDeployer,
        uint256 toBuyback,
        uint256 toDev
    );
    event LeaderCutPaid(uint256 indexed agentId, address indexed deployer, uint256 amount);
    event Credited(address indexed deployer, uint256 amount, uint64 unlockAt);
    event Claimed(address indexed deployer, uint256 amount);
    event WalletsSet(address buybackWallet, address devWallet);
    event ClaimDelaySet(uint64 delay);

    error BadAmount();
    error NoAgent();
    error NothingToClaim();
    error BadDelay();

    constructor(address _owner, address _operator, address _registry, address _buybackWallet, address _devWallet)
        Owned(_owner, _operator)
    {
        if (_registry == address(0) || _buybackWallet == address(0) || _devWallet == address(0)) {
            revert ZeroAddress();
        }
        registry = IDeployerRegistry(_registry);
        buybackWallet = _buybackWallet;
        devWallet = _devWallet;
    }

    /// @notice What the keeper must send for a given profit figure.
    function outAmount(uint256 profit) public pure returns (uint256) {
        return (profit * OUT_BPS) / BPS;
    }

    /// @param profit The agent's full new profit, in HYPE wei. msg.value must be outAmount(profit).
    function settle(uint256 agentId, uint256 profit) external payable onlyOperator whenNotPaused nonReentrant {
        if (profit == 0 || msg.value != outAmount(profit)) revert BadAmount();
        address deployer = registry.deployerOf(agentId);
        if (deployer == address(0)) revert NoAgent();

        uint256 toDeployer = (profit * DEPLOYER_BPS) / BPS;
        uint256 toDev = (profit * DEV_BPS) / BPS;
        uint256 toBuyback = msg.value - toDeployer - toDev;

        profitSettled[agentId] += profit;
        _credit(deployer, toDeployer);
        emit ProfitSettled(agentId, profit, profit - msg.value, toDeployer, toBuyback, toDev);

        _send(buybackWallet, toBuyback);
        _send(devWallet, toDev);
    }

    /// @notice Forward Hyperliquid's 10% leader cut on depositor profits to the agent's deployer.
    function payLeaderCut(uint256 agentId) external payable onlyOperator whenNotPaused nonReentrant {
        if (msg.value == 0) revert BadAmount();
        address deployer = registry.deployerOf(agentId);
        if (deployer == address(0)) revert NoAgent();
        _credit(deployer, msg.value);
        emit LeaderCutPaid(agentId, deployer, msg.value);
    }

    /// @notice Claim unlocked deployer credits, oldest first, up to maxEntries of them.
    function claim(uint256 maxEntries) external nonReentrant {
        (uint256 amount, uint256 newCursor) = _claimable(msg.sender, maxEntries);
        if (amount == 0) revert NothingToClaim();
        claimCursor[msg.sender] = newCursor;
        emit Claimed(msg.sender, amount);
        _send(msg.sender, amount);
    }

    function claimable(address deployer) external view returns (uint256 amount) {
        (amount,) = _claimable(deployer, type(uint256).max);
    }

    function pending(address deployer) external view returns (uint256 unlocked, uint256 locked) {
        Credit[] storage cs = _credits[deployer];
        for (uint256 i = claimCursor[deployer]; i < cs.length; ++i) {
            if (cs[i].unlockAt <= block.timestamp) unlocked += cs[i].amount;
            else locked += cs[i].amount;
        }
    }

    function setWallets(address _buybackWallet, address _devWallet) external onlyOwner {
        if (_buybackWallet == address(0) || _devWallet == address(0)) revert ZeroAddress();
        buybackWallet = _buybackWallet;
        devWallet = _devWallet;
        emit WalletsSet(_buybackWallet, _devWallet);
    }

    /// @notice Can only be shortened, so credits stay in unlock order.
    function setClaimDelay(uint64 delay) external onlyOwner {
        if (delay > claimDelay) revert BadDelay();
        claimDelay = delay;
        emit ClaimDelaySet(delay);
    }

    function _credit(address deployer, uint256 amount) internal {
        if (amount == 0) return;
        uint64 unlockAt = uint64(block.timestamp) + claimDelay;
        _credits[deployer].push(Credit(uint128(amount), unlockAt));
        emit Credited(deployer, amount, unlockAt);
    }

    function _claimable(address deployer, uint256 maxEntries)
        internal
        view
        returns (uint256 amount, uint256 cursor)
    {
        Credit[] storage cs = _credits[deployer];
        cursor = claimCursor[deployer];
        uint256 seen;
        while (cursor < cs.length && seen < maxEntries && cs[cursor].unlockAt <= block.timestamp) {
            amount += cs[cursor].amount;
            ++cursor;
            ++seen;
        }
    }
}
