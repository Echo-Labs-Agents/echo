"""Why an agent made a trade, in one plain sentence (no AI: built from what actually happened).

Every fill the keeper sees on an agent's account gets one of these:
  - copying: "0x5962…ddf8 opened an ETH long at 3,120. Copied 2.4s later at 3,121, sized to its sleeve (max 5x)."
  - following a close: "0x5962…ddf8 closed their ETH long. Followed 2.1s later at 3,140."
  - catching up: "Joined 0x5962…ddf8's ETH long (their entry 3,100), 0.6% from their entry."
  - its own exits: "Closed by its take profit." / "...stop loss" / "...daily stop" / "...holder"
  - anything else (a periodic re-check): "Rebalanced ETH to match its traders' positions."
"""

from __future__ import annotations

LEADER_FRESH_MS = 10 * 60 * 1000   # a trader fill this recent is what triggered the agent's trade
EXIT_FRESH_S = 120                 # an exit decision this recent explains a closing fill


def short(a: str | None) -> str:
    return f"{a[:6]}…{a[-4:]}" if a and len(a) > 12 else (a or "a trader")


def price(p: float) -> str:
    return f"{p:,.0f}" if p >= 1000 else f"{p:,.2f}" if p >= 1 else f"{p:.4g}"


def leader_verb(fill: dict) -> tuple[str, str]:
    """(verb, side) for a trader's fill: opened / added to / trimmed / closed / flipped, long / short."""
    d = str(fill.get("dir", ""))
    start = float(fill.get("startPosition") or 0)
    sz = float(fill.get("sz") or 0) * (1 if fill.get("side") == "B" else -1)
    end = start + sz
    if ">" in d:  # "Long > Short"
        return "flipped", ("short" if d.endswith("Short") else "long")
    side = "long" if "Long" in d else "short" if "Short" in d else ("long" if fill.get("side") == "B" else "short")
    if d.startswith("Open"):
        return ("opened" if abs(start) < 1e-12 else "added to"), side
    if d.startswith("Close"):
        return ("closed" if abs(end) < 1e-12 else "trimmed"), side
    return "traded", side


EXIT_TEXT = {
    "take profit": "Closed by its take profit.",
    "stop loss": "Closed by its stop loss.",
    "daily stop": "Closed by its daily stop: the agent pauses until the next UTC day.",
    "drawdown stop": "Closed by its drawdown stop.",
    "profit target": "Closed by its profit target.",
    "paused": "Closed because its holder paused it.",
    "closed by deployer": "Closed by its holder.",
    "retired": "Closed because the agent was retired.",
}


def trade_reason(*, side: str, coin: str, px: float, now_ms: int, leader: dict | None = None,
                 exit_why: tuple[str, float] | None = None, max_leverage: int | None = None,
                 entry_why: tuple[str, float] | None = None) -> str:
    """side: the agent's fill direction from hl.direction(): LONG / SHORT / CLOSE.
    leader: {"address", "px", "fill", "time"}: the trader fill that last touched this coin for this agent.
    exit_why: (reason, unix seconds) when the keeper itself just decided to close this coin."""
    if side == "CLOSE" and exit_why and now_ms / 1000 - exit_why[1] <= EXIT_FRESH_S:
        return EXIT_TEXT.get(exit_why[0], f"Closed: {exit_why[0]}.")
    if side != "CLOSE" and entry_why and now_ms / 1000 - entry_why[1] <= EXIT_FRESH_S:
        return entry_why[0]
    if leader and now_ms - int(leader.get("time") or 0) <= LEADER_FRESH_MS:
        verb, lside = leader_verb(leader.get("fill") or {})
        lag = max(0.0, (now_ms - int(leader["time"])) / 1000)
        who = short(leader.get("address"))
        if side == "CLOSE":
            return f"{who} {verb} their {coin} {lside}. Followed {lag:.1f}s later at {price(px)}."
        art = "an" if coin[:1].upper() in "AEIOU" else "a"
        what = f"{art} {coin} {lside}" if verb == "opened" else f"their {coin} {lside}"
        cap = f" (max {max_leverage}x)" if max_leverage else ""
        lpx = f" at {price(float(leader['px']))}" if leader.get("px") else ""
        return f"{who} {verb} {what}{lpx}. Copied {lag:.1f}s later at {price(px)}, sized to its sleeve{cap}."
    return f"Rebalanced {coin} to match its traders' positions."
