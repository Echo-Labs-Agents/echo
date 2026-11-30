// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

import {Owned} from "./Owned.sol";

interface IERC721Receiver {
    function onERC721Received(address operator, address from, uint256 tokenId, bytes calldata data)
        external
        returns (bytes4);
}

/// @title AgentRegistryV2: every Echo agent is an NFT
/// @notice Same registry as v1 (deploy, leaders, caps, status, activity, vault), and each agent is also
///         an ERC-721 token whose id is the agent id. Whoever holds the token controls the agent: they
///         change its leaders, retire it, and receive its deployer profit share (ProfitSplitter pays
///         `deployerOf`, which is the current holder). Metadata and art are generated on-chain.
///
///         Every token is minted locked (ERC-5192). The keeper unlocks it once it's safe to trade: a
///         daily-pool agent (treasury money, never withdrawable), or an own-funds agent that's been
///         emptied. It locks it again the moment money lands, so a buyer never pays for a balance the
///         seller can withdraw first. If the keeper is down, tokens simply stay locked. Retired agents
///         can't change hands at all.
///
///         Existing v1 agents are imported once, with the same ids and holders, before deploys open.
contract AgentRegistryV2 is Owned {
    // ------------------------------------------------------------------ registry types (same as v1)

    enum Risk {
        Conservative,
        Balanced,
        Degen
    }

    enum Status {
        Pending,
        Live,
        Stopped,
        Retired
    }

    struct Caps {
        uint8 maxLeverage;
        uint16 maxPositionBps;
        uint16 dailyStopBps;
    }

    /// @dev Same field order as v1's Agent, so readers of getAgent() keep working. `deployer` is
    ///      always the current holder of the agent's token.
    struct Agent {
        address deployer;
        Status status;
        Risk risk;
        uint64 createdAt;
        uint64 lastActiveAt;
        address vault;
        string name;
        address[] leaders;
    }

    struct AgentData {
        Status status;
        Risk risk;
        uint64 createdAt;
        uint64 lastActiveAt;
        address vault;
        address creator; // the wallet that deployed it (never changes)
        string name;
        address[] leaders;
    }

    uint256 public constant MAX_LEADERS = 3;
    uint256 public constant MAX_NAME_BYTES = 32;
    uint256 public constant MAX_ROYALTY_BPS = 1_000; // 10%

    uint256 public agentCount;
    uint256 public deployFee;
    address public feeRecipient;
    uint64 public activeWindow = 12 hours;
    bool public importsSealed;

    mapping(uint256 => AgentData) internal _agents;
    mapping(Risk => Caps) public caps;

    // ------------------------------------------------------------------ ERC-721 state

    string public constant name = "Echo Agents";
    string public constant symbol = "ECHOAGENT";

    mapping(uint256 => address) internal _ownerOf;
    mapping(address => uint256) internal _balanceOf;
    mapping(uint256 => address) internal _approved;
    mapping(address => mapping(address => bool)) public isApprovedForAll;

    /// @notice True from mint until the keeper unlocks the token (see above). Locked tokens can't move.
    mapping(uint256 => bool) public transferLocked;

    address public royaltyReceiver;
    uint96 public royaltyBps;

    // ------------------------------------------------------------------ events

    event AgentDeployed(uint256 indexed id, address indexed deployer, string name, Risk risk, address[] leaders);
    event AgentImported(uint256 indexed id, address indexed holder);
    event ImportsSealed(uint256 agentCount);
    event LeadersSet(uint256 indexed id, address[] leaders);
    event AgentActivated(uint256 indexed id, address vault);
    event StatusSet(uint256 indexed id, Status status);
    event ActivityRecorded(uint256 indexed id, uint64 at);
    event DeployFeeSet(uint256 fee, address recipient);
    event ActiveWindowSet(uint64 window);
    event CapsSet(Risk risk, Caps newCaps);
    event RoyaltySet(address receiver, uint96 bps);

    event Transfer(address indexed from, address indexed to, uint256 indexed id);
    event Approval(address indexed owner, address indexed spender, uint256 indexed id);
    event ApprovalForAll(address indexed owner, address indexed operator, bool approved);
    event Locked(uint256 tokenId); // ERC-5192
    event Unlocked(uint256 tokenId); // ERC-5192
    event MetadataUpdate(uint256 _tokenId); // ERC-4906
    event BatchMetadataUpdate(uint256 _fromTokenId, uint256 _toTokenId); // ERC-4906

    // ------------------------------------------------------------------ errors

    error BadFee();
    error BadName();
    error BadLeaders();
    error NoAgent();
    error NotDeployer();
    error BadStatus();
    error BadTime();
    error BadWindow();
    error LengthMismatch();
    error NotAuthorized();
    error WrongFrom();
    error TokenLocked();
    error UnsafeRecipient();
    error ImportsOpen();
    error ImportsClosed();
    error BadImport();
    error BadRoyalty();
    error CountMismatch();

    constructor(
        address _owner,
        address _operator,
        address _feeRecipient,
        uint256 _deployFee,
        address _royaltyReceiver,
        uint96 _royaltyBps
    ) Owned(_owner, _operator) {
        if (_feeRecipient == address(0) || _royaltyReceiver == address(0)) revert ZeroAddress();
        if (_royaltyBps > MAX_ROYALTY_BPS) revert BadRoyalty();
        feeRecipient = _feeRecipient;
        deployFee = _deployFee;
        royaltyReceiver = _royaltyReceiver;
        royaltyBps = _royaltyBps;
        caps[Risk.Conservative] = Caps(2, 500, 300);
        caps[Risk.Balanced] = Caps(5, 1_000, 600);
        caps[Risk.Degen] = Caps(10, 2_000, 1_200);
    }

    // ------------------------------------------------------------------ holders

    /// @notice Deploy a new agent and receive its token. Pay exactly deployFee in HYPE.
    function deploy(string calldata agentName, address[] calldata leaders, Risk risk)
        external
        payable
        whenNotPaused
        nonReentrant
        returns (uint256 id)
    {
        if (!importsSealed) revert ImportsOpen();
        if (msg.value != deployFee) revert BadFee();
        _checkName(agentName);
        _checkAscii(agentName);
        _checkLeaders(leaders);

        id = ++agentCount;
        AgentData storage a = _agents[id];
        a.status = Status.Pending;
        a.risk = risk;
        a.createdAt = uint64(block.timestamp);
        a.creator = msg.sender;
        a.name = agentName;
        for (uint256 i; i < leaders.length; ++i) {
            a.leaders.push(leaders[i]);
        }
        _mint(msg.sender, id);

        emit AgentDeployed(id, msg.sender, agentName, risk, leaders);
        _send(feeRecipient, msg.value);
    }

    /// @notice The holder swaps which wallets their agent echoes.
    function setLeaders(uint256 id, address[] calldata leaders) external whenNotPaused {
        AgentData storage a = _get(id);
        if (msg.sender != _ownerOf[id]) revert NotDeployer();
        if (a.status == Status.Retired) revert BadStatus();
        _checkLeaders(leaders);
        delete a.leaders;
        for (uint256 i; i < leaders.length; ++i) {
            a.leaders.push(leaders[i]);
        }
        emit LeadersSet(id, leaders);
        emit MetadataUpdate(id);
    }

    /// @notice The holder shuts their agent down for good. The keeper then closes its positions.
    function retire(uint256 id) external {
        AgentData storage a = _get(id);
        if (msg.sender != _ownerOf[id]) revert NotDeployer();
        a.status = Status.Retired;
        _lockForGood(id);
        emit StatusSet(id, Status.Retired);
        emit MetadataUpdate(id);
    }

    // ------------------------------------------------------------------ keeper

    function activate(uint256 id, address vault) external onlyOperator {
        AgentData storage a = _get(id);
        if (a.status != Status.Pending) revert BadStatus();
        if (vault == address(0)) revert ZeroAddress();
        a.vault = vault;
        a.status = Status.Live;
        a.lastActiveAt = uint64(block.timestamp);
        emit AgentActivated(id, vault);
        emit StatusSet(id, Status.Live);
        emit MetadataUpdate(id);
    }

    function setStatus(uint256 id, Status status) external onlyOperator {
        AgentData storage a = _get(id);
        if (status == Status.Pending || a.status == Status.Pending || a.status == Status.Retired) {
            revert BadStatus();
        }
        a.status = status;
        if (status == Status.Retired) _lockForGood(id);
        emit StatusSet(id, status);
        emit MetadataUpdate(id);
    }

    function recordActivity(uint256[] calldata ids, uint64[] calldata timestamps) external onlyOperator {
        if (ids.length != timestamps.length) revert LengthMismatch();
        for (uint256 i; i < ids.length; ++i) {
            AgentData storage a = _get(ids[i]);
            if (a.status != Status.Live) continue;
            uint64 t = timestamps[i];
            if (t > block.timestamp) revert BadTime();
            if (t > a.lastActiveAt) {
                a.lastActiveAt = t;
                emit ActivityRecorded(ids[i], t);
            }
        }
    }

    /// @notice Lock an own-funds agent's token while it holds USDC; unlock once it's safe to trade.
    ///         Retired agents stay locked for good.
    function setTransferLock(uint256 id, bool isLocked) external onlyOperator {
        AgentData storage a = _get(id);
        if (!isLocked && a.status == Status.Retired) revert BadStatus();
        if (transferLocked[id] == isLocked) return;
        transferLocked[id] = isLocked;
        if (isLocked) emit Locked(id);
        else emit Unlocked(id);
        emit MetadataUpdate(id);
    }

    // ------------------------------------------------------------------ views (v1-compatible)

    function isActive(uint256 id) public view returns (bool) {
        AgentData storage a = _agents[id];
        return a.status == Status.Live && uint256(a.lastActiveAt) + activeWindow >= block.timestamp;
    }

    function getAgent(uint256 id) external view returns (Agent memory out) {
        AgentData storage a = _get(id);
        out = Agent({
            deployer: _ownerOf[id],
            status: a.status,
            risk: a.risk,
            createdAt: a.createdAt,
            lastActiveAt: a.lastActiveAt,
            vault: a.vault,
            name: a.name,
            leaders: a.leaders
        });
    }

    /// @notice Who controls the agent and earns its deployer share: the current token holder.
    function deployerOf(uint256 id) external view returns (address) {
        return _ownerOf[id];
    }

    function creatorOf(uint256 id) external view returns (address) {
        return _agents[id].creator;
    }

    function capsOf(uint256 id) external view returns (Caps memory) {
        return caps[_get(id).risk];
    }

    // ------------------------------------------------------------------ owner

    /// @notice One v1 agent, as copied by the migration.
    struct Snapshot {
        Status status;
        Risk risk;
        uint64 createdAt;
        uint64 lastActiveAt;
        address vault;
        string name;
        address[] leaders;
    }

    /// @notice Migration: copy one v1 agent (same id, same holder) before deploys open. Ids must be
    ///         imported in order, starting at 1, so they line up with v1.
    function importAgent(uint256 id, address holder, Snapshot calldata s) external onlyOwner {
        if (importsSealed) revert ImportsClosed();
        if (id != agentCount + 1 || holder == address(0)) revert BadImport();
        if (s.createdAt > block.timestamp || s.lastActiveAt > block.timestamp) revert BadTime();
        if (s.status != Status.Pending && s.vault == address(0)) revert BadImport();
        _checkName(s.name); // v1's rule (length only), so every v1 name imports as it is
        _checkLeaders(s.leaders);
        agentCount = id;
        AgentData storage a = _agents[id];
        a.status = s.status;
        a.risk = s.risk;
        a.createdAt = s.createdAt;
        a.lastActiveAt = s.lastActiveAt;
        a.vault = s.vault;
        a.creator = holder;
        a.name = s.name;
        for (uint256 i; i < s.leaders.length; ++i) {
            a.leaders.push(s.leaders[i]);
        }
        _mint(holder, id);
        emit AgentImported(id, holder);
    }

    /// @notice End the migration and open deploys. One-way. `expectedCount` must equal v1's final
    ///         agentCount, so no v1 agent can be left out (and no v2 id can collide with one).
    function sealImports(uint256 expectedCount) external onlyOwner {
        if (importsSealed) revert ImportsClosed();
        if (agentCount != expectedCount) revert CountMismatch();
        importsSealed = true;
        emit ImportsSealed(agentCount);
    }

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
        if (agentCount != 0) emit BatchMetadataUpdate(1, agentCount); // traits show the caps
    }

    function setRoyalty(address receiver, uint96 bps) external onlyOwner {
        if (receiver == address(0)) revert ZeroAddress();
        if (bps > MAX_ROYALTY_BPS) revert BadRoyalty();
        royaltyReceiver = receiver;
        royaltyBps = bps;
        emit RoyaltySet(receiver, bps);
    }

    // ------------------------------------------------------------------ ERC-721

    function ownerOf(uint256 id) public view returns (address holder) {
        holder = _ownerOf[id];
        if (holder == address(0)) revert NoAgent();
    }

    function balanceOf(address holder) external view returns (uint256) {
        if (holder == address(0)) revert ZeroAddress();
        return _balanceOf[holder];
    }

    function getApproved(uint256 id) external view returns (address) {
        ownerOf(id);
        return _approved[id];
    }

    function approve(address spender, uint256 id) external {
        address holder = ownerOf(id);
        if (msg.sender != holder && !isApprovedForAll[holder][msg.sender]) revert NotAuthorized();
        _approved[id] = spender;
        emit Approval(holder, spender, id);
    }

    function setApprovalForAll(address operator_, bool approved) external {
        isApprovedForAll[msg.sender][operator_] = approved;
        emit ApprovalForAll(msg.sender, operator_, approved);
    }

    function transferFrom(address from, address to, uint256 id) public {
        if (from != _ownerOf[id] || from == address(0)) revert WrongFrom();
        if (to == address(0)) revert ZeroAddress();
        if (msg.sender != from && !isApprovedForAll[from][msg.sender] && msg.sender != _approved[id]) {
            revert NotAuthorized();
        }
        if (paused) revert IsPaused();
        if (transferLocked[id] || _agents[id].status == Status.Retired) revert TokenLocked();
        unchecked {
            _balanceOf[from]--;
            _balanceOf[to]++;
        }
        _ownerOf[id] = to;
        delete _approved[id];
        emit Transfer(from, to, id);
    }

    function safeTransferFrom(address from, address to, uint256 id) external {
        safeTransferFrom(from, to, id, "");
    }

    function safeTransferFrom(address from, address to, uint256 id, bytes memory data) public {
        transferFrom(from, to, id);
        if (to.code.length != 0) {
            if (IERC721Receiver(to).onERC721Received(msg.sender, from, id, data) != IERC721Receiver.onERC721Received.selector) {
                revert UnsafeRecipient();
            }
        }
    }

    /// @notice ERC-5192: true while this token can't be transferred. (A registry-wide pause also stops
    ///         transfers; it's temporary and global, so it isn't reported per token.)
    function locked(uint256 id) external view returns (bool) {
        ownerOf(id);
        return transferLocked[id] || _agents[id].status == Status.Retired;
    }

    /// @notice ERC-2981: resale royalty, paid to the buyback wallet (marketplaces choose to honor it).
    function royaltyInfo(uint256, uint256 salePrice) external view returns (address, uint256) {
        return (royaltyReceiver, salePrice * royaltyBps / 10_000);
    }

    function supportsInterface(bytes4 interfaceId) external pure returns (bool) {
        return interfaceId == 0x01ffc9a7 // ERC-165
            || interfaceId == 0x80ac58cd // ERC-721
            || interfaceId == 0x5b5e139f // ERC-721 Metadata
            || interfaceId == 0x2a55205a // ERC-2981
            || interfaceId == 0xb45a3c0e // ERC-5192
            || interfaceId == 0x49064906; // ERC-4906
    }

    // ------------------------------------------------------------------ on-chain metadata

    function tokenURI(uint256 id) external view returns (string memory) {
        return string.concat("data:application/json;base64,", _base64(bytes(_json(id))));
    }

    function _json(uint256 id) internal view returns (string memory) {
        AgentData storage a = _get(id);
        string memory idStr = _toString(id);
        string memory head = string.concat(
            '{"name":"', _jsonEscape(a.name), " #", idStr,
            '","description":"An Echo Labs trading agent on Elysium. It copies top Hyperliquid perps wallets inside hard risk caps. Whoever holds this token controls the agent and earns its profit share."'
        );
        string memory links = string.concat(',"external_url":"https://echolabs.app/agent/', idStr, '"');
        string memory image = string.concat(',"image":"data:image/svg+xml;base64,', _base64(bytes(_svgOf(id))), '"');
        return string.concat(head, links, image, ',"attributes":[', _attributes(id, a), "]}");
    }

    function _attributes(uint256 id, AgentData storage a) internal view returns (string memory) {
        Caps memory c = caps[a.risk];
        string memory p1 = string.concat(
            '{"trait_type":"Status","value":"', _statusName(a.status),
            '"},{"trait_type":"Risk","value":"', _riskName(a.risk), '"}'
        );
        string memory p2 = string.concat(
            ',{"trait_type":"Max leverage","display_type":"number","value":', _toString(c.maxLeverage),
            '},{"trait_type":"Daily stop","value":"', _toString(c.dailyStopBps / 100), '%"}'
        );
        string memory p3 = string.concat(
            ',{"trait_type":"Leaders","display_type":"number","value":', _toString(a.leaders.length),
            '},{"trait_type":"Tradeable","value":"', _tradeable(id, a.status), '"}'
        );
        string memory p4 = string.concat(',{"trait_type":"Deployed","display_type":"date","value":', _toString(a.createdAt), "}");
        return string.concat(p1, p2, p3, p4);
    }

    /// @dev The art is the agent's own ASCII face, exactly as it appears on echolabs.app (same 8 faces, same
    ///      pick: id % 8), on the site's card: status, name, risk and tradeable chips. It blinks (SMIL), so it
    ///      animates in wallets and marketplaces that show SVG, with no script.
    function _svgOf(uint256 id) internal view returns (string memory) {
        AgentData storage a = _get(id);
        string memory idStr = _toString(id);
        string memory col = _statusColor(a.status);
        string memory head = string.concat(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600" font-family="IBM Plex Mono,ui-monospace,Menlo,monospace">',
            '<rect width="600" height="600" fill="#0b0c0b"/><g fill="none" stroke="#8ff0d4"><circle cx="300" cy="218" r="118" stroke-opacity=".16"/>',
            '<circle cx="300" cy="218" r="168" stroke-opacity=".09"/><circle cx="300" cy="218" r="218" stroke-opacity=".05"/></g>',
            '<text x="40" y="54" font-size="14" letter-spacing="2.4" fill="#8ff0d4">ECHO LABS</text>',
            '<text x="560" y="54" text-anchor="end" font-size="14" letter-spacing="1.6" fill="', col, '">', _statusLabel(a.status), "</text>"
        );
        string memory title = string.concat(
            '<text x="40" y="372" font-size="14" letter-spacing="2.4" fill="#8ff0d4">AGENT #', idStr, "</text>", _nameText(a.name)
        );
        string memory foot = string.concat(
            '<text x="40" y="552" font-size="13" fill="#5d625c">echolabs.app/agent/', idStr,
            '</text><text x="560" y="552" text-anchor="end" font-size="13" fill="#5d625c">ON-CHAIN \xc2\xb7 ELYSIUM</text></svg>'
        );
        return string.concat(head, _face(id, col), title, _chips(id, a), foot);
    }

    /// @dev 8 faces x (top, eyes, eyes blinking, mouth), 5 characters each: the FACES list in the site's common.js.
    bytes internal constant _FACES = " .-. (o o)(- -) |=|  /#\\ [^ ^][- -] /_\\  ___ {@ @}{- -} \\v/  <|> <* *><- -> -=-  ~~~ (^ ^)(- -) \\_/  .^. |. .||- -| '-'  ### [x x][- -] [=]  /~\\ (e e)(- -) ~v~ ";

    function _face(uint256 id, string memory col) internal pure returns (string memory) {
        uint256 o = (id % 8) * 20;
        string memory timing = string.concat(
            '" keyTimes="0;.94;.97" dur="4s" begin="', _toString(id % 4), 's" calcMode="discrete" repeatCount="indefinite"/></text>'
        );
        string memory top = string.concat(
            '<rect x="190" y="118" width="220" height="200" fill="#0f110f" stroke="#3a3f3b"/><g font-size="40" text-anchor="middle" fill="',
            col, '"><text x="300" y="180">', _faceRow(o), "</text>"
        );
        string memory open = string.concat('<text x="300" y="230">', _faceRow(o + 5), '<animate attributeName="opacity" values="1;0;1', timing);
        string memory shut =
            string.concat('<text x="300" y="230" opacity="0">', _faceRow(o + 10), '<animate attributeName="opacity" values="0;1;0', timing);
        return string.concat(top, open, shut, '<text x="300" y="280">', _faceRow(o + 15), "</text></g>");
    }

    /// @dev One 5-character row: spaces as no-break spaces (viewers can't collapse them, so rows stay aligned),
    ///      and the few characters XML reserves as entities.
    function _faceRow(uint256 off) internal pure returns (string memory) {
        bytes memory f = _FACES;
        bytes memory out;
        for (uint256 i = off; i < off + 5; ++i) {
            bytes1 c = f[i];
            if (c == " ") out = bytes.concat(out, hex"c2a0");
            else if (c == "<") out = bytes.concat(out, bytes("&lt;"));
            else if (c == ">") out = bytes.concat(out, bytes("&gt;"));
            else if (c == "'") out = bytes.concat(out, bytes("&#39;"));
            else out = bytes.concat(out, c);
        }
        return string(out);
    }

    function _chips(uint256 id, AgentData storage a) internal view returns (string memory) {
        string memory lev = _toString(caps[a.risk].maxLeverage);
        string memory risk = _riskUpper(a.risk);
        // " · " and "x MAX" are 8 characters
        (string memory c1, uint256 w1) =
            _chip(40, bytes(risk).length + bytes(lev).length + 8, string.concat(risk, " \xc2\xb7 ", lev, "x MAX"), "#5d625c");
        string memory t = "TRADEABLE";
        string memory tc = "#8ff0d4";
        if (a.status == Status.Retired) {
            t = "NOT TRADEABLE";
            tc = "#5d625c";
        } else if (transferLocked[id]) {
            t = "LOCKED";
            tc = "#e8a3a0";
        }
        (string memory c2,) = _chip(50 + w1, bytes(t).length, t, tc);
        return string.concat(c1, c2);
    }

    function _chip(uint256 x, uint256 chars, string memory label, string memory col)
        internal
        pure
        returns (string memory out, uint256 w)
    {
        w = (chars * 98 + 260) / 10;
        string memory box =
            string.concat('<rect x="', _toString(x), '" y="470" width="', _toString(w), '" height="30" fill="none" stroke="', col, '"/>');
        string memory text = string.concat(
            '<text x="', _toString(x + w / 2), '" y="490" text-anchor="middle" font-size="13" letter-spacing="1.6" fill="', col, '">'
        );
        out = string.concat(box, text, label, "</text>");
    }

    function _nameText(string storage n) internal view returns (string memory) {
        return string.concat(
            '<text x="38" y="440" font-family="Instrument Serif,Georgia,serif" font-size="', _toString(_nameSize(bytes(n).length)),
            '" fill="#ece7da">', _xmlEscape(n), "</text>"
        );
    }

    /// @dev Long names shrink so up to 32 characters fit the card.
    function _nameSize(uint256 n) internal pure returns (uint256) {
        if (n <= 16) return 64;
        uint256 size = 1040 / n;
        return size < 28 ? 28 : size;
    }

    function _statusLabel(Status s) internal pure returns (string memory) {
        if (s == Status.Live) return "\xe2\x97\x8f LIVE";
        if (s == Status.Stopped) return "\xe2\x96\xa0 STOPPED";
        if (s == Status.Retired) return "RETIRED";
        return "SETTING UP";
    }

    function _riskUpper(Risk r) internal pure returns (string memory) {
        if (r == Risk.Conservative) return "CONSERVATIVE";
        if (r == Risk.Balanced) return "BALANCED";
        return "DEGEN";
    }

    function _tradeable(uint256 id, Status s) internal view returns (string memory) {
        if (s == Status.Retired) return "No (retired)";
        return transferLocked[id] ? "No (locked)" : "Yes";
    }

    function _statusColor(Status s) internal pure returns (string memory) {
        if (s == Status.Live) return "#8ff0d4";
        if (s == Status.Stopped) return "#e8a3a0";
        if (s == Status.Retired) return "#5d625c";
        return "#a3a79f";
    }

    // ------------------------------------------------------------------ internal

    /// @dev Minted locked: the keeper unlocks it once it's safe to trade.
    function _mint(address to, uint256 id) internal {
        _ownerOf[id] = to;
        unchecked {
            _balanceOf[to]++;
        }
        transferLocked[id] = true;
        emit Transfer(address(0), to, id);
        emit Locked(id);
    }

    function _lockForGood(uint256 id) internal {
        if (!transferLocked[id]) {
            transferLocked[id] = true;
            emit Locked(id);
        }
    }

    function _get(uint256 id) internal view returns (AgentData storage a) {
        if (_ownerOf[id] == address(0)) revert NoAgent();
        a = _agents[id];
    }

    function _checkName(string calldata agentName) internal pure {
        uint256 n = bytes(agentName).length;
        if (n == 0 || n > MAX_NAME_BYTES) revert BadName();
    }

    /// @dev New names: printable ASCII only (no look-alike or right-to-left tricks, always valid JSON).
    function _checkAscii(string calldata agentName) internal pure {
        bytes calldata b = bytes(agentName);
        for (uint256 i; i < b.length; ++i) {
            if (uint8(b[i]) < 0x20 || uint8(b[i]) > 0x7e) revert BadName();
        }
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

    function _statusName(Status s) internal pure returns (string memory) {
        if (s == Status.Live) return "Live";
        if (s == Status.Stopped) return "Stopped";
        if (s == Status.Retired) return "Retired";
        return "Pending";
    }

    function _riskName(Risk r) internal pure returns (string memory) {
        if (r == Risk.Conservative) return "Conservative";
        if (r == Risk.Balanced) return "Balanced";
        return "Degen";
    }

    /// @dev Names are user input. In the JSON: quote and backslash escaped. In the SVG: XML entities.
    ///      Both: control characters dropped, and any non-ASCII byte shown as "?" (names imported from
    ///      v1 weren't restricted, and a broken UTF-8 sequence would make the whole metadata unreadable).
    function _jsonEscape(string memory s) internal pure returns (string memory) {
        return _escape(s, false);
    }

    function _xmlEscape(string memory s) internal pure returns (string memory) {
        return _escape(s, true);
    }

    function _escape(string memory s, bool xml) internal pure returns (string memory) {
        bytes memory b = bytes(s);
        bytes memory out = new bytes(b.length * 6);
        uint256 k;
        for (uint256 i; i < b.length; ++i) {
            bytes1 c = b[i];
            uint8 u = uint8(c);
            if (u < 0x20 || u == 0x7f) continue;
            bytes memory rep;
            if (u > 0x7f) c = "?";
            else if (xml) {
                if (c == "<") rep = "&lt;";
                else if (c == ">") rep = "&gt;";
                else if (c == "&") rep = "&amp;";
                else if (c == '"') rep = "&quot;";
                else if (c == "'") rep = "&#39;";
            } else if (c == '"') rep = '\\"';
            else if (c == "\\") rep = "\\\\";
            if (rep.length == 0) {
                out[k++] = c;
            } else {
                for (uint256 j; j < rep.length; ++j) {
                    out[k++] = rep[j];
                }
            }
        }
        assembly {
            mstore(out, k)
        }
        return string(out);
    }

    function _toString(uint256 v) internal pure returns (string memory) {
        if (v == 0) return "0";
        uint256 len;
        for (uint256 t = v; t != 0; t /= 10) {
            ++len;
        }
        bytes memory out = new bytes(len);
        for (; v != 0; v /= 10) {
            out[--len] = bytes1(uint8(48 + v % 10));
        }
        return string(out);
    }

    bytes internal constant _B64 = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/";

    function _base64(bytes memory data) internal pure returns (string memory) {
        uint256 len = data.length;
        if (len == 0) return "";
        bytes memory out = new bytes(4 * ((len + 2) / 3));
        bytes memory table = _B64; // copied to memory once (indexing the constant copies it every time)
        uint256 k;
        for (uint256 i; i < len; i += 3) {
            uint256 n = uint256(uint8(data[i])) << 16;
            if (i + 1 < len) n |= uint256(uint8(data[i + 1])) << 8;
            if (i + 2 < len) n |= uint256(uint8(data[i + 2]));
            out[k++] = table[(n >> 18) & 63];
            out[k++] = table[(n >> 12) & 63];
            out[k++] = i + 1 < len ? table[(n >> 6) & 63] : bytes1("=");
            out[k++] = i + 2 < len ? table[n & 63] : bytes1("=");
        }
        return string(out);
    }
}
