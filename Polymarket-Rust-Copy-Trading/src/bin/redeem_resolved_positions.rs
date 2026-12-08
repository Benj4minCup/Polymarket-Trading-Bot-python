//! Redeem resolved Polymarket positions via CTF `redeemPositions` on Polygon (HTTP JSON-RPC only).

use anyhow::Result;
use polymarket_copy_trading_bot_rust::config::load_env;
use polymarket_copy_trading_bot_rust::utils::ctf_redeem::{
    parse_condition_id, polygon_rpc_urls, redeem_conditions_via_rpc, CTF_CONTRACT,
};
use polymarket_copy_trading_bot_rust::utils::fetch_data;
use std::collections::HashSet;

use alloy::signers::local::PrivateKeySigner;
use std::str::FromStr;

const RESOLVED_HIGH: f64 = 0.99;
const RESOLVED_LOW: f64 = 0.01;
const ZERO_THRESHOLD: f64 = 0.0001;

#[derive(Debug, Clone, serde::Deserialize)]
#[serde(rename_all = "camelCase")]
struct Position {
    #[allow(dead_code)]
    asset: String,
    condition_id: String,
    size: f64,
    #[allow(dead_code)]
    avg_price: f64,
    current_value: f64,
    cur_price: f64,
    #[allow(dead_code)]
    title: Option<String>,
    #[allow(dead_code)]
    outcome: Option<String>,
    #[allow(dead_code)]
    slug: Option<String>,
    redeemable: Option<bool>,
}

#[tokio::main]
async fn main() -> Result<()> {
    println!("🚀 Redeem resolved positions (on-chain CTF / RPC only)");
    println!("════════════════════════════════════════════════════");

    let env = load_env()?;
    println!("Proxy / token holder: {}", env.proxy_wallet);
    println!("CTF: {}", CTF_CONTRACT);
    println!("Collateral (USDC): {}", env.usdc_contract_address);
    println!("Win / loss thresholds: >= {} / <= {}", RESOLVED_HIGH, RESOLVED_LOW);
    if env.preview_mode {
        println!("PREVIEW_MODE=true — signer checks + condition list only (no transactions)");
    }

    let private_key = if env.private_key.starts_with("0x") {
        env.private_key.clone()
    } else {
        format!("0x{}", env.private_key)
    };
    let signer = PrivateKeySigner::from_str(&private_key)?;
    let signer_address = signer.address();
    println!("Signer (must match proxy for EOA): {}", signer_address);

    let positions_url = format!("https://data-api.polymarket.com/positions?user={}", env.proxy_wallet);
    let positions_json: serde_json::Value = fetch_data(&positions_url, &env).await?;
    let all_positions: Vec<Position> = positions_json
        .as_array()
        .cloned()
        .unwrap_or_default()
        .into_iter()
        .filter_map(|v| serde_json::from_value::<Position>(v).ok())
        .filter(|pos: &Position| pos.size > ZERO_THRESHOLD)
        .collect();

    if all_positions.is_empty() {
        println!("\n🎉 No open positions for this wallet.");
        return Ok(());
    }

    let redeemable_positions: Vec<_> = all_positions
        .iter()
        .filter(|pos| {
            (pos.cur_price >= RESOLVED_HIGH || pos.cur_price <= RESOLVED_LOW)
                && pos.redeemable == Some(true)
        })
        .collect();

    let active_positions: Vec<_> = all_positions
        .iter()
        .filter(|pos| pos.cur_price > RESOLVED_LOW && pos.cur_price < RESOLVED_HIGH)
        .collect();

    println!("\n📊 Positions: total {} | redeemable {} | active {}",
        all_positions.len(),
        redeemable_positions.len(),
        active_positions.len(),
    );

    if redeemable_positions.is_empty() {
        println!("\n✅ Nothing redeemable right now.");
        return Ok(());
    }

    let mut seen: HashSet<String> = HashSet::new();
    let mut conditions: Vec<[u8; 32]> = Vec::new();
    for pos in &redeemable_positions {
        let cid = pos.condition_id.trim();
        if seen.insert(cid.to_lowercase()) {
            conditions.push(parse_condition_id(cid)?);
        }
    }

    println!(
        "\n🔄 Redeeming {} unique condition(s) via RPC (primary: your RPC_URL, then fallbacks)...",
        conditions.len()
    );

    let rpc_urls = polygon_rpc_urls(&env.rpc_url);
    let outcomes = redeem_conditions_via_rpc(
        &rpc_urls,
        &env.private_key,
        &env.proxy_wallet,
        &env.usdc_contract_address,
        &conditions,
        env.preview_mode,
    )
    .await?;

    let mut ok = 0u32;
    for (cid, h) in &outcomes {
        match h {
            Some(tx) => {
                println!("✅ {}  https://polygonscan.com/tx/0x{:x}", cid, tx);
                ok += 1;
            }
            None => println!("   (preview) {}", cid),
        }
    }

    let total_value: f64 = redeemable_positions.iter().map(|p| p.current_value).sum();
    println!("\n════════════════════════════════════════════════════");
    println!("Done. Tx submitted: {} | Approx notional ~ ${:.2}", ok, total_value);
    println!("════════════════════════════════════════════════════\n");

    Ok(())
}
