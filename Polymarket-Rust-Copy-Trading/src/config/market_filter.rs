//! Restrict copy trading to optional crypto Up/Down windows (and/or all other markets).

use std::env;

/// Crypto Up/Down window, or anything else.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MarketCategory {
    Btc5m,
    Btc15m,
    Eth5m,
    Eth15m,
    Sol5m,
    Sol15m,
    Xrp5m,
    Xrp15m,
    Other,
}

impl MarketCategory {
    pub fn label(self) -> &'static str {
        match self {
            MarketCategory::Btc5m => "BTC_5M",
            MarketCategory::Btc15m => "BTC_15M",
            MarketCategory::Eth5m => "ETH_5M",
            MarketCategory::Eth15m => "ETH_15M",
            MarketCategory::Sol5m => "SOL_5M",
            MarketCategory::Sol15m => "SOL_15M",
            MarketCategory::Xrp5m => "XRP_5M",
            MarketCategory::Xrp15m => "XRP_15M",
            MarketCategory::Other => "OTHER",
        }
    }
}

/// Per-market copy switches from `.env` (`BTC_5M_ENABLE`, …, `OTHER_ENABLE`).
#[derive(Debug, Clone)]
pub struct MarketCopyFilter {
    pub btc_5m: bool,
    pub btc_15m: bool,
    pub eth_5m: bool,
    pub eth_15m: bool,
    pub sol_5m: bool,
    pub sol_15m: bool,
    pub xrp_5m: bool,
    pub xrp_15m: bool,
    pub other: bool,
}

impl Default for MarketCopyFilter {
    /// Defaults all `true` so existing configs keep copying every market.
    fn default() -> Self {
        Self {
            btc_5m: true,
            btc_15m: true,
            eth_5m: true,
            eth_15m: true,
            sol_5m: true,
            sol_15m: true,
            xrp_5m: true,
            xrp_15m: true,
            other: true,
        }
    }
}

impl MarketCopyFilter {
    pub fn from_env() -> Self {
        Self {
            btc_5m: parse_bool_env("BTC_5M_ENABLE", true),
            btc_15m: parse_bool_env("BTC_15M_ENABLE", true),
            eth_5m: parse_bool_env("ETH_5M_ENABLE", true),
            eth_15m: parse_bool_env("ETH_15M_ENABLE", true),
            sol_5m: parse_bool_env("SOL_5M_ENABLE", true),
            sol_15m: parse_bool_env("SOL_15M_ENABLE", true),
            xrp_5m: parse_bool_env("XRP_5M_ENABLE", true),
            xrp_15m: parse_bool_env("XRP_15M_ENABLE", true),
            other: parse_bool_env("OTHER_ENABLE", true),
        }
    }

    pub fn allows(&self, category: MarketCategory) -> bool {
        match category {
            MarketCategory::Btc5m => self.btc_5m,
            MarketCategory::Btc15m => self.btc_15m,
            MarketCategory::Eth5m => self.eth_5m,
            MarketCategory::Eth15m => self.eth_15m,
            MarketCategory::Sol5m => self.sol_5m,
            MarketCategory::Sol15m => self.sol_15m,
            MarketCategory::Xrp5m => self.xrp_5m,
            MarketCategory::Xrp15m => self.xrp_15m,
            MarketCategory::Other => self.other,
        }
    }

    /// Short summary for startup logs.
    pub fn enabled_summary(&self) -> String {
        let mut enabled = Vec::new();
        if self.btc_5m {
            enabled.push("BTC_5M");
        }
        if self.btc_15m {
            enabled.push("BTC_15M");
        }
        if self.eth_5m {
            enabled.push("ETH_5M");
        }
        if self.eth_15m {
            enabled.push("ETH_15M");
        }
        if self.sol_5m {
            enabled.push("SOL_5M");
        }
        if self.sol_15m {
            enabled.push("SOL_15M");
        }
        if self.xrp_5m {
            enabled.push("XRP_5M");
        }
        if self.xrp_15m {
            enabled.push("XRP_15M");
        }
        if self.other {
            enabled.push("OTHER");
        }
        if enabled.is_empty() {
            "none (all markets disabled)".to_string()
        } else {
            enabled.join(", ")
        }
    }
}

fn parse_bool_env(key: &str, default: bool) -> bool {
    env::var(key)
        .ok()
        .and_then(|v| match v.trim().to_ascii_lowercase().as_str() {
            "1" | "true" | "yes" | "on" => Some(true),
            "0" | "false" | "no" | "off" => Some(false),
            _ => v.parse().ok(),
        })
        .unwrap_or(default)
}

/// Classify a trade from Polymarket slug / event_slug / title.
pub fn classify_market(slug: &str, event_slug: &str, title: &str) -> MarketCategory {
    let blob = format!(
        "{} {} {}",
        slug.to_lowercase(),
        event_slug.to_lowercase(),
        title.to_lowercase()
    );

    if !looks_like_updown(&blob) {
        return MarketCategory::Other;
    }

    let Some(interval) = detect_interval(&blob) else {
        return MarketCategory::Other;
    };
    let Some(asset) = detect_asset(&blob) else {
        return MarketCategory::Other;
    };

    match (asset, interval) {
        ("BTC", "5m") => MarketCategory::Btc5m,
        ("BTC", "15m") => MarketCategory::Btc15m,
        ("ETH", "5m") => MarketCategory::Eth5m,
        ("ETH", "15m") => MarketCategory::Eth15m,
        ("SOL", "5m") => MarketCategory::Sol5m,
        ("SOL", "15m") => MarketCategory::Sol15m,
        ("XRP", "5m") => MarketCategory::Xrp5m,
        ("XRP", "15m") => MarketCategory::Xrp15m,
        _ => MarketCategory::Other,
    }
}

pub fn is_market_allowed(
    filter: &MarketCopyFilter,
    slug: &str,
    event_slug: &str,
    title: &str,
) -> (MarketCategory, bool) {
    let category = classify_market(slug, event_slug, title);
    (category, filter.allows(category))
}

fn looks_like_updown(s: &str) -> bool {
    s.contains("up or down")
        || s.contains("up/down")
        || s.contains("updown")
        || (s.contains(" up") && s.contains(" down"))
}

/// Prefer `15m` before `5m` so `…-15m-…` is not classified as 5m.
fn detect_interval(blob: &str) -> Option<&'static str> {
    if blob.contains("15m") || blob.contains("15-m") || blob.contains("15 minute") {
        Some("15m")
    } else if blob.contains("5m") || blob.contains("5-m") || blob.contains("5 minute") {
        Some("5m")
    } else {
        None
    }
}

fn detect_asset(blob: &str) -> Option<&'static str> {
    // Order matters: check longer / more specific tokens first where needed.
    if blob.contains("bitcoin") || blob.contains("btc-") || blob.contains("btc ") || blob.starts_with("btc")
    {
        return Some("BTC");
    }
    if blob.contains("ethereum")
        || blob.contains("eth-")
        || blob.contains(" eth")
        || blob.starts_with("eth")
    {
        return Some("ETH");
    }
    if blob.contains("solana") || blob.contains("sol-") || blob.contains("sol ") || blob.starts_with("sol")
    {
        return Some("SOL");
    }
    if blob.contains("ripple") || blob.contains("xrp-") || blob.contains("xrp ") || blob.starts_with("xrp")
    {
        return Some("XRP");
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn classifies_btc_5m_slug() {
        assert_eq!(
            classify_market("btc-updown-5m-123", "", "Bitcoin Up or Down"),
            MarketCategory::Btc5m
        );
    }

    #[test]
    fn classifies_btc_15m_not_5m() {
        assert_eq!(
            classify_market("btc-updown-15m-456", "", "Bitcoin Up or Down"),
            MarketCategory::Btc15m
        );
    }

    #[test]
    fn classifies_eth_and_other() {
        assert_eq!(
            classify_market("eth-updown-5m-1", "eth-updown-5m-1", ""),
            MarketCategory::Eth5m
        );
        assert_eq!(
            classify_market("will-trump-win", "election", "Will Trump win?"),
            MarketCategory::Other
        );
    }

    #[test]
    fn filter_allows_only_enabled() {
        let f = MarketCopyFilter {
            btc_5m: true,
            btc_15m: false,
            eth_5m: false,
            eth_15m: false,
            sol_5m: false,
            sol_15m: false,
            xrp_5m: false,
            xrp_15m: false,
            other: false,
        };
        assert!(f.allows(MarketCategory::Btc5m));
        assert!(!f.allows(MarketCategory::Btc15m));
        assert!(!f.allows(MarketCategory::Other));
    }
}
