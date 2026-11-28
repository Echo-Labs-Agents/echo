// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Owned} from "./Owned.sol";

/// @title AgentRegistry
/// @notice Every Echo agent: who deployed it, which Hyperliquid wallets it echoes, its risk caps,
///         its HyperCore vault, and when it last traded (for the daily pool's "active" rule).
contract AgentRegistry is Owned {
    enum Risk {
        Conservative,
        Balanced,
        Degen
    }

    enum Status {
        Pending, // deployed, waiting for the keeper to create + fund its vault
        Live, // vault exists, agent is trading
        Stopped, // daily loss stop hit or paused by the keeper
        Retired // shut down for good
    }

    struct Caps {
        uint8 maxLeverage; // e.g. 5 = 5x
        uint16 maxPositionBps; // max size of one position, as bps of agent equity
        uint16 dailyStopBps; // stop trading for the day after losing this much, bps of equity
    }

    struct Agent {
        address deployer;
        Status status;
        Risk risk;
        uint64 createdAt;
        uint64 lastActiveAt;
        address vault; // the agent's Hyperliquid vault address on HyperCore
        string name;
        address[] leaders; // Hyperliquid wallets it echoes (max 3)
    }

    uint256 public constant MAX_LEADERS = 3;
    uint256 public constant MAX_NAME_BYTES = 32;

    uint256 public agentCount;
    uint256 public deployFee; // native HYPE, covers vault creation on HyperCore
    address public feeRecipient; // dev wallet
    uint64 public activeWindow = 12 hours;

    mapping(uint256 => Agent) internal _agents;
    mapping(Risk => Caps) public caps;

    event AgentDeployed(uint256 indexed id, address indexed deployer, string name, Risk risk, address[] leaders);
    event LeadersSet(uint256 indexed id, address[] leaders);
    event AgentActivated(uint256 indexed id, address vault);
    event StatusSet(uint256 indexed id, Status status);
    event ActivityRecorded(uint256 indexed id, uint64 at);
    event DeployFeeSet(uint256 fee, address recipient);
    event ActiveWindowSet(uint64 window);
    event CapsSet(Risk risk, Caps newCaps);

    error BadFee();
    error BadName();
    error BadLeaders();
    error NoAgent();
    error NotDeployer();
    error BadStatus();
    error BadTime();
    error BadWindow();
    error LengthMismatch();

    constructor(address _owner, address _operator, address _feeRecipient, uint256 _deployFee)
        Owned(_owner, _operator)
    {
        if (_feeRecipient == address(0)) revert ZeroAddress();
        feeRecipient = _feeRecipient;
        deployFee = _deployFee;
        caps[Risk.Conservative] = Caps(2, 500, 300);
        caps[Risk.Balanced] = Caps(5, 1_000, 600);
        caps[Risk.Degen] = Caps(10, 2_000, 1_200);
    }

    // ------------------------------------------------------------------ deployers

    /// @notice Deploy a new agent. Pay exactly deployFee in HYPE.
    function deploy(string calldata name, address[] calldata leaders, Risk risk)
        external
        payable
        whenNotPaused
        nonReentrant
        returns (uint256 id)
    {
        if (msg.value != deployFee) revert BadFee();
        uint256 nameLen = bytes(name).length;
        if (nameLen == 0 || nameLen > MAX_NAME_BYTES) revert BadName();
        _checkLeaders(leaders);

        id = ++agentCount;
        Agent storage a = _agents[id];
        a.deployer = msg.sender;
        a.status = Status.Pending;
        a.risk = risk;
        a.createdAt = uint64(block.timestamp);
        a.name = name;
        for (uint256 i; i < leaders.length; ++i) {
            a.leaders.push(leaders[i]);
        }

        emit AgentDeployed(id, msg.sender, name, risk, leaders);
        _send(feeRecipient, msg.value);
    }

    /// @notice Deployer swaps which wallets their agent echoes.
    function setLeaders(uint256 id, address[] calldata leaders) external whenNotPaused {
        Agent storage a = _get(id);
        if (msg.sender != a.deployer) revert NotDeployer();
        if (a.status == Status.Retired) revert BadStatus();
        _checkLeaders(leaders);
        delete a.leaders;
        for (uint256 i; i < leaders.length; ++i) {
            a.leaders.push(leaders[i]);
        }
        emit LeadersSet(id, leaders);
    }

    /// @notice Deployer shuts their own agent down. The keeper then closes its vault.
    function retire(uint256 id) external {
        Agent storage a = _get(id);
        if (msg.sender != a.deployer) revert NotDeployer();
        a.status = Status.Retired;
        emit StatusSet(id, Status.Retired);
    }

    // ------------------------------------------------------------------ keeper

    /// @notice Keeper created + funded the agent's vault. Activation counts as activity, so a new
    ///         agent is eligible for the next daily pool even before its leaders trade.
    function activate(uint256 id, address vault) external onlyOperator {
        Agent storage a = _get(id);
        if (a.status != Status.Pending) revert BadStatus();
        if (vault == address(0)) revert ZeroAddress();
        a.vault = vault;
        a.status = Status.Live;
        a.lastActiveAt = uint64(block.timestamp);
        emit AgentActivated(id, vault);
        emit StatusSet(id, Status.Live);
    }

    /// @notice Keeper flips an agent between Live and Stopped, or retires it.
    function setStatus(uint256 id, Status status) external onlyOperator {
        Agent storage a = _get(id);
        if (status == Status.Pending || a.status == Status.Pending || a.status == Status.Retired) {
            revert BadStatus();
        }
        a.status = status;
        emit StatusSet(id, status);
    }

    /// @notice Keeper reports the time of each agent's latest echoed fill (>= $10 notional).
    function recordActivity(uint256[] calldata ids, uint64[] calldata timestamps) external onlyOperator {
        if (ids.length != timestamps.length) revert LengthMismatch();
        for (uint256 i; i < ids.length; ++i) {
            Agent storage a = _get(ids[i]);
            if (a.status != Status.Live) continue;
            uint64 t = timestamps[i];
            if (t > block.timestamp) revert BadTime();
            if (t > a.lastActiveAt) {
                a.lastActiveAt = t;
                emit ActivityRecorded(ids[i], t);
            }
        }
    }

    // ------------------------------------------------------------------ views

    /// @notice Live, and traded (or was activated) within the active window.
    function isActive(uint256 id) public view returns (bool) {
        Agent storage a = _agents[id];
        return a.status == Status.Live && uint256(a.lastActiveAt) + activeWindow >= block.timestamp;
    }

    function getAgent(uint256 id) external view returns (Agent memory) {
        return _get(id);
    }

    function deployerOf(uint256 id) external view returns (address) {
        return _agents[id].deployer;
    }

    function capsOf(uint256 id) external view returns (Caps memory) {
        return caps[_get(id).risk];
    }

    // ------------------------------------------------------------------ owner

    function setDeployFee(uint256 fee, address recipient) external onlyOwner {
        if (recipient == address(0)) revert ZeroAddress();
        deployFee = fee;
        feeRecipient = recipient;
        emit DeployFeeSet(fee, recipient);
    }

    function setActiveWindow(uint64 window) external onlyOwner {
        if (window < 1 hours || window > 48 hours) revert BadWindow();
        activeWindow = window;
        emit ActiveWindowSet(window);
    }

    function setCaps(Risk risk, Caps calldata c) external onlyOwner {
        caps[risk] = c;
        emit CapsSet(risk, c);
    }

    // ------------------------------------------------------------------ internal

    function _get(uint256 id) internal view returns (Agent storage a) {
        a = _agents[id];
        if (a.deployer == address(0)) revert NoAgent();
    }

    function _checkLeaders(address[] calldata leaders) internal pure {
        uint256 n = leaders.length;
        if (n == 0 || n > MAX_LEADERS) revert BadLeaders();
        for (uint256 i; i < n; ++i) {
            if (leaders[i] == address(0)) revert BadLeaders();
            for (uint256 j = i + 1; j < n; ++j) {
                if (leaders[i] == leaders[j]) revert BadLeaders();
            }
        }
    }
}
