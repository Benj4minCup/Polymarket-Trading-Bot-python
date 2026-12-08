//! RTDS WebSocket (`wss://ws-live-data.polymarket.com`) — global trades stream, filter by configured whales.

use anyhow::Result;
use futures_util::{SinkExt, StreamExt};
use std::sync::Arc;
use tokio::sync::mpsc;
use tokio_tungstenite::{connect_async, tungstenite::Message};

use crate::interfaces::{RtdsActivity, UserActivity};
use crate::whale_updown::config::WhaleUpDownConfig;

const RTDS_URL: &str = "wss://ws-live-data.polymarket.com";

pub async fn run(cfg: Arc<WhaleUpDownConfig>, tx: mpsc::Sender<UserActivity>) -> Result<()> {
    let (mut ws, _) = connect_async(RTDS_URL).await?;
    let sub = serde_json::json!({
        "action": "subscribe",
        "subscriptions": [{ "topic": "activity", "type": "trades" }]
    });
    ws.send(Message::Text(sub.to_string())).await?;

    let whales: Vec<String> = cfg.whales.iter().map(|s| s.to_lowercase()).collect();

    while let Some(msg) = ws.next().await {
        let msg = match msg {
            Ok(m) => m,
            Err(_) => continue,
        };
        let Message::Text(text) = msg else { continue };
        let Ok(parsed) = serde_json::from_str::<serde_json::Value>(&text) else {
            continue;
        };
        if parsed.get("topic").and_then(|t| t.as_str()) != Some("activity")
            || parsed.get("type").and_then(|t| t.as_str()) != Some("trades")
        {
            continue;
        }
        let Some(payload) = parsed.get("payload") else { continue };
        let Ok(rtds) = serde_json::from_value::<RtdsActivity>(payload.clone()) else {
            continue;
        };
        let proxy = rtds
            .proxy_wallet
            .as_deref()
            .unwrap_or("")
            .to_lowercase();
        if !whales.iter().any(|w| w == &proxy) {
            continue;
        }
        let activity = UserActivity {
            id: None,
            proxy_wallet: rtds.proxy_wallet.clone().unwrap_or_default(),
            timestamp: rtds.timestamp.unwrap_or(0),
            condition_id: rtds.condition_id.clone().unwrap_or_default(),
            r#type: rtds.activity_type.clone().unwrap_or_default(),
            size: rtds.size.unwrap_or(0.0),
            usdc_size: rtds.usdc_size(),
            transaction_hash: rtds.transaction_hash.clone().unwrap_or_default(),
            price: rtds.price.unwrap_or(0.0),
            asset: rtds.asset.clone().unwrap_or_default(),
            side: rtds.side.clone().unwrap_or_default(),
            outcome_index: rtds.outcome_index.unwrap_or(0),
            title: rtds.title.clone().unwrap_or_default(),
            slug: rtds.slug.clone().unwrap_or_default(),
            icon: rtds.icon.clone().unwrap_or_default(),
            event_slug: rtds.event_slug.clone().unwrap_or_default(),
            outcome: rtds.outcome.clone().unwrap_or_default(),
            name: rtds.name.clone().unwrap_or_default(),
            pseudonym: String::new(),
            bio: String::new(),
            profile_image: String::new(),
            profile_image_optimized: String::new(),
            bot: false,
            bot_executed_time: 0,
            my_bought_size: None,
        };
        let _ = tx.send(activity).await;
    }
    Ok(())
}

/// Spawn RTDS loop (reconnect on disconnect).
pub fn spawn(cfg: Arc<WhaleUpDownConfig>, tx: mpsc::Sender<UserActivity>) {
    tokio::spawn(async move {
        loop {
            if let Err(e) = run(cfg.clone(), tx.clone()).await {
                eprintln!("[whale_updown rtds] disconnected: {:?} — reconnecting in 5s", e);
                tokio::time::sleep(std::time::Duration::from_secs(5)).await;
            }
        }
    });
}
