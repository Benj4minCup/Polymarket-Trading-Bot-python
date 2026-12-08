//! Pending transaction WebSocket (Alchemy / QuickNode) — same wire protocol as the main bot mempool monitor.

use anyhow::{anyhow, Result};
use futures_util::{SinkExt, StreamExt};
use std::sync::Arc;
use std::time::Duration;
use tokio::sync::mpsc;
use tokio_tungstenite::{connect_async, tungstenite::Message};

use crate::config::MempoolWsProvider;
use crate::interfaces::UserActivity;
use crate::mempool_common::{mempool_subscribe_message, try_parse_mempool_activity};
use crate::whale_updown::config::{MempoolYaml, WhaleUpDownConfig};
use crate::whale_updown::gamma_minimal;

pub fn spawn(cfg: Arc<WhaleUpDownConfig>, tx: mpsc::Sender<UserActivity>) {
    let Some(mp) = cfg.mempool.clone() else {
        eprintln!("[whale_updown] mode=mempool but `mempool:` block missing in YAML");
        return;
    };
    let cfg_c = cfg.clone();
    tokio::spawn(async move {
        let mut attempts = 0u32;
        loop {
            match run_mempool_ws(&cfg_c, &mp, tx.clone()).await {
                Ok(_) => {}
                Err(e) => {
                    attempts += 1;
                    eprintln!("[whale_updown mempool] {} — reconnect in 5s", e);
                    if attempts > 50 {
                        eprintln!("[whale_updown mempool] too many errors, backing off 60s");
                        tokio::time::sleep(Duration::from_secs(60)).await;
                        attempts = 0;
                    } else {
                        tokio::time::sleep(Duration::from_secs(5)).await;
                    }
                }
            }
        }
    });
}

async fn run_mempool_ws(
    whale_cfg: &WhaleUpDownConfig,
    mp: &MempoolYaml,
    tx: mpsc::Sender<UserActivity>,
) -> Result<()> {
    let url = mp.wss_url.trim();
    if url.is_empty() {
        return Err(anyhow!("mempool.wss_url empty"));
    }
    let provider = MempoolWsProvider::parse(&mp.ws_provider);
    let to_addrs = if mp.to_addresses.is_empty() {
        crate::config::default_mempool_to_addresses()
    } else {
        mp.to_addresses.clone()
    };
    let whales = whale_cfg.whales.clone();

    let (mut ws, _) = connect_async(url).await?;
    let sub = mempool_subscribe_message(provider, &to_addrs);
    ws.send(Message::Text(sub.to_string())).await?;

    let mut sub_id: Option<String> = None;
    let ping_timeout = Duration::from_millis(mp.ping_timeout_ms.max(5000));
    let timeout_ms = whale_cfg.poll.request_timeout_ms;

    loop {
        let msg = tokio::time::timeout(ping_timeout, ws.next()).await;
        match msg {
            Ok(Some(Ok(Message::Text(text)))) => {
                if let Some(mut act) =
                    try_parse_mempool_activity(&text, &mut sub_id, &to_addrs, &whales)
                {
                    let _ = gamma_minimal::enrich_activity_from_gamma(&mut act, timeout_ms).await;
                    let _ = tx.send(act).await;
                }
            }
            Ok(Some(Ok(Message::Binary(bin)))) => {
                if let Ok(text) = String::from_utf8(bin) {
                    if let Some(mut act) =
                        try_parse_mempool_activity(&text, &mut sub_id, &to_addrs, &whales)
                    {
                        let _ = gamma_minimal::enrich_activity_from_gamma(&mut act, timeout_ms).await;
                        let _ = tx.send(act).await;
                    }
                }
            }
            Ok(Some(Ok(Message::Ping(d)))) => {
                ws.send(Message::Pong(d)).await?;
            }
            Ok(Some(Ok(Message::Close(f)))) => return Err(anyhow!("mempool WS closed: {:?}", f)),
            Ok(None) => return Err(anyhow!("mempool WS ended")),
            Err(_) => return Err(anyhow!("mempool WS read timeout")),
            _ => {}
        }
    }
}
