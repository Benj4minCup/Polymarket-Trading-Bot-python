use anyhow::Result;
use std::sync::Arc;
use tokio::time::{interval, Duration};
use crate::config::Env;
use crate::interfaces::{UserActivity, UserPosition};
use crate::utils::{fetch_data, get_my_balance, post_order, logger::{Logger, TradeDetails}};
use mongodb::Database;
use polymarket_client_sdk_v2::clob::Client as ClobClient;
use polymarket_client_sdk_v2::auth::state::Authenticated;
use polymarket_client_sdk_v2::auth::Normal;
use serde_json::Value;

pub async fn start_trade_executor(
    _clob_client: Arc<ClobClient<Authenticated<Normal>>>,
    env: Arc<Env>,
    _db: Arc<Database>,
) -> Result<()> {
    Logger::success(&format!(
        "Trade executor ready for {} trader(s)",
        env.user_addresses.len()
    ));

    if env.trade_aggregation_enabled {
        Logger::info(&format!(
            "Trade aggregation enabled: {}s window, ${} minimum",
            env.trade_aggregation_window_seconds,
            1.0 // TRADE_AGGREGATION_MIN_TOTAL_USD
        ));
    }

    let mut check_interval = interval(Duration::from_millis(300));
    let mut last_check = std::time::Instant::now();

    loop {
        check_interval.tick().await;

        // Check for ready aggregated trades if enabled
        if env.trade_aggregation_enabled {
            // TODO: Implement trade aggregation logic
        }

        // Update waiting message
        if last_check.elapsed().as_millis() > 300 {
            if env.trade_aggregation_enabled {
                // TODO: Show buffered count
                Logger::waiting(env.user_addresses.len(), None);
            } else {
                Logger::waiting(env.user_addresses.len(), None);
            }
            last_check = std::time::Instant::now();
        }
    }
}

/// Parse one Polymarket data-api `positions` item into `UserPosition` (copy-trade sell path).
fn user_position_from_data_api(p: &Value) -> Option<UserPosition> {
    let asset = p.get("asset").and_then(|v| v.as_str())?.to_string();
    let condition_id = p.get("conditionId").and_then(|v| v.as_str())?.to_string();
    let size = p.get("size").and_then(|v| v.as_f64())?;
    let avg_price = p
        .get("avgPrice")
        .and_then(|v| v.as_f64())
        .or_else(|| p.get("avg_price").and_then(|v| v.as_f64()))
        .unwrap_or(0.0);
    let proxy_wallet = p
        .get("proxyWallet")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let current_value = p
        .get("currentValue")
        .and_then(|v| v.as_f64())
        .unwrap_or(0.0);
    let cur_price = p
        .get("curPrice")
        .and_then(|v| v.as_f64())
        .unwrap_or(0.0);
    let title = p
        .get("title")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let slug = p
        .get("slug")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let icon = p
        .get("icon")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let event_slug = p
        .get("eventSlug")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let outcome = p
        .get("outcome")
        .and_then(|v| v.as_str())
        .unwrap_or("")
        .to_string();
    let outcome_index = p
        .get("outcomeIndex")
        .and_then(|v| v.as_i64())
        .unwrap_or(0) as i32;

    Some(UserPosition {
        id: None,
        proxy_wallet,
        asset,
        condition_id,
        size,
        avg_price,
        initial_value: 0.0,
        current_value,
        cash_pnl: 0.0,
        percent_pnl: 0.0,
        total_bought: 0.0,
        realized_pnl: 0.0,
        percent_realized_pnl: 0.0,
        cur_price,
        redeemable: p.get("redeemable").and_then(|v| v.as_bool()).unwrap_or(false),
        mergeable: p.get("mergeable").and_then(|v| v.as_bool()).unwrap_or(false),
        title,
        slug,
        icon,
        event_slug,
        outcome,
        outcome_index,
        opposite_outcome: String::new(),
        opposite_asset: String::new(),
        end_date: String::new(),
        negative_risk: false,
    })
}

fn find_user_position(positions: &[Value], condition_id: &str) -> Option<UserPosition> {
    positions
        .iter()
        .find(|p| {
            p.get("conditionId")
                .and_then(|v| v.as_str())
                .map(|c| c == condition_id)
                .unwrap_or(false)
        })
        .and_then(user_position_from_data_api)
}

pub async fn execute_trade_directly(
    trade: &UserActivity,
    user_address: &str,
    clob_client: &ClobClient<Authenticated<Normal>>,
    env: &Env,
    _db: &Database,
    signer: &alloy::signers::local::PrivateKeySigner,
) -> Result<()> {
    let (market_cat, market_ok) = crate::config::market_filter::is_market_allowed(
        &env.market_copy_filter,
        &trade.slug,
        &trade.event_slug,
        &trade.title,
    );
    if !market_ok {
        Logger::info(&format!(
            "⏭ Skipping trade — market {} disabled (slug={} title={})",
            market_cat.label(),
            if trade.slug.is_empty() {
                trade.event_slug.as_str()
            } else {
                trade.slug.as_str()
            },
            trade.title
        ));
        return Ok(());
    }

    Logger::clear_line();
    Logger::header("⚡ NEW TRADE TO COPY");
    Logger::info(&format!("Market filter: {}", market_cat.label()));

    let trade_details = TradeDetails {
        asset: Some(trade.asset.clone()),
        side: Some(trade.side.clone()),
        amount: Some(trade.usdc_size),
        price: Some(trade.price),
        slug: Some(trade.slug.clone()),
        event_slug: Some(trade.event_slug.clone()),
        transaction_hash: Some(trade.transaction_hash.clone()),
        title: Some(trade.title.clone()),
    };
    Logger::trade(user_address, &trade.side, &trade_details);

    let is_buy = trade.side.eq_ignore_ascii_case("BUY");

    let (my_balance, my_position_opt, user_position_opt, user_balance) = if is_buy {
        let my_balance = get_my_balance(&env.proxy_wallet, env).await?;
        Logger::info(&format!(
            "⚡ Fast copy BUY: balance ${:.2} (skipped 2× data-api position fetches for lower latency)",
            my_balance
        ));
        (my_balance, None, None, 0.0)
    } else {
        let my_positions_url = format!(
            "https://data-api.polymarket.com/positions?user={}",
            env.proxy_wallet
        );
        let user_positions_url = format!(
            "https://data-api.polymarket.com/positions?user={}",
            user_address
        );

        let (my_res, user_res, balance_res) = tokio::join!(
            fetch_data(&my_positions_url, env),
            fetch_data(&user_positions_url, env),
            get_my_balance(&env.proxy_wallet, env),
        );

        let my_positions: Vec<Value> = my_res?
            .as_array()
            .cloned()
            .unwrap_or_default();
        let user_positions: Vec<Value> = user_res?
            .as_array()
            .cloned()
            .unwrap_or_default();
        let my_balance = balance_res?;

        let user_balance: f64 = user_positions
            .iter()
            .map(|p| p.get("currentValue").and_then(|v| v.as_f64()).unwrap_or(0.0))
            .sum();

        let my_position_opt = find_user_position(&my_positions, &trade.condition_id);
        let user_position_opt = find_user_position(&user_positions, &trade.condition_id);

        Logger::balance(my_balance, user_balance, user_address);

        (
            my_balance,
            my_position_opt,
            user_position_opt,
            user_balance,
        )
    };

    post_order(
        clob_client,
        if is_buy { "buy" } else { "sell" },
        my_position_opt.as_ref(),
        user_position_opt.as_ref(),
        trade,
        my_balance,
        user_balance,
        user_address,
        &env.copy_strategy_config,
        env,
        _db,
        signer,
    )
    .await?;

    Logger::separator();
    Ok(())
}
