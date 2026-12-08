//! Pending-transaction (mempool) trade monitor — watches Polymarket exchange contracts and copies
//! trades when `USER_ADDRESSES` appear in calldata.
//!
//! - **Alchemy**: `eth_subscribe` + `alchemy_pendingTransactions` with `toAddress` filter (server-side).
//! - **QuickNode** (standard JSON-RPC): `eth_subscribe` + `newPendingTransactions` with full txs;
//!   `MEMPOOL_TO_ADDRESSES` is applied client-side on each transaction's `to` field.

use anyhow::{anyhow, Result};
use futures_util::{SinkExt, StreamExt};
use mongodb::Database;
use polymarket_client_sdk_v2::clob::Client as ClobClient;
use polymarket_client_sdk_v2::auth::state::Authenticated;
use polymarket_client_sdk_v2::auth::Normal;
use serde_json::Value;
use std::sync::Arc;
use std::time::Duration;
use tokio_tungstenite::{connect_async, tungstenite::Message};

use crate::config::Env;
use crate::interfaces::UserActivity;
use crate::mempool_common::{
    mempool_subscribe_message, try_parse_mempool_activity,
};
use crate::services::trade_executor::execute_trade_directly;
use crate::utils::logger::Logger;

const GAMMA_API_BASE: &str = "https://gamma-api.polymarket.com";
const MEMPOOL_RECONNECT_DELAY_SECS: u64 = 5;
const MEMPOOL_MAX_RECONNECT_ATTEMPTS: u32 = 10;

async fn gamma_enrich_activity(activity: &mut UserActivity, env: &Env) {
    let client = match reqwest::Client::builder()
        .timeout(Duration::from_millis(env.request_timeout_ms.min(8000)))
        .build()
    {
        Ok(c) => c,
        Err(_) => return,
    };
    let url = format!(
        "{}/markets?clob_token_ids={}",
        GAMMA_API_BASE,
        activity.asset
    );
    let Ok(resp) = client.get(&url).send().await else {
        return;
    };
    if !resp.status().is_success() {
        return;
    }
    let Ok(val) = resp.json::<Value>().await else {
        return;
    };
    let Some(m) = val.as_array().and_then(|a| a.first()) else {
        return;
    };
    if let Some(s) = m.get("conditionId").and_then(|v| v.as_str()) {
        activity.condition_id = s.to_string();
    }
    if let Some(s) = m
        .get("question")
        .and_then(|v| v.as_str())
        .or_else(|| m.get("title").and_then(|v| v.as_str()))
    {
        activity.title = s.to_string();
    }
    if let Some(s) = m.get("slug").and_then(|vio| vio.as_str()) {
        activity.slug = s.to_string();
    }
    if let Some(ev) = m.get("events").and_then(|v| v.as_array()).and_then(|a| a.first()) {
        if let Some(s) = ev.get("slug").and_then(|v| v.as_str()) {
            activity.event_slug = s.to_string();
        }
    }
}

async fn process_mempool_ws_text(
    text: &str,
    env: &Env,
    db: &Database,
    clob_client: &ClobClient<Authenticated<Normal>>,
    signer: &alloy::signers::local::PrivateKeySigner,
    sub_id: &mut Option<String>,
) {
    let Some(mut activity) = try_parse_mempool_activity(
        text,
        sub_id,
        &env.mempool_to_addresses,
        &env.user_addresses,
    ) else {
        return;
    };

    let trader_wallet = activity.proxy_wallet.clone();

    Logger::info(&format!(
        "📡 Mempool pending trade from {} | {} ${:.4} ~{:.4} shares @ {:.4}",
        Logger::format_address(&trader_wallet),
        activity.side,
        activity.usdc_size,
        activity.size,
        activity.price
    ));

    let env_a = Arc::new(env.clone());
    let db_a = Arc::new(db.clone());
    let clob_a = Arc::new(clob_client.clone());
    let signer_a = Arc::new(signer.clone());
    let addr = trader_wallet.clone();

    tokio::spawn(async move {
        gamma_enrich_activity(&mut activity, env_a.as_ref()).await;
        if let Err(e) = execute_trade_directly(
            &activity,
            &addr,
            clob_a.as_ref(),
            env_a.as_ref(),
            db_a.as_ref(),
            signer_a.as_ref(),
        )
        .await
        {
            Logger::error(&format!("Mempool copy error: {}", e));
        } else {
            Logger::info(&format!(
                "Trade executed (mempool) for {}",
                Logger::format_address(&addr)
            ));
        }
    });
}

async fn connect_mempool_loop(
    env: &Env,
    db: &Database,
    clob_client: &ClobClient<Authenticated<Normal>>,
    signer: &alloy::signers::local::PrivateKeySigner,
    reconnect_attempts: &mut u32,
) -> Result<()> {
    let url = env.mempool_wss_url.trim();
    Logger::info(&format!("Connecting mempool monitor WebSocket ({})...", url));

    let (mut ws, _) = connect_async(url).await?;
    *reconnect_attempts = 0;
    Logger::success("Mempool WebSocket connected");

    let subscribe = mempool_subscribe_message(env.mempool_ws_provider, &env.mempool_to_addresses);
    Logger::info(&format!(
        "Mempool eth_subscribe ({:?}) …",
        env.mempool_ws_provider
    ));
    ws.send(Message::Text(subscribe.to_string())).await?;

    let mut sub_id: Option<String> = None;
    let ping_timeout = Duration::from_millis(env.mempool_ws_ping_timeout_ms.max(5000));

    loop {
        let msg = tokio::time::timeout(ping_timeout, ws.next()).await;

        match msg {
            Ok(Some(Ok(Message::Text(text)))) => {
                process_mempool_ws_text(
                    &text,
                    env,
                    db,
                    clob_client,
                    signer,
                    &mut sub_id,
                )
                .await;
            }
            Ok(Some(Ok(Message::Binary(bin)))) => {
                if let Ok(text) = String::from_utf8(bin) {
                    process_mempool_ws_text(
                        &text,
                        env,
                        db,
                        clob_client,
                        signer,
                        &mut sub_id,
                    )
                    .await;
                }
            }
            Ok(Some(Ok(Message::Ping(d)))) => {
                ws.send(Message::Pong(d)).await?;
            }
            Ok(Some(Ok(Message::Close(f)))) => return Err(anyhow!("Mempool WS closed: {:?}", f)),
            Ok(None) => return Err(anyhow!("Mempool WS stream ended")),
            Err(_) => return Err(anyhow!("Mempool WS read timeout")),
            _ => {}
        }
    }
}

/// Entry point: same signature as RTDS `start_trade_monitor` prelude, then mempool WS loop.
pub async fn start_mempool_trade_monitor(
    env: Arc<Env>,
    db: Arc<Database>,
    clob_client: Arc<ClobClient<Authenticated<Normal>>>,
    signer: Arc<alloy::signers::local::PrivateKeySigner>,
) -> Result<()> {
    Logger::clear_line();
    Logger::info(&format!(
        "Initializing MEMPOOL trade monitor for {} trader(s)...",
        env.user_addresses.len()
    ));

    crate::services::trade_monitor::show_my_positions(&env).await?;
    crate::services::trade_monitor::show_traders_positions(&env, &db).await?;

    Logger::success(&format!(
        "Monitoring {} trader(s) via pending transactions (mempool)",
        env.user_addresses.len()
    ));
    Logger::info(&format!(
        "MEMPOOL_WS_PROVIDER: {:?} | MEMPOOL_TO_ADDRESSES: {} contract(s) | WS ping timeout {} ms",
        env.mempool_ws_provider,
        env.mempool_to_addresses.len(),
        env.mempool_ws_ping_timeout_ms
    ));
    Logger::separator();

    let mut attempts = 0u32;
    loop {
        if let Err(e) = connect_mempool_loop(
            &env,
            &db,
            clob_client.as_ref(),
            signer.as_ref(),
            &mut attempts,
        )
        .await
        {
            attempts += 1;
            if attempts >= MEMPOOL_MAX_RECONNECT_ATTEMPTS {
                Logger::error(&format!(
                    "Mempool monitor: max reconnect attempts ({}) — {:?}",
                    MEMPOOL_MAX_RECONNECT_ATTEMPTS, e
                ));
                return Err(e);
            }
            let delay = MEMPOOL_RECONNECT_DELAY_SECS * attempts.min(5) as u64;
            Logger::warning(&format!(
                "Mempool WS error ({}). Reconnecting in {}s...",
                e, delay
            ));
            tokio::time::sleep(Duration::from_secs(delay)).await;
        }
    }
}
