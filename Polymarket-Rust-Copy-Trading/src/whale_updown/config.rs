//! YAML configuration for the whale Up/Down monitor worker.

use anyhow::{Context, Result};
use serde::Deserialize;
use std::path::Path;

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum MonitorMode {
    Rtds,
    Mempool,
    #[serde(alias = "http_poll", alias = "poll")]
    Poll,
}

#[derive(Debug, Clone, Deserialize)]
pub struct PollConfig {
    /// Seconds between Data-API activity fetches per whale.
    #[serde(default = "default_poll_secs")]
    pub interval_secs: u64,
    #[serde(default = "default_timeout_ms")]
    pub request_timeout_ms: u64,
}

fn default_poll_secs() -> u64 {
    12
}
fn default_timeout_ms() -> u64 {
    15_000
}

#[derive(Debug, Clone, Deserialize)]
pub struct MempoolYaml {
    /// Polygon WSS URL (Alchemy / QuickNode). Can reference env: see `expand_env_in_string`.
    pub wss_url: String,
    #[serde(default = "default_mempool_provider")]
    pub ws_provider: String,
    #[serde(default)]
    pub to_addresses: Vec<String>,
    #[serde(default = "default_ping_timeout")]
    pub ping_timeout_ms: u64,
}

fn default_mempool_provider() -> String {
    "ALCHEMY".to_string()
}
fn default_ping_timeout() -> u64 {
    180_000
}

#[derive(Debug, Clone, Deserialize)]
pub struct Filters {
    /// e.g. `5m`, `15m` — matched against slug / event_slug / title (case-insensitive).
    pub intervals: Vec<String>,
    /// e.g. `BTC`, `ETH`, `SOL`, `XRP`
    pub assets: Vec<String>,
}

#[derive(Debug, Clone, Deserialize)]
pub struct WhaleUpDownConfig {
    /// Directory for per-whale `*.jsonl` snapshots (one line per rewrite).
    pub output_dir: String,
    pub mode: MonitorMode,
    /// Proxy wallet addresses to track (same as Polymarket trading wallets / RTDS `proxyWallet`).
    pub whales: Vec<String>,
    pub filters: Filters,
    #[serde(default)]
    pub poll: PollConfig,
    #[serde(default)]
    pub mempool: Option<MempoolYaml>,
    /// Optional data-api override (default Gamma/Data in Polymarket docs ecosystem).
    #[serde(default = "default_data_api")]
    pub data_api_base: String,
}

impl Default for PollConfig {
    fn default() -> Self {
        PollConfig {
            interval_secs: default_poll_secs(),
            request_timeout_ms: default_timeout_ms(),
        }
    }
}

fn default_data_api() -> String {
    "https://data-api.polymarket.com".to_string()
}

impl WhaleUpDownConfig {
    pub fn load(path: &Path) -> Result<Self> {
        let raw = std::fs::read_to_string(path)
            .with_context(|| format!("read {}", path.display()))?;
        let expanded = expand_env_placeholders(&raw);
        let mut cfg: WhaleUpDownConfig = serde_yaml::from_str(&expanded)
            .with_context(|| format!("parse YAML {}", path.display()))?;
        for w in &mut cfg.whales {
            *w = w.trim().to_lowercase();
        }
        Ok(cfg)
    }
}

/// Replace `${VAR}` placeholders with environment variables (e.g. mempool WSS URL).
fn expand_env_placeholders(s: &str) -> String {
    let mut out = s.to_string();
    for (k, v) in std::env::vars() {
        let pat = format!("${{{}}}", k);
        if out.contains(&pat) {
            out = out.replace(&pat, &v);
        }
    }
    out
}
