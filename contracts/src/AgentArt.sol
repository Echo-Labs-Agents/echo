// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title AgentArt: the image of every Echo agent NFT, drawn on-chain
/// @notice Just the agent: its own ASCII face, exactly as it appears on echolabs.app (same 8 faces, same
///         pick: id % 8), filling the frame in its status colour (mint live, rose stopped, grey retired).
///         On a plain dark background, it glows, floats and blinks (SMIL), so it animates in wallets and
///         marketplaces that show SVG, with no script. No text: name, status and risk are in the traits.
///         Stateless: the registry passes everything it needs.
contract AgentArt {
    // AgentRegistryV2.Status
    uint8 internal constant LIVE = 1;
    uint8 internal constant STOPPED = 2;
    uint8 internal constant RETIRED = 3;

    /// @dev Everything about the agent the art could use. This version draws only the face (id) in its
    ///      status colour; the rest is there so a later version can use it without changing the registry.
    struct Card {
        uint256 id;
        string safeName; // XML-escaped by the registry
        uint256 nameLength; // the raw name's length in bytes
        uint8 status; // 0 pending, 1 live, 2 stopped, 3 retired
        uint8 risk; // 0 conservative, 1 balanced, 2 degen
        uint8 maxLeverage;
        bool locked;
    }

    function svg(Card calldata c) external pure returns (string memory) {
        string memory col = _statusColor(c.status);
        string memory head = string.concat(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600"><defs>',
            '<filter id="b" x="-20%" y="-20%" width="140%" height="140%"><feGaussianBlur stdDeviation="7" result="s"/><feMerge><feMergeNode in="s"/><feMergeNode in="SourceGraphic"/></feMerge></filter></defs>',
            '<rect width="600" height="600" fill="#0b0c0b"/>'
        );
        return string.concat(head, _face(c.id, col), "</svg>");
    }

    /// @dev 8 faces x (top, eyes, eyes blinking, mouth), 5 characters each: the FACES list in the site's common.js.
    bytes internal constant _FACES = " .-. (o o)(- -) |=|  /#\\ [^ ^][- -] /_\\  ___ {@ @}{- -} \\v/  <|> <* *><- -> -=-  ~~~ (^ ^)(- -) \\_/  .^. |. .||- -| '-'  ### [x x][- -] [=]  /~\\ (e e)(- -) ~v~ ";

    /// @dev The face fills the frame, glows, floats gently and blinks every 4 seconds.
    function _face(uint256 id, string memory col) internal pure returns (string memory) {
        uint256 o = (id % 8) * 20;
        string memory timing = string.concat(
            '" keyTimes="0;.94;.97" dur="4s" begin="', _toString(id % 4), 's" calcMode="discrete" repeatCount="indefinite"/></text>'
        );
        string memory top = string.concat(
            '<g font-family="IBM Plex Mono,ui-monospace,Menlo,Consolas,monospace" font-weight="700" font-size="150" text-anchor="middle" fill="',
            col,
            '" filter="url(#b)"><animateTransform attributeName="transform" type="translate" values="0 0;0 -10;0 0" dur="3.6s" repeatCount="indefinite" calcMode="spline" keySplines=".45 0 .55 1;.45 0 .55 1"/>',
            '<text x="300" y="200">', _faceRow(o), "</text>"
        );
        string memory open = string.concat('<text x="300" y="345">', _faceRow(o + 5), '<animate attributeName="opacity" values="1;0;1', timing);
        string memory shut =
            string.concat('<text x="300" y="345" opacity="0">', _faceRow(o + 10), '<animate attributeName="opacity" values="0;1;0', timing);
        return string.concat(top, open, shut, '<text x="300" y="490">', _faceRow(o + 15), "</text></g>");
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

    function _statusColor(uint8 s) internal pure returns (string memory) {
        if (s == LIVE) return "#8ff0d4";
        if (s == STOPPED) return "#e8a3a0";
        if (s == RETIRED) return "#5d625c";
        return "#a3a79f";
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
}
