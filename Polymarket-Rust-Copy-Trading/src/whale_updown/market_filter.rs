//! Restrict to short-horizon crypto “Up or Down” markets (5m / 15m) and selected assets.

use crate::whale_updown::config::Filters;

pub fn matches_crypto_updown(slug: &str, event_slug: &str, title: &str, filters: &Filters) -> bool {
    let blob = format!(
        "{} {} {}",
        slug.to_lowercase(),
        event_slug.to_lowercase(),
        title.to_lowercase()
    );
    if !looks_like_updown(&blob) {
        return false;
    }
    let interval_ok = filters.intervals.iter().any(|i| interval_matches(&blob, i));
    let asset_ok = filters
        .assets
        .iter()
        .any(|a| asset_matches(&blob, a));
    interval_ok && asset_ok
}

fn looks_like_updown(s: &str) -> bool {
    s.contains("up or down")
        || s.contains("up/down")
        || s.contains("updown")
        || (s.contains(" up") && s.contains(" down"))
}

fn normalize_interval(i: &str) -> String {
    i.trim().to_lowercase().replace("min", "m")
}

/// Match `5m` / `15m` style tokens inside slug copy.
fn interval_matches(blob: &str, cfg: &str) -> bool {
    let n = normalize_interval(cfg);
    if n.starts_with('5') {
        return blob.contains("5m") || blob.contains("5-m") || blob.contains("5 minute");
    }
    if n.starts_with("15") {
        return blob.contains("15m") || blob.contains("15-m") || blob.contains("15 minute");
    }
    blob.contains(&n)
}

fn asset_matches(blob: &str, asset: &str) -> bool {
    match asset.trim().to_uppercase().as_str() {
        "BTC" => {
            blob.contains("btc") || blob.contains("bitcoin")
        }
        "ETH" => {
            blob.contains("eth") || blob.contains("ethereum")
        }
        "SOL" => {
            blob.contains("sol") || blob.contains("solana")
        }
        "XRP" => {
            blob.contains("xrp") || blob.contains("ripple")
        }
        _ => false,
    }
}
