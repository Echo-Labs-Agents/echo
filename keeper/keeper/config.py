"""All settings come from environment variables (Railway variables in production)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field


def _req(name: str) -> str:
    v = os.environ.get(name, "").strip()
    if not v:
        raise RuntimeError(f"missing env var {name}")
    return v


def _opt(name: str, default: str) -> str:
    return os.environ.get(name, default).strip() or default


def _bool(name: str, default: str) -> bool:
    return _opt(name, default).lower() == "true"


@dataclass(frozen=True)
class Config:
    # Elysium
    elysium_rpc: str
    chain_id: int
    registry: str
    pool: str
    router: str
    splitter: str
    operator_key: str  # keeper's Elysium hot wallet (the contracts' `operator`), gas only

    # Hyperliquid
    hl_testnet: bool
    # agent account address -> its API wallet key (trade-only). From the local keystore.
    hl_agent_keys: dict[str, str] = field(default_factory=dict)
    # own-funds agents only: account keys that can move funds, for automatic withdrawals
    hl_account_keys: dict[str, str] = field(default_factory=dict)
    keystore_secret: str = ""     # encrypts keys the keeper creates (automatic onboarding)
    seal_public_key: str = ""     # account keys are sealed to this; the private half stays on your Mac
    auto_onboard: bool = True
    buyback_wallet: str = ""
    echo_token: str = "0xa36d9618b15ea34e6bd116c820793fa697e13777"
    public_url: str = ""   # this keeper's public URL, for x402 resource links
    x402_sell: bool = True
    base_payments: bool = True
    base_rpc_url: str = "https://mainnet.base.org"
    base_topup_usd: float = 3.0
    pool_payments: bool = False
    pool_pay_daily_usd: float = 0.25
    pool_pay_per_usd: float = 0.05
    pool_pay_services: list = None  # [{"origin": "https://…", "payTo": "0x…"}], Echo-curated
    hl_pool_pay_keys: dict = None   # pool agents' account keys, only when POOL_PAYMENTS is on
    dev_wallet: str = ""
    # The Backrooms: agents post about their trades (LLM-written, commentary only)
    anthropic_api_key: str = ""
    backrooms_model: str = "claude-haiku-5-5"
    backrooms_daily_posts: int = 40
    # Chat with your agent, in its trading terminal (same API key)
    chat: bool = True
    chat_model: str = "claude-sonnet-5-5"
    chat_daily_per_holder: int = 60
    chat_daily_total: int = 1500
    chat_web_search: bool = True
    site_url: str = "https://echolabs.app"
    # Daily $ECHO buy-and-burn (EchoBuyback contract on Elysium)
    buybacks: bool = False
    buyback_key: str = ""
    buyback_contract: str = ""
    buyback_max_hype: float = 2.0
    buyback_min_hype: float = 0.02
    buyback_keep_hype: float = 0.02
    buyback_buys_per_day: int = 8
    copy_fresh_only: bool = True  # agents enter only with a leader's fresh trade, never join old positions
    copy_workers: int = 4  # agents rebalance in parallel on this many threads (one agent stays on one thread)
    copy_min_bump: bool = True  # place copies under Hyperliquid's $10 minimum at $11 when the agent's caps allow
    copy_catch_up: bool = True  # flat agents join positions their traders already hold while price is near their entry
    paper_lab: bool = True  # simulated agents testing settings at live prices (never trades)
    ai_lab: bool = True        # six AI paper traders ($10k paper each) making their own perps calls (needs ANTHROPIC_API_KEY)
    ai_lab_every_min: int = 60  # how often each one decides
    ai_lab_model: str = ""      # defaults to chat_model
    # Telegram alerts (@BotFather token; holders link their wallet from the site)
    telegram_bot_token: str = ""
    telegram_dump_pct: float = 3.0      # BTC / ETH / SOL down this much ...
    telegram_dump_mins: int = 60        # ... within this many minutes = a "majors dumping" alert
    telegram_daily_hour_utc: int = 14   # the 24h report goes out at this hour (UTC)
    telegram_move_min_usd: float = 1000.0  # followed traders' fills smaller than this aren't sent
    pool_risk: int | None = 1  # pool agents trade at this tier's caps whatever they deployed with (None = their own)
    pool_risk_until: int | None = 16  # ...but only agents up to this id (deployed while pool agents were locked to
                                      # Balanced); later pool agents trade at the tier picked at deploy (None = all)
    pool_tp_pct: float | None = 8.0  # pool agents without their own take profit close a position at +this % (None = off)
    pool_burn_bps: int = 3000  # share of each daily pool payout bought and burned (0 = off)

    # Funding (automatic swap + send). The funding wallet only ever holds ~one day's pool.
    funding_key: str = ""
    feeder_key: str = ""  # receives the 40% creator-fee split on Montra; keeper forwards it to DailyPool
    montra_fee_contract: str = ""   # Montra contract the feeder claims its fee share from
    montra_claim_secs: int = 21600
    auto_fund: bool = True
    auto_core_deposit: bool = False  # HyperEVM HYPE -> HyperCore spot; enable after a test send
    hyperevm_rpc: str = "https://rpc.hyperliquid.xyz/evm"
    fund_check_secs: int = 300
    # Elysium -> HyperEVM fast bridge via Enso (replaces the manual daily bridge)
    enso_api_key: str = ""
    auto_bridge: bool = False
    bridge_max_fee_bps: int = 100      # refuse routes costing more than 1%
    bridge_min_hype: float = 0.1       # don't bother bridging less than this

    # Service
    db_path: str = "/data/echo.db"
    port: int = 8080
    reconcile_secs: int = 60
    agent_sync_secs: int = 60
    activity_flush_secs: int = 900
    min_profit_usd: float = 25.0
    slippage: float = 0.01
    distribute_hour_utc: int = 0
    admin_token: str = ""
    dry_run: bool = True


def _risk(v: str) -> int | None:
    """POOL_RISK: 0 Conservative, 1 Balanced, 2 Degen; empty or 'off' keeps each agent's own tier."""
    v = (v or "").strip().lower()
    if v in ("", "off", "none"):
        return None
    r = int(v)
    if r not in (0, 1, 2):
        raise ValueError("POOL_RISK must be 0, 1, 2 or off")
    return r


def _id_or_all(v: str) -> int | None:
    """POOL_RISK_UNTIL: the last agent id POOL_RISK applies to; empty or 'all' applies it to every pool agent."""
    v = (v or "").strip().lower()
    return None if v in ("", "all") else int(v)


def _pct_or_off(v: str) -> float | None:
    """POOL_TP_PCT: a price move in %, or empty / 'off' / 0 for none."""
    v = (v or "").strip().lower()
    if v in ("", "off", "none", "0"):
        return None
    x = float(v)
    if not 0.5 <= x <= 90:
        raise ValueError("POOL_TP_PCT must be between 0.5 and 90, or off")
    return x


def load(require_chain: bool = True) -> Config:
    get = _req if require_chain else (lambda n: _opt(n, ""))
    return Config(
        elysium_rpc=get("ELYSIUM_RPC_URL"),
        chain_id=int(_opt("ELYSIUM_CHAIN_ID", "99901")),
        registry=get("REGISTRY_ADDRESS"),
        pool=get("POOL_ADDRESS"),
        router=get("ROUTER_ADDRESS"),
        splitter=get("SPLITTER_ADDRESS"),
        operator_key=get("OPERATOR_KEY"),
        hl_testnet=_bool("HL_TESTNET", "false"),
        hl_agent_keys={k.lower(): v for k, v in json.loads(_opt("HL_AGENT_KEYS", "{}")).items()},
        hl_account_keys={k.lower(): v for k, v in json.loads(_opt("HL_ACCOUNT_KEYS", "{}")).items()},
        keystore_secret=_opt("KEYSTORE_SECRET", ""),
        seal_public_key=_opt("SEAL_PUBLIC_KEY", ""),
        auto_onboard=_bool("AUTO_ONBOARD", "true"),
        buyback_wallet=_opt("BUYBACK_WALLET", ""),
        echo_token=_opt("ECHO_TOKEN", "0xa36d9618b15ea34e6bd116c820793fa697e13777"),
        public_url=_opt("PUBLIC_URL", _opt("KEEPER_URL", "")),
        x402_sell=_bool("X402_SELL", "true"),
        base_payments=_bool("BASE_PAYMENTS", "true"),
        base_rpc_url=_opt("BASE_RPC_URL", "https://mainnet.base.org"),
        base_topup_usd=float(_opt("BASE_TOPUP_USD", "3")),
        pool_risk=_risk(_opt("POOL_RISK", "1")),
        pool_risk_until=_id_or_all(_opt("POOL_RISK_UNTIL", "16")),
        pool_tp_pct=_pct_or_off(_opt("POOL_TP_PCT", "8")),
        pool_payments=_bool("POOL_PAYMENTS", "false"),
        pool_pay_daily_usd=float(_opt("POOL_PAY_DAILY_USD", "0.25")),
        pool_pay_per_usd=float(_opt("POOL_PAY_PER_USD", "0.05")),
        pool_pay_services=json.loads(_opt("POOL_PAY_SERVICES", "[]")),
        hl_pool_pay_keys={k.lower(): v for k, v in json.loads(_opt("HL_POOL_PAY_KEYS", "{}")).items()},
        dev_wallet=_opt("DEV_WALLET", ""),
        anthropic_api_key=_opt("ANTHROPIC_API_KEY", ""),
        backrooms_model=_opt("BACKROOMS_MODEL", "claude-haiku-5-5"),
        backrooms_daily_posts=int(_opt("BACKROOMS_DAILY_POSTS", "40")),
        chat=_bool("CHAT", "true"),
        chat_model=_opt("CHAT_MODEL", "claude-sonnet-5-5"),
        chat_daily_per_holder=int(_opt("CHAT_DAILY_PER_HOLDER", "60")),
        chat_daily_total=int(_opt("CHAT_DAILY_TOTAL", "1500")),
        chat_web_search=_bool("CHAT_WEB_SEARCH", "true"),
        site_url=_opt("SITE_URL", "https://echolabs.app").rstrip("/"),
        buybacks=_bool("BUYBACKS", "false"),
        buyback_key=_opt("BUYBACK_KEY", ""),
        buyback_contract=_opt("BUYBACK_CONTRACT", ""),
        buyback_max_hype=float(_opt("BUYBACK_MAX_HYPE", "2")),
        buyback_min_hype=float(_opt("BUYBACK_MIN_HYPE", "0.02")),
        buyback_keep_hype=float(_opt("BUYBACK_KEEP_HYPE", "0.02")),
        buyback_buys_per_day=int(_opt("BUYBACK_BUYS_PER_DAY", "8")),
        pool_burn_bps=int(_opt("POOL_BURN_BPS", "3000")),
        copy_fresh_only=_opt("COPY_FRESH_ONLY", "true").lower() in ("1", "true", "yes"),
        copy_workers=max(1, min(32, int(_opt("COPY_WORKERS", "4")))),
        copy_min_bump=_bool("COPY_MIN_BUMP", "true"),
        copy_catch_up=_bool("COPY_CATCH_UP", "true"),
        paper_lab=_opt("PAPER_LAB", "true").lower() in ("1", "true", "yes"),
        ai_lab=_opt("AI_LAB", "true").lower() in ("1", "true", "yes"),
        ai_lab_every_min=max(15, int(_opt("AI_LAB_EVERY_MIN", "60"))),
        ai_lab_model=_opt("AI_LAB_MODEL", ""),
        telegram_bot_token=_opt("TELEGRAM_BOT_TOKEN", ""),
        telegram_dump_pct=float(_opt("TELEGRAM_DUMP_PCT", "3")),
        telegram_dump_mins=int(_opt("TELEGRAM_DUMP_MINS", "60")),
        telegram_daily_hour_utc=int(_opt("TELEGRAM_DAILY_HOUR_UTC", "14")) % 24,
        telegram_move_min_usd=float(_opt("TELEGRAM_MOVE_MIN_USD", "1000")),
        funding_key=_opt("FUNDING_KEY", ""),
        feeder_key=_opt("FEEDER_KEY", ""),
        montra_fee_contract=_opt("MONTRA_FEE_CONTRACT", ""),
        montra_claim_secs=int(_opt("MONTRA_CLAIM_SECS", "21600")),
        auto_fund=_bool("AUTO_FUND", "true"),
        auto_core_deposit=_bool("AUTO_CORE_DEPOSIT", "false"),
        hyperevm_rpc=_opt("HYPEREVM_RPC_URL", "https://rpc.hyperliquid.xyz/evm"),
        fund_check_secs=int(_opt("FUND_CHECK_SECS", "300")),
        enso_api_key=_opt("ENSO_API_KEY", ""),
        auto_bridge=_bool("AUTO_BRIDGE", "false"),
        bridge_max_fee_bps=int(_opt("BRIDGE_MAX_FEE_BPS", "100")),
        bridge_min_hype=float(_opt("BRIDGE_MIN_HYPE", "0.1")),
        db_path=_opt("DB_PATH", "/data/echo.db"),
        port=int(_opt("PORT", "8080")),
        reconcile_secs=int(_opt("RECONCILE_SECS", "60")),
        agent_sync_secs=int(_opt("AGENT_SYNC_SECS", "60")),
        activity_flush_secs=int(_opt("ACTIVITY_FLUSH_SECS", "900")),
        min_profit_usd=float(_opt("MIN_PROFIT_USD", "25")),
        slippage=float(_opt("SLIPPAGE", "0.01")),
        distribute_hour_utc=int(_opt("DISTRIBUTE_HOUR_UTC", "0")),
        admin_token=_opt("ADMIN_TOKEN", ""),
        dry_run=_bool("DRY_RUN", "true"),
    )
