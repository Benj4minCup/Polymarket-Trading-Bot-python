use anyhow::Result;

use crate::interfaces::UserActivity;
use crate::whale_updown::config::WhaleUpDownConfig;
use crate::whale_updown::gamma_minimal;
use crate::whale_updown::market_filter;
use crate::whale_updown::store::WhaleFileStore;

fn classify_up_down(outcome: &str) -> Option<bool> {
    match outcome.trim().to_lowercase().as_str() {
        "up" | "yes" => Some(true),
        "down" | "no" => Some(false),
        _ => {
            let t = outcome.to_lowercase();
            if t.contains("up") && !t.contains("down") {
                Some(true)
            } else if t.contains("down") && !t.contains("up") {
                Some(false)
            } else {
                None
            }
        }
    }
}

pub async fn process_trade(cfg: &WhaleUpDownConfig, store: &WhaleFileStore, mut act: UserActivity) -> Result<()> {
    let w = act.proxy_wallet.to_lowercase();
    if !cfg.whales.iter().any(|x| x == &w) {
        return Ok(());
    }
    if !act.side.eq_ignore_ascii_case("BUY") {
        return Ok(());
    }

    if act.outcome.trim().is_empty() || act.slug.is_empty() {
        let _ = gamma_minimal::enrich_activity_from_gamma(&mut act, cfg.poll.request_timeout_ms).await;
    }

    if !market_filter::matches_crypto_updown(&act.slug, &act.event_slug, &act.title, &cfg.filters) {
        return Ok(());
    }

    let Some(is_up) = classify_up_down(&act.outcome) else {
        return Ok(());
    };

    let price = act.price;
    if !price.is_finite() || price <= 0.0 {
        return Ok(());
    }

    store.ingest_buy(&w, &act.slug, &act.event_slug, &act.title, price, is_up)
}
