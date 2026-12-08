//! Authenticated Polymarket CLOB **user channel** — real fill / order logs.
//!
//! Docs: https://docs.polymarket.com/api-reference/wss/user
//! Endpoint: `wss://ws-subscriptions-clob.polymarket.com/ws/user`

use anyhow::{anyhow, Result};
use futures_util::{SinkExt, StreamExt};
use polymarket_client_sdk_v2::auth::Credentials;
use polymarket_client_sdk_v2::auth::state::Authenticated;
use polymarket_client_sdk_v2::auth::Normal;
use polymarket_client_sdk_v2::clob::Client as ClobClient;
use secrecy::ExposeSecret;
use serde_json::Value;
use std::sync::Arc;
use std::time::Duration;
use tokio::time::{interval, timeout};
use tokio_tungstenite::{connect_async, tungstenite::Message};

use crate::config::Env;
use crate::utils::logger::Logger;

const RECONNECT_DELAY_SECS: u64 = 5;
const PING_INTERVAL_SECS: u64 = 10;
const READ_IDLE_TIMEOUT_SECS: u64 = 60;

/// Build `/ws/user` URL from `CLOB_WS_URL` (often `…/ws`).
pub fn user_channel_url(clob_ws_url: &str) -> String {
    let base = clob_ws_url.trim().trim_end_matches('/');
    if base.ends_with("/ws/user") {
        base.to_string()
    } else if base.ends_with("/ws") {
        format!("{}/user", base)
    } else {
        format!("{}/ws/user", base)
    }
}

fn truncate_mid(s: &str, head: usize, tail: usize) -> String {
    let len = s.chars().count();
    if len <= head + tail + 3 {
        return s.to_string();
    }
    let start: String = s.chars().take(head).collect();
    let end: String = s.chars().skip(len.saturating_sub(tail)).collect();
    format!("{}...{}", start, end)
}

fn log_order_event(v: &Value) {
    let id = v.get("id").and_then(|x| x.as_str()).unwrap_or("-");
    let side = v.get("side").and_then(|x| x.as_str()).unwrap_or("-");
    let msg_type = v
        .get("type")
        .and_then(|x| x.as_str())
        .or_else(|| v.get("event_type").and_then(|x| x.as_str()))
        .unwrap_or("-");
    let status = v.get("status").and_then(|x| x.as_str()).unwrap_or("-");
    let price = v
        .get("price")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_else(|| "-".into());
    let original_size = v
        .get("original_size")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_else(|| "-".into());
    let size_matched = v
        .get("size_matched")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_else(|| "-".into());
    let outcome = v.get("outcome").and_then(|x| x.as_str()).unwrap_or("-");
    let asset = v
        .get("asset_id")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_default();
    let market = v
        .get("market")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_default();

    let line = format!(
        "ORDER: type={} status={} side={} outcome={} price={} original_sz={} size_matched={} order_id={} asset={} market={}",
        msg_type,
        status,
        side,
        outcome,
        price,
        original_size,
        size_matched,
        truncate_mid(id, 10, 6),
        truncate_mid(&asset, 8, 6),
        truncate_mid(&market, 10, 6),
    );
    Logger::fill(&line);
}

fn log_trade_event(v: &Value) {
    let status = v.get("status").and_then(|x| x.as_str()).unwrap_or("-");
    // User channel emits MATCHED → MINED → CONFIRMED; only log the match once.
    if !status.eq_ignore_ascii_case("MATCHED") {
        return;
    }

    let id = v.get("id").and_then(|x| x.as_str()).unwrap_or("-");
    let side = v.get("side").and_then(|x| x.as_str()).unwrap_or("-");
    let trader_side = v.get("trader_side").and_then(|x| x.as_str()).unwrap_or("-");
    let matched_sz = v
        .get("size")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_else(|| "-".into());
    let matched_px = v
        .get("price")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_else(|| "-".into());
    let outcome = v.get("outcome").and_then(|x| x.as_str()).unwrap_or("-");
    let fee = v
        .get("fee_rate_bps")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_else(|| "0".into());
    let tx = v
        .get("transaction_hash")
        .and_then(|x| x.as_str())
        .filter(|s| !s.is_empty())
        .unwrap_or("-");
    let taker_order = v
        .get("taker_order_id")
        .and_then(|x| x.as_str())
        .unwrap_or("-");
    let asset = v
        .get("asset_id")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_default();
    let market = v
        .get("market")
        .map(|x| x.to_string().trim_matches('"').to_string())
        .unwrap_or_default();

    let mut maker_bits = Vec::new();
    if let Some(arr) = v.get("maker_orders").and_then(|a| a.as_array()) {
        for m in arr.iter().take(3) {
            let ma = m
                .get("matched_amount")
                .map(|x| x.to_string().trim_matches('"').to_string())
                .unwrap_or_else(|| "?".into());
            let mp = m
                .get("price")
                .map(|x| x.to_string().trim_matches('"').to_string())
                .unwrap_or_else(|| "?".into());
            maker_bits.push(format!("{}@{}", ma, mp));
        }
    }
    let makers = if maker_bits.is_empty() {
        "-".to_string()
    } else {
        maker_bits.join(",")
    };

    let line = format!(
        "FILL: status={} side={} trader_side={} matched_sz={} matched_px={} outcome={} fee_bps={} makers=[{}] trade_id={} taker_order={} tx={} asset={} market={}",
        status,
        side,
        trader_side,
        matched_sz,
        matched_px,
        outcome,
        fee,
        makers,
        truncate_mid(id, 10, 6),
        truncate_mid(taker_order, 10, 6),
        truncate_mid(tx, 10, 6),
        truncate_mid(&asset, 8, 6),
        truncate_mid(&market, 10, 6),
    );
    Logger::fill(&line);
}

fn handle_user_message(text: &str) {
    let t = text.trim();
    if t.is_empty() || t.eq_ignore_ascii_case("PONG") {
        return;
    }

    let Ok(val) = serde_json::from_str::<Value>(t) else {
        Logger::warning(&format!("User channel non-JSON: {}", truncate_mid(t, 80, 0)));
        return;
    };

    // Array of events
    if let Some(arr) = val.as_array() {
        for item in arr {
            dispatch_event(item);
        }
        return;
    }

    dispatch_event(&val);
}

fn dispatch_event(v: &Value) {
    let event_type = v
        .get("event_type")
        .and_then(|x| x.as_str())
        .unwrap_or("")
        .to_ascii_lowercase();

    match event_type.as_str() {
        "order" => log_order_event(v),
        "trade" => log_trade_event(v),
        "" => {
            // Some payloads use `type` only
            let typ = v
                .get("type")
                .and_then(|x| x.as_str())
                .unwrap_or("")
                .to_ascii_uppercase();
            match typ.as_str() {
                "PLACEMENT" | "UPDATE" | "CANCELLATION" => log_order_event(v),
                "TRADE" => log_trade_event(v),
                _ => {
                    // Ignore quiet control messages
                    if v.get("status").and_then(|s| s.as_str()) == Some("subscribed")
                        || v.get("action").and_then(|s| s.as_str()) == Some("subscribed")
                    {
                        Logger::success("User channel subscribed (order + trade fills)");
                    }
                }
            }
        }
        _ => {}
    }
}

fn subscribe_payload(creds: &Credentials) -> Value {
    serde_json::json!({
        "auth": {
            "apiKey": creds.key().to_string(),
            "secret": creds.secret().expose_secret(),
            "passphrase": creds.passphrase().expose_secret(),
        },
        "type": "user"
    })
}

async fn run_user_channel_once(url: &str, creds: &Credentials) -> Result<()> {
    Logger::info(&format!("Connecting user fill channel at {}...", url));
    let (mut ws, _) = connect_async(url).await?;
    Logger::success("User channel WebSocket connected");

    let sub = subscribe_payload(creds);
    ws.send(Message::Text(sub.to_string())).await?;

    let mut ping = interval(Duration::from_secs(PING_INTERVAL_SECS));
    ping.set_missed_tick_behavior(tokio::time::MissedTickBehavior::Delay);

    loop {
        tokio::select! {
            _ = ping.tick() => {
                if let Err(e) = ws.send(Message::Text("PING".into())).await {
                    return Err(anyhow!("user channel ping failed: {}", e));
                }
            }
            msg = timeout(Duration::from_secs(READ_IDLE_TIMEOUT_SECS), ws.next()) => {
                match msg {
                    Ok(Some(Ok(Message::Text(text)))) => handle_user_message(&text),
                    Ok(Some(Ok(Message::Ping(p)))) => {
                        let _ = ws.send(Message::Pong(p)).await;
                    }
                    Ok(Some(Ok(Message::Close(_)))) => {
                        return Err(anyhow!("user channel closed by server"));
                    }
                    Ok(Some(Ok(_))) => {}
                    Ok(Some(Err(e))) => return Err(anyhow!("user channel ws error: {}", e)),
                    Ok(None) => return Err(anyhow!("user channel stream ended")),
                    Err(_) => {
                        // Idle — send ping and continue
                        if let Err(e) = ws.send(Message::Text("PING".into())).await {
                            return Err(anyhow!("user channel idle ping failed: {}", e));
                        }
                    }
                }
            }
        }
    }
}

/// Spawn reconnecting user-channel logger (fills + order lifecycle).
pub async fn start_user_fill_monitor(
    env: Arc<Env>,
    clob_client: Arc<ClobClient<Authenticated<Normal>>>,
) {
    if !env.user_fill_log_enabled {
        Logger::info("User fill log disabled (set USER_FILL_LOG_ENABLED=true to enable)");
        return;
    }

    let url = user_channel_url(&env.clob_ws_url);
    let creds = clob_client.credentials().clone();

    Logger::info(
        "Starting user fill monitor (CLOB user channel — matched_sz / matched_px / size_matched)",
    );

    loop {
        match run_user_channel_once(&url, &creds).await {
            Ok(()) => Logger::warning("User channel exited cleanly — reconnecting..."),
            Err(e) => Logger::warning(&format!(
                "User channel disconnected: {} — reconnecting in {}s",
                e, RECONNECT_DELAY_SECS
            )),
        }
        tokio::time::sleep(Duration::from_secs(RECONNECT_DELAY_SECS)).await;
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn builds_user_ws_url() {
        assert_eq!(
            user_channel_url("wss://ws-subscriptions-clob.polymarket.com/ws"),
            "wss://ws-subscriptions-clob.polymarket.com/ws/user"
        );
        assert_eq!(
            user_channel_url("wss://ws-subscriptions-clob.polymarket.com/ws/"),
            "wss://ws-subscriptions-clob.polymarket.com/ws/user"
        );
        assert_eq!(
            user_channel_url("wss://ws-subscriptions-clob.polymarket.com/ws/user"),
            "wss://ws-subscriptions-clob.polymarket.com/ws/user"
        );
    }
}
