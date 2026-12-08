"""Configuration — YAML + env (POLYBOT5M_ prefix)."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import yaml
from pydantic import BaseModel, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from dotenv import load_dotenv

from polybot5m.constants import PUSD_ADDRESS, SIGNATURE_TYPE_POLY_1271


class BotSleepConfig(BaseModel):
    """UTC sleep windows — bot idles between slugs (no new monitor cycles)."""

    enabled: bool = False
    timezone: str = "UTC"
    log_interval_s: float = 60.0
    # mon … sun → list of [start, end) pairs as "HH:MM" strings; "24:00" = end of UTC day.
    windows: dict[str, list[list[str]]] = {}


class BotConfig(BaseModel):
    dry_run: bool = True
    paper_trading: bool = False  # Skip redeem (no on-chain redeem).
    paper_starting_usdc: float = 3000.0
    paper_fee_bps: float = 0.0
    # Paper: delay before settled balance reflects a fill (like chain/CLOB lag).
    paper_settlement_delay_min_s: float = 0.5
    paper_settlement_delay_max_s: float = 2.0
    # Paper: fraction of order size that settles (FAK uses fak_* if set).
    paper_partial_fill_fraction_min: float = 0.5
    paper_partial_fill_fraction_max: float = 1.0
    paper_fak_partial_fill_fraction_min: float | None = None
    paper_fak_partial_fill_fraction_max: float | None = None
    # Paper: SELL limit orders settle after this many monitor poll ticks (shared session).
    paper_sell_limit_settle_ticks: int = 2
    log_level: str = "INFO"
    log_file: str = ""
    log_append: bool = False
    log_timestamp_name: bool = False
    sleep: BotSleepConfig = BotSleepConfig()


class ApiConfig(BaseModel):
    gamma_url: str = "https://gamma-api.polymarket.com"
    clob_url: str = "https://clob.polymarket.com"
    ws_url: str = "wss://ws-subscriptions-clob.polymarket.com"


class ExecutionConfig(BaseModel):
    """Builder-relayer config for redeem operations."""
    balance_epsilon: float = 0.01
    enabled: bool = False
    api_key: str = ""
    api_secret: str = ""
    api_passphrase: str = ""
    private_key: str = ""
    funder: str = ""
    chain_id: int = 137
    signature_type: int = SIGNATURE_TYPE_POLY_1271
    auto_deploy_deposit_wallet: bool = True
    rpc_url: str = "https://polygon-mainnet.g.alchemy.com/v2/XwoKGTuXJtL-R8bVNwO3N"
    # When true, derive L2 API creds from private key (requires network). Set false and set API_* if offline.
    derive_clob_api_creds: bool = True
    # Builder relayer: when >0, advance first-try cred every N seconds (UTC) over the pool (split + redeem). 0 = off.
    builder_cred_rotation_seconds: float = 0.0
    # If true, add market_index to the rotation offset so parallel markets prefer different keys in the same window.
    builder_cred_rotation_stagger_markets: bool = False
    # V2 collateral (pUSD); used for splitPosition + redeemPositions.
    collateral_token: str = PUSD_ADDRESS
    builder_code: str = ""
    # Optional override; empty = constants.CTF_COLLATERAL_ADAPTER_ADDRESS (May 2026 redeploy)
    ctf_collateral_adapter: str = ""
    neg_risk_ctf_collateral_adapter: str = ""


class MarketTarget(BaseModel):
    """A single market+epoch to run."""
    symbol: str
    epoch: str


class ChainlinkConfig(BaseModel):
    """Chainlink Data Streams credentials + TWAP feed IDs.

    Prefer env overrides (never commit secrets):
      POLYBOT5M_PRICE_FEED__CHAINLINK__STREAMS_USER_ID
      POLYBOT5M_PRICE_FEED__CHAINLINK__STREAMS_SECRET
      CHAINLINK_CLIENT_ID / CHAINLINK_CLIENT_SECRET (aliases)
    Feed IDs from https://data.chain.link/streams (search ``TWAP: 30s`` / ``60s``).
    """

    streams_user_id: str = ""
    streams_secret: str = ""
    candlestick_api_key: str = ""
    # asset → feed ID for 30s / 60s TWAP windows
    twap_30s_feed_ids: dict[str, str] = {}
    twap_60s_feed_ids: dict[str, str] = {}
    # asset → mid/ref price feed ID (display-only cl_* lines; NOT TWAP)
    mid_price_feed_ids: dict[str, str] = {}
    rest_url: str = "https://api.dataengine.chain.link"
    ws_url: str = "wss://ws.dataengine.chain.link"
    poll_interval_s: float = 1.0
    # Prefer Data Streams WebSocket; REST polls while WS is down/stale.
    prefer_ws: bool = True
    # Seconds without a TWAP tick before runtime failover to the other provider.
    failover_stale_s: float = 25.0


class PriceFeedConfig(BaseModel):
    """Strike from Polymarket priceToBeat; live resolution price from TWAP / exchange."""

    # Strike: polymarket = UI priceToBeat; binance = kline open at epoch (fallback).
    provider: str = "polymarket"
    chainlink: ChainlinkConfig = ChainlinkConfig()
    # Live resolution / spot for [STRIKE_SPOT]:
    #   polymarket_rtds — Polymarket RTDS TWAP relay (matches UI Current Price)
    #   chainlink_twap  — Chainlink Data Streams TWAP (5m/15m→60s; real TWAP feed IDs)
    #   binance         — Binance ticker (legacy snapshot-style monitoring)
    spot_provider: str = "polymarket_rtds"
    # USD offset subtracted from raw exchange spot before spot_minus_strike (binance only).
    spot_difference_delta_usd: float = 0.0
    spot_difference_delta_usd_btc: float = 0.0
    spot_difference_delta_usd_eth: float = 0.0
    spot_difference_delta_usd_sol: float = 0.0
    spot_difference_delta_usd_xrp: float = 0.0
    spot_difference_delta_usd_doge: float = 0.0
    spot_difference_delta_usd_hype: float = 0.0
    spot_difference_delta_usd_bnb: float = 0.0


@dataclass(frozen=True)
class StrikeSpotContext:
    """Strike + live price feed context for [STRIKE_SPOT] during monitor."""

    symbol: str
    epoch_start_unix: int
    interval_secs: int
    strike_provider: str
    market_slug: str = ""
    spot_provider: str = "chainlink_twap"
    spot_difference_delta_usd: float = 0.0
    spot_difference_delta_usd_btc: float = 0.0
    spot_difference_delta_usd_eth: float = 0.0
    spot_difference_delta_usd_sol: float = 0.0
    spot_difference_delta_usd_xrp: float = 0.0
    spot_difference_delta_usd_doge: float = 0.0
    spot_difference_delta_usd_hype: float = 0.0
    spot_difference_delta_usd_bnb: float = 0.0
    chainlink_user_id: str = ""
    chainlink_secret: str = ""
    chainlink_candlestick_api_key: str = ""
    chainlink_twap_30s_feed_ids: dict[str, str] | None = None
    chainlink_twap_60s_feed_ids: dict[str, str] | None = None
    chainlink_rest_url: str = "https://api.dataengine.chain.link"
    chainlink_ws_url: str = "wss://ws.dataengine.chain.link"
    chainlink_poll_interval_s: float = 1.0
    chainlink_prefer_ws: bool = True
    twap_failover_stale_s: float = 25.0
    twap_window_seconds: int = 30


class BacktestRiskConfig(BaseModel):
    """Optional stress on execution-time books (near resolution)."""

    spread_widen_seconds_before_end: float = 30.0
    # Effective bid shrink: multiply top-of-book sizes by this factor when inside window (simulates widening).
    spread_widen_depth_mult: float = 0.55
    liquidity_eviction_probability: float = 0.05
    # Fraction of top-level size removed when eviction fires.
    eviction_size_fraction: float = 0.35
    # Rare: no bid liquidity at execution (failed exit attempt).
    no_exit_liquidity_probability: float = 0.02


class BacktestSimulationConfig(BaseModel):
    """Realistic execution simulation for historical replay (nearest to live trading)."""

    enabled: bool = False
    latency_ms_min: float = 50.0
    latency_ms_max: float = 500.0
    # Taker-style fee on notional proceeds (Polymarket varies; 0 = off).
    fee_bps: float = 0.0
    # Bernoulli: limit order reaches matching engine and fills (rest = no fill this attempt).
    limit_order_fill_probability: float = 0.92
    # If True, treat each sell as aggressive (walk book); if False, still walk book but limit fill prob applies.
    market_style_sell: bool = True
    random_seed: int | None = 42
    risk: BacktestRiskConfig = BacktestRiskConfig()


class BacktestRootConfig(BaseModel):
    """Nested under `backtest:` in YAML."""

    simulation: BacktestSimulationConfig = BacktestSimulationConfig()
    # Hedge in replay: use bid/ask gates only (no strike vs chain spot cycles). Live trading ignores this.
    hedge_without_chain_compare: bool = True
    # Replay: when strike/spot are absent, do not apply sell_min_strike_spot_diff_usd (book-only sells).
    sell_without_strike_spot_margin: bool = True
    # Tee backtest stdout/stderr to file (same behavior as bot.log_file; empty = off).
    log_file: str = ""
    log_append: bool = False
    log_timestamp_name: bool = True


class LiquidityMakerConfig(BaseModel):
    """Split -> monitor order book -> redeem."""

    # CTF splitPosition: pUSD -> equal YES + NO shares (1 share ≈ 1 unit notional).
    split_enabled: bool = False
    split_delay_seconds_after_epoch_start: float = 3.0
    split_collateral_usdc: float = 5.0
    # Deposit-wallet relayer allowlist blocks approve(V2 adapter); pre-approve pUSD off-bot.
    split_approve_first: bool = False
    # auto | deposit_wallet | safe — safe uses Gnosis Safe + RelayClient.execute (Polymarket SDK).
    split_relayer_mode: str = "auto"
    # When allowance is low, submit approve in its own WALLET tx before split (deposit_wallet mode).
    split_submit_approve_separately: bool = True
    # Seconds after split tx before CLOB update_balance_allowance (CONDITIONAL).
    split_clob_balance_sync_delay_s: float = 3.0
    # Startup batch: merge equal YES+NO sets back to pUSD for merge_slugs (see merge_enabled).
    merge_enabled: bool = False
    merge_slugs: list[str] = []
    merge_delay_between_slugs_s: float = 2.0
    # When false, skip on-chain redeem after the monitor phase.
    redeem_enabled: bool = False
    # When true, each market schedules redeem as an async task after monitor phase.
    # run_all_markets awaits all scheduled redeems before returning summaries.
    redeem_async_enabled: bool = False
    redeem_delay_seconds: int = 120
    # After epoch_end + redeem_delay: btc=0, eth=+gap, sol=+2*gap, xrp=+3*gap (serial relayer queue).
    redeem_per_symbol_gap_seconds: float = 10.0
    redeem_retry_delay_seconds: float = 10.0
    redeem_max_retries: int = 5
    stagger_delay_seconds: int = 5
    export_dir: str = "exports"
    cycles: int = 0
    # Seconds between monitor ticks; each tick REST-polls YES/NO CLOB /book.
    monitor_poll_interval_s: float = 0.2
    # REST /book timeout per poll.
    monitor_rest_book_timeout_s: float = 3.0
    # Max seconds for on-chain/CLOB balance refresh during monitor (exceed → skip, use last rem_*).
    monitor_balance_refresh_timeout_s: float = 3.0
    # Min seconds between user-trade-triggered balance refreshes (avoids RPC spam every tick).
    monitor_balance_force_refresh_min_s: float = 1.0
    # Merged wave: wait this long per symbol; print partial wave if some symbols are slow.
    monitor_wave_collect_timeout_s: float = 3.0
    # Authenticated CLOB user channel (orders/trades) per market condition_id.
    monitor_user_ws_enabled: bool = False
    # Poll YES/NO wallet balances via CLOB SDK during monitor (0 = off).
    monitor_balance_poll_interval_s: float = 0.0
    monitor_log_interval_s: float = 1.0
    # In the last N seconds before epoch end, log every monitor tick ([MARKET_TICK]).
    monitor_verbose_seconds_before_end: float = 5.0
    # Log market target (strike) and spot every N seconds (0 = off). Implies spot feed + strike fetch for this market.
    log_strike_spot_interval_s: float = 0.0
    # Append Chainlink mid/ref spot (🟢cl_btc=…) under each [STRIKE_SPOT] line (display only; TWAP stays primary).
    chainlink_spot_log_enabled: bool = True
    # Append Coinbase ticker (🪙cb_btc=…, 💰d_cb_btc, 💰cb_btc_minus_twap_60s) under the Chainlink line (display only).
    coinbase_spot_log_enabled: bool = True
    # STRIKE_SPOT: difference_rate = sms / mean(sms) over this many seconds (0 = off).
    spot_minus_strike_difference_rate_lookback_s: float = 3.0
    # After redeem, poll public order books for this many seconds (0 = off).
    post_redeem_monitor_seconds: float = 0.0

    # NDJSON log of phases + monitor ticks. Empty = off.
    trading_process_jsonl: str = ""
    # full = INFLUENCE/MONITOR ticks + cycle events; trades = BUY/SELL fills only (compact).
    trading_process_log_mode: str = "trades"
    # 0 = log every poll; >0 = min seconds between MONITOR_TICK lines (reduces file size). Used when mode=full.
    trading_process_log_interval_s: float = 0.0
    # Echo compact [TRADING_PROCESS] lines to stdout when trading_process_jsonl is set.
    trading_process_log_stdout: bool = False
    # Track opposite best_bid min/max across the cycle.
    opposite_bid_history_enabled: bool = False

    # Buy1 (reversal): last N seconds of BTC 5m — opposite-sign TWAP vs spot + rising ask.
    buy1_enabled: bool = False
    buy1_t_minus_max_s: float = 60.0
    buy1_t_minus_min_s: float = 0.0
    buy1_spot_abs_max: float = 30.0
    buy1_twap_vs_spot_mult: float = 2.0
    buy1_lookback_ticks: int = 10
    buy1_min_best_ask: float = 0.65
    buy1_max_best_ask: float = 0.50
    buy1_limit_price: float = 0.99
    buy1_size_shares: float = 5.0
    buy1_max_buys_per_slug: int = 1
    buy1_symbol: str = "btc"
    buy1_epoch: str = "5m"
    # Pre-sign YES/NO buys at slug start; post on Buy1/Risk1/Risk3, sell presign after Buy1.
    buy1_presign_enabled: bool = True

    # Buy2: last N seconds — 3 consecutive best_ask up-moves (4 samples) and last ask >= floor.
    buy2_enabled: bool = False
    buy2_t_minus_max_s: float = 5.0
    buy2_t_minus_min_s: float = 0.0
    buy2_rising_ticks: int = 3
    buy2_min_best_ask: float = 0.6
    buy2_limit_price: float = 0.99
    buy2_size_shares: float = 50.0
    buy2_max_buy2s_per_slug: int = 1
    buy2_symbol: str = "btc"
    buy2_epoch: str = "5m"

    # Risk1: after successful Buy1, hedge opposite side on Coinbase tick delta + ask gate.
    risk1_enabled: bool = False
    risk1_d_cb_btc_threshold: float = 2.5
    risk1_opposite_ask_min: float = 0.08
    risk1_limit_price: float = 0.99
    risk1_symbol: str = "btc"
    risk1_epoch: str = "5m"

    # Risk2: after Buy1 fill, sell when bought-side best_bid stays below threshold.
    risk2_enabled: bool = False
    risk2_bid_max: float = 0.5
    risk2_low_bid_ticks: int = 2
    risk2_limit_price: float = 0.01
    risk2_symbol: str = "btc"
    risk2_epoch: str = "5m"

    # Risk3: after Buy1, hedge opposite when d_cb_btc crosses scaled cl_twap threshold.
    risk3_enabled: bool = False
    risk3_cl_twap_scale: float = 0.5
    risk3_opposite_ask_min: float = 0.06
    risk3_limit_price: float = 0.99
    risk3_symbol: str = "btc"
    risk3_epoch: str = "5m"

    # Buy3: late ask-band entry (default 100s–90s); pick higher ask if both sides qualify.
    buy3_enabled: bool = False
    buy3_t_minus_max_s: float = 100.0
    buy3_t_minus_min_s: float = 90.0
    buy3_min_best_ask: float = 0.6
    buy3_max_best_ask: float = 0.9
    buy3_limit_price: float = 0.99
    buy3_size_shares: float = 50.0
    buy3_max_buy3s_per_slug: int = 1
    buy3_symbol: str = "btc"
    buy3_epoch: str = "5m"
    buy3_spot_cl_compare_enabled: bool = False
    buy3_spot_cl_threshold_yes: float = 1.0
    buy3_spot_cl_threshold_no: float = -1.0

    # Sell1: after successful Buy3, hedge opposite side on Coinbase tick delta + ask gate.
    sell1_enabled: bool = False
    sell1_d_cb_btc_threshold: float = 2.5
    sell1_opposite_ask_min: float = 0.08
    sell1_limit_price: float = 0.99
    sell1_symbol: str = "btc"
    sell1_epoch: str = "5m"

    # Sell2: after Buy3 fill, sell when bought-side best_bid stays below threshold.
    sell2_enabled: bool = False
    sell2_bid_max: float = 0.5
    sell2_low_bid_ticks: int = 2
    sell2_limit_price: float = 0.01
    sell2_symbol: str = "btc"
    sell2_epoch: str = "5m"

    # After each BTC slug: log SLUG_NEXT_PREDICTION for the following 5m window.
    next_slug_prediction_enabled: bool = False
    next_slug_prediction_min_strength: float = 3.0
    # ~120s into current slug: log SLUG_EARLY_TICK + SLUG_PREDICTION (ns_mrs_v3).
    slug_early_prediction_enabled: bool = True
    slug_early_prediction_min_strength: float = 1.5
    slug_early_prediction_min_spot_btc: float = 15.0
    # ~120s into 5m slug (t_minus = 300 - 120 = 180).
    slug_early_prediction_t_minus_min: float = 180.0
    slug_early_prediction_t_minus_max: float = 183.0
    # When bot joins mid-slug: predict on first tick if t_minus is still above this (seconds).
    slug_early_prediction_late_join_enabled: bool = True
    slug_early_prediction_t_minus_late_min: float = 40.0
    slug_prediction_model: str = "ns_mrs_v3"
    epoch: str = "5m"
    symbols: list[str] = []
    markets: list[MarketTarget] = []

    @model_validator(mode="after")
    def _symbols_to_markets(self) -> LiquidityMakerConfig:
        # Prefer explicit markets: (symbol, epoch) pairs for multi-epoch runs.
        if self.markets:
            self.markets = [
                MarketTarget(
                    symbol=str(m.symbol).strip().lower(),
                    epoch=str(m.epoch).strip().lower(),
                )
                for m in self.markets
                if str(getattr(m, "symbol", "") or "").strip()
                and str(getattr(m, "epoch", "") or "").strip()
            ]
            return self
        if self.symbols:
            self.markets = [
                MarketTarget(symbol=str(s).strip().lower(), epoch=self.epoch)
                for s in self.symbols
                if str(s).strip()
            ]
        return self


class Settings(BaseSettings):
    bot: BotConfig = BotConfig()
    api: ApiConfig = ApiConfig()
    execution: ExecutionConfig = ExecutionConfig()
    liquidity_maker: LiquidityMakerConfig = LiquidityMakerConfig()
    price_feed: PriceFeedConfig = PriceFeedConfig()
    backtest: BacktestRootConfig = BacktestRootConfig()

    model_config = SettingsConfigDict(
        env_prefix="POLYBOT5M_",
        env_nested_delimiter="__",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # YAML is passed via init_settings; .env / process env must win for secrets and wallet flags.
        return env_settings, dotenv_settings, init_settings, file_secret_settings


def load_config(path: str = "config/default.yaml") -> Settings:
    config_path = Path(path).resolve()
    for base in (config_path.parent.parent, config_path.parent, Path.cwd()):
        env_file = base / ".env"
        if env_file.is_file():
            load_dotenv(dotenv_path=str(env_file), override=True)
            break
    load_dotenv(override=True)
    data: dict = {}
    if config_path.exists():
        with open(config_path) as f:
            data = yaml.safe_load(f) or {}
    return Settings(**data)
