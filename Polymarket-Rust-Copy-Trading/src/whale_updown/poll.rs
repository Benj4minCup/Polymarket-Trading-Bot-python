//! HTTP polling against Polymarket Data API (`/activity`).

use reqwest::Client;
use serde_json::Value;
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::mpsc;

use crate::interfaces::UserActivity;
use crate::whale_updown::config::WhaleUpDownConfig;

fn activity_from_value(v: &Value) -> Option<UserActivity> {
    let proxy = v
        .get("proxyWallet")
        .or_else(|| v.get("proxy_wallet"))
        .and_then(|x| x.as_str())?
        .to_string();
    let side = v.get("side").and_then(|s| s.as_str()).unwrap_or("").to_string();
    let price = v.get("price").and_then(|p| p.as_f64()).unwrap_or(0.0);
    let outcome = v
        .get("outcome")
        .and_then(|o| o.as_str())
        .unwrap_or("")
        .to_string();
    let slug = v
        .get("slug")
        .or_else(|| v.get("eventSlug"))
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .to_string();
    let event_slug = v
        .get("eventSlug")
        .or_else(|| v.get("event_slug"))
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .to_string();
    let title = v
        .get("title")
        .or_else(|| v.get("market"))
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .to_string();
    let tx = v
        .get("transactionHash")
        .or_else(|| v.get("transaction_hash"))
        .and_then(|s| s.as_str())
        .unwrap_or("")
        .to_string();

    Some(UserActivity {
        id: None,
        proxy_wallet: proxy,
        timestamp: v.get("timestamp").and_then(|t| t.as_i64()).unwrap_or(0),
        condition_id: v
            .get("conditionId")
            .or_else(|| v.get("condition_id"))
            .and_then(|s| s.as_str())
            .unwrap_or("")
            .to_string(),
        r#type: v.get("type").and_then(|s| s.as_str()).unwrap_or("TRADE").to_string(),
        size: v.get("size").and_then(|s| s.as_f64()).unwrap_or(0.0),
        usdc_size: v.get("usdcSize").or_else(|| v.get("usdc_size")).and_then(|u| u.as_f64()).unwrap_or(0.0),
        transaction_hash: tx,
        price,
        asset: v.get("asset").and_then(|a| a.as_str()).unwrap_or("").to_string(),
        side,
        outcome_index: v.get("outcomeIndex").and_then(|o| o.as_i64()).unwrap_or(0) as i32,
        title,
        slug,
        icon: String::new(),
        event_slug,
        outcome,
        name: String::new(),
        pseudonym: String::new(),
        bio: String::new(),
        profile_image: String::new(),
        profile_image_optimized: String::new(),
        bot: false,
        bot_executed_time: 0,
        my_bought_size: None,
    })
}

pub fn spawn(cfg: Arc<WhaleUpDownConfig>, tx: mpsc::Sender<UserActivity>) {
    for whale in cfg.whales.clone() {
        let cfg_w = cfg.clone();
        let tx_c = tx.clone();
        tokio::spawn(async move {
            let client = match Client::builder()
                .timeout(Duration::from_millis(cfg_w.poll.request_timeout_ms.max(3000)))
                .build()
            {
                Ok(c) => c,
                Err(e) => {
                    eprintln!("[whale_updown poll] http client: {}", e);
                    return;
                }
            };
            let mut seen = std::collections::HashSet::<String>::new();
            loop {
                let url = format!(
                    "{}/activity?user={}&type=TRADE&limit=100",
                    cfg_w.data_api_base.trim_end_matches('/'),
                    whale
                );
                match client.get(&url).send().await {
                    Ok(resp) => {
                        if let Ok(val) = resp.json::<Value>().await {
                            if let Some(arr) = val.as_array() {
                                for item in arr {
                                    if let Some(h) = item
                                        .get("transactionHash")
                                        .or_else(|| item.get("transaction_hash"))
                                        .and_then(|s| s.as_str())
                                    {
                                        if seen.contains(h) {
                                            continue;
                                        }
                                        seen.insert(h.to_string());
                                        if seen.len() > 10_000 {
                                            seen.clear();
                                        }
                                        if let Some(a) = activity_from_value(item) {
                                            if a.proxy_wallet.to_lowercase() == whale.to_lowercase() {
                                                let _ = tx_c.send(a).await;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    Err(e) => eprintln!("[whale_updown poll] {}: {}", whale, e),
                }
                tokio::time::sleep(Duration::from_secs(
                    cfg_w.poll.interval_secs.max(1),
                ))
                .await;
            }
        });
    }
}
