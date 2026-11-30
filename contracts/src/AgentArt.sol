// SPDX-License-Identifier: MIT
pragma solidity ^0.8.24;

/// @title AgentArt: the image of every Echo agent NFT, drawn on-chain
/// @notice The agent's own ASCII face, exactly as it appears on echolabs.app (same 8 faces, same pick:
///         id % 8), on the site's card: status, name, risk and tradeable chips. It blinks (SMIL), so it
///         animates in wallets and marketplaces that show SVG, with no script. Stateless: the registry
///         passes everything it needs, with the name already XML-escaped.
contract AgentArt {
    // AgentRegistryV2.Status
    uint8 internal constant LIVE = 1;
    uint8 internal constant STOPPED = 2;
    uint8 internal constant RETIRED = 3;

    struct Card {
        uint256 id;
        string safeName; // XML-escaped by the registry
        uint256 nameLength; // the raw name's length in bytes, to size the text
        uint8 status; // 0 pending, 1 live, 2 stopped, 3 retired
        uint8 risk; // 0 conservative, 1 balanced, 2 degen
        uint8 maxLeverage;
        bool locked;
    }

    function svg(Card calldata c) external pure returns (string memory) {
        string memory idStr = _toString(c.id);
        string memory col = _statusColor(c.status);
        string memory head = string.concat(
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 600 600" font-family="IBM Plex Mono,ui-monospace,Menlo,monospace">',
            '<rect width="600" height="600" fill="#0b0c0b"/><g fill="none" stroke="#8ff0d4"><circle cx="300" cy="218" r="118" stroke-opacity=".16"/>',
            '<circle cx="300" cy="218" r="168" stroke-opacity=".09"/><circle cx="300" cy="218" r="218" stroke-opacity=".05"/></g>',
            '<text x="40" y="54" font-size="14" letter-spacing="2.4" fill="#8ff0d4">ECHO LABS</text>',
            '<text x="560" y="54" text-anchor="end" font-size="14" letter-spacing="1.6" fill="', col, '">', _statusLabel(c.status), "</text>"
        );
        string memory title = string.concat(
            '<text x="40" y="372" font-size="14" letter-spacing="2.4" fill="#8ff0d4">AGENT #', idStr, "</text>", _nameText(c.safeName, c.nameLength)
        );
        string memory foot = string.concat(
            '<text x="40" y="552" font-size="13" fill="#5d625c">echolabs.app/agent/', idStr,
            '</text><text x="560" y="552" text-anchor="end" font-size="13" fill="#5d625c">ON-CHAIN \xc2\xb7 ELYSIUM</text></svg>'
        );
        return string.concat(head, _face(c.id, col), title, _chips(c), foot);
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

    function _chips(Card calldata c) internal pure returns (string memory) {
        string memory lev = _toString(c.maxLeverage);
        string memory risk = _riskUpper(c.risk);
        // " · " and "x MAX" are 8 characters
        (string memory c1, uint256 w1) =
            _chip(40, bytes(risk).length + bytes(lev).length + 8, string.concat(risk, " \xc2\xb7 ", lev, "x MAX"), "#5d625c");
        string memory t = "TRADEABLE";
        string memory tc = "#8ff0d4";
        if (c.status == RETIRED) {
            t = "NOT TRADEABLE";
            tc = "#5d625c";
        } else if (c.locked) {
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

    function _nameText(string calldata safeName, uint256 nameLength) internal pure returns (string memory) {
        return string.concat(
            '<text x="38" y="440" font-family="Instrument Serif,Georgia,serif" font-size="', _toString(_nameSize(nameLength)),
            '" fill="#ece7da">', safeName, "</text>"
        );
    }

    /// @dev Long names shrink so up to 32 characters fit the card.
    function _nameSize(uint256 n) internal pure returns (uint256) {
        if (n <= 16) return 64;
        uint256 size = 1040 / n;
        return size < 28 ? 28 : size;
    }

    function _statusLabel(uint8 s) internal pure returns (string memory) {
        if (s == LIVE) return "\xe2\x97\x8f LIVE";
        if (s == STOPPED) return "\xe2\x96\xa0 STOPPED";
        if (s == RETIRED) return "RETIRED";
        return "SETTING UP";
    }

    function _riskUpper(uint8 r) internal pure returns (string memory) {
        if (r == 0) return "CONSERVATIVE";
        if (r == 1) return "BALANCED";
        return "DEGEN";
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
