use anyhow::{Context, Result};
use polymarket_client_sdk_v2::clob::types::{OrderType, SignatureType};
use polymarket_client_sdk_v2::types::B256;
use std::str::FromStr;
use regex::Regex;
use std::env;

use super::copy_strategy::{CopyStrategy, CopyStrategyConfig, parse_tiered_multipliers};
use super::market_filter::MarketCopyFilter;

/// Polymarket account wallet type for CLOB auth (`WALLET_TYPE`).
///
/// Maps to CLOB `signature_type` / SDK [`SignatureType`]. See
/// https://docs.polymarket.com/trading/wallets-auth#wallet-types
///
/// `Auto` (default when unset) uses on-chain bytecode to choose EOA vs Gnosis Safe.
/// Deposit Wallet cannot be auto-detected — set `WALLET_TYPE=DEPOSIT_WALLET` explicitly.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum WalletType {
    #[default]
    Auto,
    Eoa,
    Proxy,
    GnosisSafe,
    DepositWallet,
}

impl WalletType {
    /// Parse `WALLET_TYPE` (case-insensitive names, aliases, or numeric 0–3). Empty/`AUTO` → Auto.
    pub fn parse(raw: &str) -> Result<Self> {
        match raw.trim().to_ascii_uppercase().as_str() {
            "" | "AUTO" => Ok(WalletType::Auto),
            "EOA" | "0" => Ok(WalletType::Eoa),
            "PROXY" | "POLY_PROXY" | "1" => Ok(WalletType::Proxy),
            "GNOSIS_SAFE" | "SAFE" | "2" => Ok(WalletType::GnosisSafe),
            "DEPOSIT_WALLET" | "DEPOSIT" | "POLY1271" | "3" => Ok(WalletType::DepositWallet),
            other => anyhow::bail!(
                "Invalid WALLET_TYPE {:?}. Use AUTO, EOA, PROXY, GNOSIS_SAFE, or DEPOSIT_WALLET (or 0–3).",
                other
            ),
        }
    }

    /// Human-readable label for logs.
    pub fn display_name(self) -> &'static str {
        match self {
            WalletType::Auto => "AUTO",
            WalletType::Eoa => "EOA (Externally Owned Account)",
            WalletType::Proxy => "Proxy Wallet (Magic/email)",
            WalletType::GnosisSafe => "Gnosis Safe",
            WalletType::DepositWallet => "Deposit Wallet (Poly1271)",
        }
    }

    /// Explicit types map to a CLOB signature type. `Auto` returns `None` (resolve via RPC).
    pub fn signature_type(self) -> Option<SignatureType> {
        match self {
            WalletType::Auto => None,
            WalletType::Eoa => Some(SignatureType::Eoa),
            WalletType::Proxy => Some(SignatureType::Proxy),
            WalletType::GnosisSafe => Some(SignatureType::GnosisSafe),
            WalletType::DepositWallet => Some(SignatureType::Poly1271),
        }
    }
}

/// How the bot discovers trades to copy: Polymarket RTDS WebSocket vs pending-tx mempool (e.g. Alchemy).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum TradeMonitorMode {
    #[default]
    Rtds,
    Mempool,
}

impl TradeMonitorMode {
    pub fn parse(s: &str) -> Self {
        match s.trim().to_ascii_uppercase().as_str() {
            "MEMPOOL" => TradeMonitorMode::Mempool,
            _ => TradeMonitorMode::Rtds,
        }
    }
}

/// Mempool WebSocket: Alchemy uses `alchemy_pendingTransactions`; QuickNode (and most nodes) use
/// standard `eth_subscribe("newPendingTransactions", true)` for full pending tx objects.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Default)]
pub enum MempoolWsProvider {
    #[default]
    Alchemy,
    QuickNode,
}

impl MempoolWsProvider {
    pub fn parse(raw: &str) -> Self {
        match raw.trim().to_ascii_uppercase().as_str() {
            "QUICKNODE" | "QN" | "STANDARD" | "GETH" | "GENERIC" => MempoolWsProvider::QuickNode,
            "ALCHEMY" | "" => MempoolWsProvider::Alchemy,
            other => {
                eprintln!(
                    "⚠️  Unknown MEMPOOL_WS_PROVIDER {:?} — use ALCHEMY or QUICKNODE. Using ALCHEMY.",
                    other
                );
                MempoolWsProvider::Alchemy
            }
        }
    }
}

/// Parse `CLOB_ORDER_TYPE` (FOK, GTC, FAK, GTD). Default FOK. Invalid values log a warning and fall back to FOK.
fn parse_clob_order_type() -> OrderType {
    let raw = env::var("CLOB_ORDER_TYPE").unwrap_or_else(|_| "FOK".to_string());
    let u = raw.trim().to_uppercase();
    match u.as_str() {
        "GTC" => OrderType::GTC,
        "FOK" => OrderType::FOK,
        "FAK" => OrderType::FAK,
        "GTD" => OrderType::GTD,
        _ => {
            eprintln!(
                "⚠️  Unknown CLOB_ORDER_TYPE {:?} — use FOK, GTC, FAK, or GTD. Using FOK.",
                raw.trim()
            );
            OrderType::FOK
        }
    }
}

/// Parse optional `FIXED_ORDER_PRICE` (exclusive open interval `(0, 1)`). Empty/unset → `None`.
pub fn parse_fixed_order_price_str(raw: Option<&str>) -> Result<Option<f64>> {
    let Some(s) = raw.map(str::trim).filter(|s| !s.is_empty()) else {
        return Ok(None);
    };
    let v: f64 = s.parse().context("Invalid FIXED_ORDER_PRICE")?;
    if !v.is_finite() || !(v > 0.0 && v < 1.0) {
        anyhow::bail!(
            "FIXED_ORDER_PRICE must be a finite value in (0, 1), e.g. 0.99; got {}",
            s
        );
    }
    Ok(Some(v))
}

fn parse_fixed_order_price() -> Result<Option<f64>> {
    parse_fixed_order_price_str(env::var("FIXED_ORDER_PRICE").ok().as_deref())
}

fn parse_max_order_size_tokens() -> Result<f64> {
    if let Ok(v) = env::var("MAX_ORDER_SIZE_TOKENS") {
        return v
            .parse::<f64>()
            .context("Invalid MAX_ORDER_SIZE_TOKENS");
    }
    if let Ok(v) = env::var("MAX_ORDER_SIZE_USD") {
        eprintln!(
            "⚠️  MAX_ORDER_SIZE_USD is deprecated; use MAX_ORDER_SIZE_TOKENS (value interpreted as max outcome tokens)."
        );
        return v.parse::<f64>().context("Invalid MAX_ORDER_SIZE_USD");
    }
    Ok(100.0)
}

fn parse_min_order_size_tokens() -> Result<f64> {
    if let Ok(v) = env::var("MIN_ORDER_SIZE_TOKENS") {
        return v
            .parse::<f64>()
            .context("Invalid MIN_ORDER_SIZE_TOKENS");
    }
    if let Ok(v) = env::var("MIN_ORDER_SIZE_USD") {
        eprintln!(
            "⚠️  MIN_ORDER_SIZE_USD is deprecated; use MIN_ORDER_SIZE_TOKENS (value interpreted as min outcome tokens)."
        );
        return v.parse::<f64>().context("Invalid MIN_ORDER_SIZE_USD");
    }
    Ok(0.01)
}

#[derive(Debug, Clone)]
#[allow(dead_code)] // Some fields kept for backward compatibility or future use
pub struct Env {
    pub user_addresses: Vec<String>,
    pub proxy_wallet: String,
    /// CLOB wallet / signature type (`WALLET_TYPE`). Default Auto = EOA vs Safe via bytecode.
    pub wallet_type: WalletType,
    pub private_key: String,
    pub clob_http_url: String,
    pub clob_ws_url: String,
    pub fetch_interval: u64,
    pub too_old_timestamp: u64,
    pub retry_limit: u32,
    pub trade_multiplier: f64,
    pub copy_percentage: f64,
    pub copy_strategy_config: CopyStrategyConfig,
    pub request_timeout_ms: u64,
    pub network_retry_limit: u32,
    pub trade_aggregation_enabled: bool,
    pub trade_aggregation_window_seconds: u64,
    pub mongo_uri: String,
    pub rpc_url: String,
    pub auto_claim_enabled: bool,
    pub auto_claim_interval_ms: u64,
    pub db_cleanup_enabled: bool,
    pub usdc_contract_address: String,
    pub take_profit_percent: Option<f64>,
    pub stop_loss_percent: Option<f64>,
    pub tp_sl_check_interval_ms: u64,
    pub preview_mode: bool,
    /// CLOB time-in-force / order type for copy-trading orders (see `CLOB_ORDER_TYPE`).
    pub clob_order_type: OrderType,
    /// When set, copy BUY posts a resting GTC limit at this price (0–1 scale) instead of a market order.
    /// Env: `FIXED_ORDER_PRICE`. Sells are unchanged.
    pub fixed_order_price: Option<f64>,
    pub trade_monitor_mode: TradeMonitorMode,
    /// WebSocket URL for mempool monitoring (required when `TRADE_MONITOR_MODE=MEMPOOL`).
    pub mempool_wss_url: String,
    /// `ALCHEMY` (default) or `QUICKNODE` — controls `eth_subscribe` params (see `MEMPOOL_WS_PROVIDER`).
    pub mempool_ws_provider: MempoolWsProvider,
    /// Pending-tx `toAddress` filter contracts (comma-separated). Defaults to Polymarket CTF exchange routers.
    pub mempool_to_addresses: Vec<String>,
    pub mempool_ws_ping_timeout_ms: u64,
    /// Max allowed absolute gap between trader reference price and best ask per outcome share (0–1 scale).
    /// `0` disables the guard. Default `0.01` (one cent per share). Env: `COPY_PRICE_DRIFT_MAX`.
    pub copy_price_drift_max_abs: f64,
    /// Optional V2 builder attribution (`bytes32` from Polymarket Builder Profile). Env: `POLY_BUILDER_CODE`.
    pub poly_builder_code: Option<B256>,
    /// Which markets to copy (`BTC_5M_ENABLE`, …, `OTHER_ENABLE`). Defaults all enabled.
    pub market_copy_filter: MarketCopyFilter,
    /// When true, any trader SELL of a token dumps your full balance of that same token immediately.
    /// When false, sell size mirrors the trader's % of their position. Env: `SELL_ALL_ON_TRADER_SELL`.
    pub sell_all_on_trader_sell: bool,
    /// Log real fills via CLOB user WebSocket (`matched_sz` / `matched_px` / `size_matched`).
    /// Env: `USER_FILL_LOG_ENABLED` (default true).
    pub user_fill_log_enabled: bool,
}

fn is_valid_ethereum_address(address: &str) -> bool {
    let re = Regex::new(r"^0x[a-fA-F0-9]{40}$").unwrap();
    re.is_match(address)
}

fn validate_required_env() -> Result<()> {
    let required = vec![
        "USER_ADDRESSES",
        "PROXY_WALLET",
        "PRIVATE_KEY",
        "CLOB_HTTP_URL",
        "CLOB_WS_URL",
        "MONGO_URI",
        "RPC_URL",
        "USDC_CONTRACT_ADDRESS",
    ];

    let mut missing = Vec::new();
    for key in &required {
        if env::var(key).is_err() {
            missing.push(*key);
        }
    }

    if !missing.is_empty() {
        eprintln!("\n❌ Configuration Error: Missing required environment variables\n");
        eprintln!("Missing variables: {}\n", missing.join(", "));
        eprintln!("🔧 Quick fix:");
        eprintln!("   1. Run the setup wizard: cargo run --bin setup");
        eprintln!("   2. Or manually create .env file with all required variables\n");
        eprintln!("📖 See docs/QUICK_START.md for detailed instructions\n");
        anyhow::bail!("Missing required environment variables: {}", missing.join(", "));
    }

    Ok(())
}

fn validate_addresses() -> Result<()> {
    if let Ok(proxy_wallet) = env::var("PROXY_WALLET") {
        if !is_valid_ethereum_address(&proxy_wallet) {
            eprintln!("\n❌ Invalid Wallet Address\n");
            eprintln!("Your PROXY_WALLET: {}", proxy_wallet);
            eprintln!("Expected format:    0x followed by 40 hexadecimal characters\n");
            eprintln!("Example: 0x742d35Cc6634C0532925a3b844Bc9e7595f0bEb0\n");
            anyhow::bail!("Invalid PROXY_WALLET address format: {}", proxy_wallet);
        }
    }

    if let Ok(usdc_address) = env::var("USDC_CONTRACT_ADDRESS") {
        if !is_valid_ethereum_address(&usdc_address) {
            eprintln!("\n❌ Invalid collateral token address (USDC_CONTRACT_ADDRESS)\n");
            eprintln!("Current value: {}", usdc_address);
            eprintln!(
                "CLOB V2 uses Polymarket USD (pUSD) as collateral — default: {}\n",
                default_pusd_address()
            );
            anyhow::bail!(
                "Invalid USDC_CONTRACT_ADDRESS format: {}",
                usdc_address
            );
        }
    }

    Ok(())
}

fn validate_numeric_config() -> Result<()> {
    let fetch_interval = env::var("FETCH_INTERVAL")
        .unwrap_or_else(|_| "1".to_string())
        .parse::<u64>()
        .context("Invalid FETCH_INTERVAL")?;
    if fetch_interval == 0 {
        anyhow::bail!("Invalid FETCH_INTERVAL: must be positive");
    }

    let retry_limit = env::var("RETRY_LIMIT")
        .unwrap_or_else(|_| "3".to_string())
        .parse::<u32>()
        .context("Invalid RETRY_LIMIT")?;
    if retry_limit < 1 || retry_limit > 10 {
        anyhow::bail!("Invalid RETRY_LIMIT: must be between 1 and 10");
    }

    let too_old_timestamp = env::var("TOO_OLD_TIMESTAMP")
        .unwrap_or_else(|_| "24".to_string())
        .parse::<u64>()
        .context("Invalid TOO_OLD_TIMESTAMP")?;
    if too_old_timestamp == 0 {
        anyhow::bail!("Invalid TOO_OLD_TIMESTAMP: must be positive");
    }

    let request_timeout = env::var("REQUEST_TIMEOUT_MS")
        .unwrap_or_else(|_| "10000".to_string())
        .parse::<u64>()
        .context("Invalid REQUEST_TIMEOUT_MS")?;
    if request_timeout < 1000 {
        anyhow::bail!("Invalid REQUEST_TIMEOUT_MS: must be at least 1000ms");
    }

    let network_retry_limit = env::var("NETWORK_RETRY_LIMIT")
        .unwrap_or_else(|_| "3".to_string())
        .parse::<u32>()
        .context("Invalid NETWORK_RETRY_LIMIT")?;
    if network_retry_limit < 1 || network_retry_limit > 10 {
        anyhow::bail!("Invalid NETWORK_RETRY_LIMIT: must be between 1 and 10");
    }

    if let Ok(raw) = env::var("COPY_PRICE_DRIFT_MAX") {
        let v: f64 = raw
            .parse()
            .context("Invalid COPY_PRICE_DRIFT_MAX (expected a number, e.g. 0.01)")?;
        if v < 0.0 || !v.is_finite() {
            anyhow::bail!(
                "COPY_PRICE_DRIFT_MAX must be non-negative and finite (use 0 to disable the guard)"
            );
        }
    }

    Ok(())
}

fn validate_urls() -> Result<()> {
    if let Ok(clob_http_url) = env::var("CLOB_HTTP_URL") {
        if !clob_http_url.starts_with("http") {
            eprintln!("\n❌ Invalid CLOB_HTTP_URL\n");
            eprintln!("Current value: {}", clob_http_url);
            eprintln!("Default value: https://clob.polymarket.com/\n");
            anyhow::bail!("Invalid CLOB_HTTP_URL: must be a valid HTTP/HTTPS URL");
        }
    }

    if let Ok(clob_ws_url) = env::var("CLOB_WS_URL") {
        if !clob_ws_url.starts_with("ws") {
            eprintln!("\n❌ Invalid CLOB_WS_URL\n");
            eprintln!("Current value: {}", clob_ws_url);
            eprintln!("Default value: wss://ws-subscriptions-clob.polymarket.com/ws\n");
            anyhow::bail!("Invalid CLOB_WS_URL: must be a valid WebSocket URL");
        }
    }

    if let Ok(rpc_url) = env::var("RPC_URL") {
        if !rpc_url.starts_with("http") {
            eprintln!("\n❌ Invalid RPC_URL\n");
            eprintln!("Current value: {}", rpc_url);
            eprintln!("Must start with: http:// or https://\n");
            anyhow::bail!("Invalid RPC_URL: must be a valid HTTP/HTTPS URL");
        }
    }

    if let Ok(mongo_uri) = env::var("MONGO_URI") {
        if !mongo_uri.starts_with("mongodb") {
            eprintln!("\n❌ Invalid MONGO_URI\n");
            eprintln!("Current value: {}", mongo_uri);
            eprintln!("Must start with: mongodb:// or mongodb+srv://\n");
            anyhow::bail!("Invalid MONGO_URI: must be a valid MongoDB connection string");
        }
    }

    Ok(())
}

fn parse_user_addresses(input: &str) -> Result<Vec<String>> {
    let trimmed = input.trim();
    
    // Check if it's JSON array format
    if trimmed.starts_with('[') && trimmed.ends_with(']') {
        let parsed: Vec<String> = serde_json::from_str(trimmed)
            .context("Invalid JSON format for USER_ADDRESSES")?;
        
        let addresses: Vec<String> = parsed
            .into_iter()
            .map(|addr| addr.to_lowercase().trim().to_string())
            .filter(|addr| !addr.is_empty())
            .collect();
        
        // Validate each address
        for addr in &addresses {
            if !is_valid_ethereum_address(addr) {
                eprintln!("\n❌ Invalid Trader Address in USER_ADDRESSES\n");
                eprintln!("Invalid address: {}", addr);
                eprintln!("Expected format: 0x followed by 40 hexadecimal characters\n");
                anyhow::bail!("Invalid Ethereum address in USER_ADDRESSES: {}", addr);
            }
        }
        
        return Ok(addresses);
    }
    
    // Otherwise treat as comma-separated
    let addresses: Vec<String> = trimmed
        .split(',')
        .map(|addr| addr.to_lowercase().trim().to_string())
        .filter(|addr| !addr.is_empty())
        .collect();
    
    // Validate each address
    for addr in &addresses {
        if !is_valid_ethereum_address(addr) {
            eprintln!("\n❌ Invalid Trader Address in USER_ADDRESSES\n");
            eprintln!("Invalid address: {}", addr);
            eprintln!("Expected format: 0x followed by 40 hexadecimal characters\n");
            anyhow::bail!("Invalid Ethereum address in USER_ADDRESSES: {}", addr);
        }
    }
    
    Ok(addresses)
}

fn parse_copy_strategy() -> Result<CopyStrategyConfig> {
    // Support legacy COPY_PERCENTAGE + TRADE_MULTIPLIER for backward compatibility
    let has_legacy_config = env::var("COPY_PERCENTAGE").is_ok() && env::var("COPY_STRATEGY").is_err();

    if has_legacy_config {
        eprintln!("⚠️  Using legacy COPY_PERCENTAGE configuration. Consider migrating to COPY_STRATEGY.");
        let copy_percentage = env::var("COPY_PERCENTAGE")
            .unwrap_or_else(|_| "10.0".to_string())
            .parse::<f64>()
            .context("Invalid COPY_PERCENTAGE")?;
        let trade_multiplier = env::var("TRADE_MULTIPLIER")
            .unwrap_or_else(|_| "1.0".to_string())
            .parse::<f64>()
            .context("Invalid TRADE_MULTIPLIER")?;
        let effective_percentage = copy_percentage * trade_multiplier;

        let mut config = CopyStrategyConfig {
            strategy: CopyStrategy::Percentage,
            copy_size: effective_percentage,
            max_order_size_tokens: parse_max_order_size_tokens()?,
            min_order_size_tokens: parse_min_order_size_tokens()?,
            max_position_size_usd: env::var("MAX_POSITION_SIZE_USD")
                .ok()
                .and_then(|v| v.parse::<f64>().ok()),
            max_daily_volume_usd: env::var("MAX_DAILY_VOLUME_USD")
                .ok()
                .and_then(|v| v.parse::<f64>().ok()),
            ..Default::default()
        };

        // Parse tiered multipliers if configured
        if let Ok(tiered_multipliers_str) = env::var("TIERED_MULTIPLIERS") {
            config.tiered_multipliers = Some(parse_tiered_multipliers(&tiered_multipliers_str)?);
            println!("✓ Loaded {} tiered multipliers", config.tiered_multipliers.as_ref().unwrap().len());
        } else if trade_multiplier != 1.0 {
            config.trade_multiplier = Some(trade_multiplier);
        }

        return Ok(config);
    }

    // Parse new copy strategy configuration
    let strategy_str = env::var("COPY_STRATEGY")
        .unwrap_or_else(|_| "PERCENTAGE".to_string())
        .to_uppercase();
    let strategy = match strategy_str.as_str() {
        "PERCENTAGE" => CopyStrategy::Percentage,
        "FIXED" => CopyStrategy::Fixed,
        "ADAPTIVE" => CopyStrategy::Adaptive,
        _ => CopyStrategy::Percentage,
    };

    let mut config = CopyStrategyConfig {
        strategy,
        copy_size: env::var("COPY_SIZE")
            .unwrap_or_else(|_| "10.0".to_string())
            .parse::<f64>()
            .context("Invalid COPY_SIZE")?,
        max_order_size_tokens: parse_max_order_size_tokens()?,
        min_order_size_tokens: parse_min_order_size_tokens()?,
        max_position_size_usd: env::var("MAX_POSITION_SIZE_USD")
            .ok()
            .and_then(|v| v.parse::<f64>().ok()),
        max_daily_volume_usd: env::var("MAX_DAILY_VOLUME_USD")
            .ok()
            .and_then(|v| v.parse::<f64>().ok()),
        ..Default::default()
    };

    // Add adaptive strategy parameters if applicable
    if strategy == CopyStrategy::Adaptive {
        config.adaptive_min_percent = Some(
            env::var("ADAPTIVE_MIN_PERCENT")
                .unwrap_or_else(|_| config.copy_size.to_string())
                .parse::<f64>()
                .context("Invalid ADAPTIVE_MIN_PERCENT")?,
        );
        config.adaptive_max_percent = Some(
            env::var("ADAPTIVE_MAX_PERCENT")
                .unwrap_or_else(|_| config.copy_size.to_string())
                .parse::<f64>()
                .context("Invalid ADAPTIVE_MAX_PERCENT")?,
        );
        config.adaptive_threshold = Some(
            env::var("ADAPTIVE_THRESHOLD_USD")
                .unwrap_or_else(|_| "500.0".to_string())
                .parse::<f64>()
                .context("Invalid ADAPTIVE_THRESHOLD_USD")?,
        );
    }

    // Parse tiered multipliers if configured
    if let Ok(tiered_multipliers_str) = env::var("TIERED_MULTIPLIERS") {
        config.tiered_multipliers = Some(parse_tiered_multipliers(&tiered_multipliers_str)?);
        println!("✓ Loaded {} tiered multipliers", config.tiered_multipliers.as_ref().unwrap().len());
    } else if let Ok(trade_multiplier_str) = env::var("TRADE_MULTIPLIER") {
        let single_multiplier = trade_multiplier_str.parse::<f64>().context("Invalid TRADE_MULTIPLIER")?;
        if single_multiplier != 1.0 {
            config.trade_multiplier = Some(single_multiplier);
            println!("✓ Using single trade multiplier: {}x", single_multiplier);
        }
    }

    Ok(config)
}

/// pUSD CollateralToken proxy on Polygon — https://docs.polymarket.com/resources/contracts
fn default_pusd_address() -> &'static str {
    "0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB"
}

/// Optional `POLY_BUILDER_CODE`: 32-byte hex (`0x` + 64 hex chars).
fn parse_poly_builder_code() -> Result<Option<B256>> {
    let Ok(raw) = env::var("POLY_BUILDER_CODE") else {
        return Ok(None);
    };
    let t = raw.trim();
    if t.is_empty() {
        return Ok(None);
    }
    let h = t.strip_prefix("0x").unwrap_or(t);
    if h.len() != 64 || !h.chars().all(|c| c.is_ascii_hexdigit()) {
        anyhow::bail!(
            "POLY_BUILDER_CODE must be exactly 32 bytes as hex (64 hex characters), optional 0x prefix"
        );
    }
    let code = B256::from_str(t).context("POLY_BUILDER_CODE: invalid hex")?;
    Ok(Some(code))
}

pub fn default_mempool_to_addresses() -> Vec<String> {
    vec![
        // CTF Exchange V2 (matching / settlement)
        "0xE111180000d2663C0091e4f400237545B87B996B".to_string(),
        "0xe2222d279d744050d28e00520010520000310F59".to_string(),
        "0xB768891e3130F6dF18214Ac804d4DB76c2C37730".to_string(),
        "0xaB45c5A4B0c941a2F231C04C3f49182e1A254052".to_string(),
        "0x125914B1d921D83367A0478f4ea6447AFf2Ee9DA".to_string(),
        "0xE3f18aCc55091e2c48d883fc8C8413319d4Ab7b0".to_string(),
    ]
}

fn parse_mempool_to_addresses() -> Vec<String> {
    if let Ok(raw) = env::var("MEMPOOL_TO_ADDRESSES") {
        let v: Vec<String> = raw
            .split(',')
            .map(|a| a.trim().to_string())
            .filter(|a| !a.is_empty())
            .collect();
        if !v.is_empty() {
            return v;
        }
    }
    default_mempool_to_addresses()
}

pub fn load_env() -> Result<Env> {
    dotenvy::dotenv().ok(); // Load .env file if it exists

    // Run all validations
    validate_required_env()?;
    validate_addresses()?;
    validate_numeric_config()?;
    validate_urls()?;

    let user_addresses_str = env::var("USER_ADDRESSES")
        .context("USER_ADDRESSES is required")?;
    let user_addresses = parse_user_addresses(&user_addresses_str)?;

    let trade_monitor_mode = TradeMonitorMode::parse(
        &env::var("TRADE_MONITOR_MODE").unwrap_or_else(|_| "RTDS".to_string()),
    );
    let mempool_wss_url = env::var("MEMPOOL_WSS_URL").unwrap_or_default();
    if trade_monitor_mode == TradeMonitorMode::Mempool && mempool_wss_url.trim().is_empty() {
        anyhow::bail!(
            "MEMPOOL_WSS_URL is required when TRADE_MONITOR_MODE=MEMPOOL (Alchemy or QuickNode WSS with full pending tx support)"
        );
    }

    let mempool_ws_provider = MempoolWsProvider::parse(
        &env::var("MEMPOOL_WS_PROVIDER").unwrap_or_else(|_| "ALCHEMY".to_string()),
    );

    let mempool_ws_ping_timeout_ms = env::var("MEMPOOL_WS_PING_TIMEOUT_MS")
        .ok()
        .and_then(|v| v.parse::<u64>().ok())
        .unwrap_or(180_000);

    let wallet_type = WalletType::parse(
        &env::var("WALLET_TYPE").unwrap_or_else(|_| "AUTO".to_string()),
    )?;

    Ok(Env {
        user_addresses,
        proxy_wallet: env::var("PROXY_WALLET").context("PROXY_WALLET is required")?,
        wallet_type,
        private_key: env::var("PRIVATE_KEY").context("PRIVATE_KEY is required")?,
        clob_http_url: env::var("CLOB_HTTP_URL").context("CLOB_HTTP_URL is required")?,
        clob_ws_url: env::var("CLOB_WS_URL").context("CLOB_WS_URL is required")?,
        fetch_interval: env::var("FETCH_INTERVAL")
            .unwrap_or_else(|_| "1".to_string())
            .parse::<u64>()
            .unwrap_or(1),
        too_old_timestamp: env::var("TOO_OLD_TIMESTAMP")
            .unwrap_or_else(|_| "24".to_string())
            .parse::<u64>()
            .unwrap_or(24),
        retry_limit: env::var("RETRY_LIMIT")
            .unwrap_or_else(|_| "3".to_string())
            .parse::<u32>()
            .unwrap_or(3),
        trade_multiplier: env::var("TRADE_MULTIPLIER")
            .unwrap_or_else(|_| "1.0".to_string())
            .parse::<f64>()
            .unwrap_or(1.0),
        copy_percentage: env::var("COPY_PERCENTAGE")
            .unwrap_or_else(|_| "10.0".to_string())
            .parse::<f64>()
            .unwrap_or(10.0),
        copy_strategy_config: parse_copy_strategy()?,
        request_timeout_ms: env::var("REQUEST_TIMEOUT_MS")
            .unwrap_or_else(|_| "10000".to_string())
            .parse::<u64>()
            .unwrap_or(10000),
        network_retry_limit: env::var("NETWORK_RETRY_LIMIT")
            .unwrap_or_else(|_| "3".to_string())
            .parse::<u32>()
            .unwrap_or(3),
        trade_aggregation_enabled: env::var("TRADE_AGGREGATION_ENABLED")
            .unwrap_or_else(|_| "false".to_string())
            .parse::<bool>()
            .unwrap_or(false),
        trade_aggregation_window_seconds: env::var("TRADE_AGGREGATION_WINDOW_SECONDS")
            .unwrap_or_else(|_| "300".to_string())
            .parse::<u64>()
            .unwrap_or(300),
        mongo_uri: env::var("MONGO_URI").context("MONGO_URI is required")?,
        rpc_url: env::var("RPC_URL").context("RPC_URL is required")?,
        auto_claim_enabled: env::var("AUTO_CLAIM_ENABLED")
            .unwrap_or_else(|_| "false".to_string())
            .parse::<bool>()
            .unwrap_or(false),
        auto_claim_interval_ms: env::var("AUTO_CLAIM_INTERVAL_MS")
            .unwrap_or_else(|_| "3600000".to_string())
            .parse::<u64>()
            .unwrap_or(3600000),
        db_cleanup_enabled: env::var("DB_CLEANUP_ENABLED")
            .unwrap_or_else(|_| "true".to_string())
            .parse::<bool>()
            .unwrap_or(true),
        usdc_contract_address: env::var("USDC_CONTRACT_ADDRESS")
            .context("USDC_CONTRACT_ADDRESS is required")?,
        take_profit_percent: env::var("TAKE_PROFIT_PERCENT")
            .ok()
            .and_then(|v| v.parse::<f64>().ok())
            .filter(|&v| v > 0.0),
        stop_loss_percent: env::var("STOP_LOSS_PERCENT")
            .ok()
            .and_then(|v| v.parse::<f64>().ok())
            .filter(|&v| v > 0.0),
        tp_sl_check_interval_ms: env::var("TP_SL_CHECK_INTERVAL_MS")
            .unwrap_or_else(|_| "1000".to_string())
            .parse::<u64>()
            .unwrap_or(1000),
        preview_mode: env::var("PREVIEW_MODE")
            .unwrap_or_else(|_| "true".to_string())
            .parse::<bool>()
            .unwrap_or(true),
        clob_order_type: parse_clob_order_type(),
        fixed_order_price: parse_fixed_order_price()?,
        trade_monitor_mode,
        mempool_wss_url,
        mempool_ws_provider,
        mempool_to_addresses: parse_mempool_to_addresses(),
        mempool_ws_ping_timeout_ms,
        copy_price_drift_max_abs: {
            let v = env::var("COPY_PRICE_DRIFT_MAX")
                .unwrap_or_else(|_| "0.01".to_string())
                .parse::<f64>()
                .context("Invalid COPY_PRICE_DRIFT_MAX")?;
            if v < 0.0 || !v.is_finite() {
                anyhow::bail!(
                    "COPY_PRICE_DRIFT_MAX must be non-negative and finite (use 0 to disable)"
                );
            }
            v
        },
        poly_builder_code: parse_poly_builder_code()?,
        market_copy_filter: MarketCopyFilter::from_env(),
        sell_all_on_trader_sell: env::var("SELL_ALL_ON_TRADER_SELL")
            .ok()
            .and_then(|v| match v.trim().to_ascii_lowercase().as_str() {
                "1" | "true" | "yes" | "on" => Some(true),
                "0" | "false" | "no" | "off" => Some(false),
                _ => v.parse().ok(),
            })
            .unwrap_or(false),
        user_fill_log_enabled: env::var("USER_FILL_LOG_ENABLED")
            .ok()
            .and_then(|v| match v.trim().to_ascii_lowercase().as_str() {
                "1" | "true" | "yes" | "on" => Some(true),
                "0" | "false" | "no" | "off" => Some(false),
                _ => v.parse().ok(),
            })
            .unwrap_or(true),
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use polymarket_client_sdk_v2::clob::types::SignatureType;

    #[test]
    fn wallet_type_parse_aliases_and_numbers() {
        assert_eq!(WalletType::parse("").unwrap(), WalletType::Auto);
        assert_eq!(WalletType::parse("AUTO").unwrap(), WalletType::Auto);
        assert_eq!(WalletType::parse("eoa").unwrap(), WalletType::Eoa);
        assert_eq!(WalletType::parse("0").unwrap(), WalletType::Eoa);
        assert_eq!(WalletType::parse("PROXY").unwrap(), WalletType::Proxy);
        assert_eq!(WalletType::parse("POLY_PROXY").unwrap(), WalletType::Proxy);
        assert_eq!(WalletType::parse("1").unwrap(), WalletType::Proxy);
        assert_eq!(WalletType::parse("GNOSIS_SAFE").unwrap(), WalletType::GnosisSafe);
        assert_eq!(WalletType::parse("SAFE").unwrap(), WalletType::GnosisSafe);
        assert_eq!(WalletType::parse("2").unwrap(), WalletType::GnosisSafe);
        assert_eq!(
            WalletType::parse("DEPOSIT_WALLET").unwrap(),
            WalletType::DepositWallet
        );
        assert_eq!(WalletType::parse("DEPOSIT").unwrap(), WalletType::DepositWallet);
        assert_eq!(WalletType::parse("POLY1271").unwrap(), WalletType::DepositWallet);
        assert_eq!(WalletType::parse("3").unwrap(), WalletType::DepositWallet);
        assert!(WalletType::parse("UNKNOWN").is_err());
    }

    #[test]
    fn wallet_type_signature_mapping() {
        assert_eq!(WalletType::Auto.signature_type(), None);
        assert_eq!(WalletType::Eoa.signature_type(), Some(SignatureType::Eoa));
        assert_eq!(WalletType::Proxy.signature_type(), Some(SignatureType::Proxy));
        assert_eq!(
            WalletType::GnosisSafe.signature_type(),
            Some(SignatureType::GnosisSafe)
        );
        assert_eq!(
            WalletType::DepositWallet.signature_type(),
            Some(SignatureType::Poly1271)
        );
    }

    #[test]
    fn fixed_order_price_parse() {
        assert_eq!(parse_fixed_order_price_str(None).unwrap(), None);
        assert_eq!(parse_fixed_order_price_str(Some("")).unwrap(), None);
        assert_eq!(parse_fixed_order_price_str(Some("  ")).unwrap(), None);
        assert_eq!(
            parse_fixed_order_price_str(Some("0.99")).unwrap(),
            Some(0.99)
        );
        assert_eq!(
            parse_fixed_order_price_str(Some("0.01")).unwrap(),
            Some(0.01)
        );
        assert!(parse_fixed_order_price_str(Some("0")).is_err());
        assert!(parse_fixed_order_price_str(Some("1")).is_err());
        assert!(parse_fixed_order_price_str(Some("1.5")).is_err());
        assert!(parse_fixed_order_price_str(Some("-0.1")).is_err());
        assert!(parse_fixed_order_price_str(Some("abc")).is_err());
    }
}

