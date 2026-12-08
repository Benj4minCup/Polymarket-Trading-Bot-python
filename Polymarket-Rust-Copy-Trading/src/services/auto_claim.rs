use anyhow::Result;
use std::collections::HashSet;
use std::sync::Arc;
use tokio::time::{interval, Duration};
use crate::config::Env;
use crate::utils::ctf_redeem::{parse_condition_id, polygon_rpc_urls, redeem_conditions_via_rpc};
use crate::utils::{fetch_data, logger::Logger};

const RESOLVED_HIGH: f64 = 0.99;
const RESOLVED_LOW: f64 = 0.01;
const ZERO_THRESHOLD: f64 = 0.0001;

pub async fn start_auto_claim(env: Arc<Env>) -> Result<()> {
    Logger::info(&format!(
        "🚀 Starting auto-claim service (checking every {} minutes)",
        env.auto_claim_interval_ms / 1000 / 60
    ));

    // Run immediately on start
    check_and_redeem(&env).await?;

    // Then run periodically
    let mut claim_interval = interval(Duration::from_millis(env.auto_claim_interval_ms));
    loop {
        claim_interval.tick().await;
        if let Err(e) = check_and_redeem(&env).await {
            Logger::error(&format!("❌ Auto-claim error: {}", e));
        }
    }
}

async fn check_and_redeem(env: &Env) -> Result<()> {
    Logger::info("🔍 Auto-claim: Checking for redeemable positions...");

    // Load positions
    let positions_url = format!("https://data-api.polymarket.com/positions?user={}", env.proxy_wallet);
    let all_positions: Vec<serde_json::Value> = fetch_data(&positions_url, env).await?
        .as_array()
        .cloned()
        .unwrap_or_default();

    let all_positions: Vec<_> = all_positions
        .into_iter()
        .filter(|pos| {
            pos.get("size")
                .and_then(|v| v.as_f64())
                .unwrap_or(0.0) > ZERO_THRESHOLD
        })
        .collect();

    if all_positions.is_empty() {
        Logger::info("✅ Auto-claim: No open positions detected");
        return Ok(());
    }

    Logger::info(&format!("📈 Found {} total position(s)", all_positions.len()));

    // Filter for resolved and redeemable positions
    let redeemable_positions: Vec<_> = all_positions
        .iter()
        .filter(|pos| {
            let cur_price = pos.get("curPrice").and_then(|v| v.as_f64()).unwrap_or(0.0);
            let redeemable = pos.get("redeemable").and_then(|v| v.as_bool()).unwrap_or(false);
            (cur_price >= RESOLVED_HIGH || cur_price <= RESOLVED_LOW) && redeemable
        })
        .collect();

    if redeemable_positions.is_empty() {
        Logger::info("✅ Auto-claim: No redeemable positions found");
        Logger::info("   (Positions must be resolved AND marked as redeemable)");
        return Ok(());
    }

    Logger::info(&format!(
        "💰 Auto-claim: Found {} redeemable position(s)",
        redeemable_positions.len()
    ));

    let mut seen: HashSet<String> = HashSet::new();
    let mut conditions: Vec<[u8; 32]> = Vec::new();
    for pos in &redeemable_positions {
        let Some(cid) = pos.get("conditionId").and_then(|v| v.as_str()) else {
            continue;
        };
        let normalized = cid.trim().to_lowercase();
        if seen.insert(normalized.clone()) {
            match parse_condition_id(cid) {
                Ok(bytes) => conditions.push(bytes),
                Err(e) => Logger::warning(&format!("skip invalid conditionId {}: {}", cid, e)),
            }
        }
    }

    if conditions.is_empty() {
        Logger::warning("Auto-claim: no valid conditionIds to redeem");
        return Ok(());
    }

    let rpc_urls = polygon_rpc_urls(&env.rpc_url);
    if env.preview_mode {
        Logger::info(&format!(
            "   PREVIEW_MODE: redeem dry-run for {} condition(s) (signer/proxy checks only, no txs)",
            conditions.len()
        ));
    }

    let outcomes = redeem_conditions_via_rpc(
        &rpc_urls,
        &env.private_key,
        &env.proxy_wallet,
        &env.usdc_contract_address,
        &conditions,
        env.preview_mode,
    )
    .await?;

    for (cid, h) in outcomes {
        match h {
            Some(tx) => Logger::success(&format!("✅ Redeemed {} tx=0x{:x}", cid, tx)),
            None => Logger::info(&format!("   (preview) {}", cid)),
        }
    }

    Logger::success("✅ Auto-claim redeem round complete");
    Ok(())
}

#[allow(dead_code)] // Used by trigger_auto_claim binary
pub async fn trigger_auto_claim(env: &Env) -> Result<()> {
    check_and_redeem(env).await
}
