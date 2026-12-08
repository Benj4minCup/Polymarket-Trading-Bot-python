//! Multi-whale crypto Up/Down activity monitor (RTDS, mempool WSS, or Data-API polling).

mod config;
mod gamma_minimal;
mod ingest;
mod market_filter;
mod mempool;
mod poll;
mod rtds;
mod snapshot;
mod store;

pub use config::{MonitorMode, WhaleUpDownConfig};

use anyhow::{bail, Result};
use std::path::Path;
use std::sync::Arc;
use tokio::sync::mpsc;

use crate::interfaces::UserActivity;
use crate::whale_updown::store::WhaleFileStore;

pub async fn run(config_path: &Path) -> Result<()> {
    let cfg = Arc::new(WhaleUpDownConfig::load(config_path)?);

    if matches!(cfg.mode, MonitorMode::Mempool) && cfg.mempool.is_none() {
        bail!("`mode: mempool` requires a `mempool:` block in the YAML");
    }

    let out = std::path::PathBuf::from(&cfg.output_dir);
    std::fs::create_dir_all(&out)?;
    let store = Arc::new(WhaleFileStore::new(out, &cfg.whales));

    let (tx, mut rx) = mpsc::channel::<UserActivity>(1024);

    match cfg.mode {
        MonitorMode::Rtds => rtds::spawn(cfg.clone(), tx),
        MonitorMode::Poll => poll::spawn(cfg.clone(), tx),
        MonitorMode::Mempool => mempool::spawn(cfg.clone(), tx),
    }

    loop {
        tokio::select! {
            maybe = rx.recv() => {
                let Some(act) = maybe else { break };
                if let Err(e) = ingest::process_trade(&cfg, &store, act).await {
                    eprintln!("[whale_updown] ingest: {:#}", e);
                }
            }
            _ = tokio::signal::ctrl_c() => {
                eprintln!("[whale_updown] shutdown (SIGINT)");
                break;
            }
        }
    }

    Ok(())
}
