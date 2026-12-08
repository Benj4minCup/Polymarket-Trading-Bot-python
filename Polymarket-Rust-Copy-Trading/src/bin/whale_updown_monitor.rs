//! Standalone worker: watch whale proxy wallets on crypto Up/Down markets and write per-address JSONL snapshots.

use anyhow::Result;
use std::env;
use std::path::PathBuf;

#[tokio::main]
async fn main() -> Result<()> {
    let path = env::args()
        .nth(1)
        .map(PathBuf::from)
        .or_else(|| env::var("WHALE_UPDOWN_CONFIG").ok().map(PathBuf::from))
        .unwrap_or_else(|| PathBuf::from("config/whale_updown_monitor.yaml"));

    eprintln!(
        "[whale_updown_monitor] config: {}",
        path.display()
    );

    polymarket_copy_trading_bot_rust::whale_updown::run(&path).await
}
