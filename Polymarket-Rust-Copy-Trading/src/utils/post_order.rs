//! Post order execution.
//! Handles 'buy', 'sell', and 'merge' order strategies.

use anyhow::Result;
use chrono::{DateTime, Utc};
use polymarket_client_sdk_v2::auth::state::Authenticated;
use polymarket_client_sdk_v2::auth::Normal;
use polymarket_client_sdk_v2::clob::Client as ClobClient;
use polymarket_client_sdk_v2::clob::types::{Amount, OrderType, Side};
use polymarket_client_sdk_v2::types::Decimal;
use alloy::primitives::U256;
use alloy::signers::local::PrivateKeySigner;
use rust_decimal::prelude::ToPrimitive;
use std::str::FromStr;
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use crate::interfaces::{UserActivity, UserPosition};
use crate::config::{
    calculate_order_size, get_trade_multiplier, CopyStrategyConfig, Env, OrderSizeCalculation,
};
use crate::utils::{
    clob_builder_attach::attach_optional_polymarket_builder_code, fetch_data, logger::Logger,
};
use mongodb::Database;

const MIN_ORDER_SIZE_TOKENS: f64 = 1.0; // Minimum order size in tokens for SELL/MERGE orders
/// Polymarket minimum \$1 collateral notional for typical market BUY orders (pUSD/USDC-scale).
const POLYMARKET_MIN_BUY_USD: f64 = 1.0;

/// Market BUY: CLOB rejects maker (USDC) notional with more than 2 fractional digits
/// (`invalid amounts … maker amount supports a max accuracy of 2 decimals`).
#[inline]
fn round_market_buy_usdc_to_api(usd: f64) -> Result<Decimal> {
    Decimal::from_str(&format!("{:.2}", usd))
        .map_err(|e| anyhow::anyhow!("Invalid market-buy USDC amount: {}", e))
}

/// Limit-order prices must match the CLOB minimum tick size (SDK validates `price.scale()`).
async fn limit_order_price_decimal(
    clob_client: &ClobClient<Authenticated<Normal>>,
    token_id: U256,
    price: f64,
) -> Result<Decimal> {
    let min_tick = clob_client
        .tick_size(token_id)
        .await?
        .minimum_tick_size
        .as_decimal();
    let scale = min_tick.scale();
    let p = Decimal::from_str(&format!("{:.12}", price))
        .map_err(|e| anyhow::anyhow!("Invalid limit price: {}", e))?
        .trunc_with_scale(scale);
    if p < min_tick || p > Decimal::ONE - min_tick {
        anyhow::bail!(
            "Limit price {} out of range for minimum tick {} (expected between {} and {})",
            p,
            min_tick,
            min_tick,
            Decimal::ONE - min_tick
        );
    }
    Ok(p)
}

/// CLOB limit orders: outcome `size` may have at most 2 decimal places (SDK `LOT_SIZE_SCALE`).
fn limit_order_shares_decimal(shares: f64) -> Result<Decimal> {
    let d = Decimal::from_str(&format!("{:.12}", shares))
        .map_err(|e| anyhow::anyhow!("Invalid limit order size: {}", e))?;
    Ok(d.trunc_with_scale(2))
}

/// CLOB: only `GTD` may use a non-zero expiration (polymarket-client-sdk limit `build` validation).
fn limit_order_expiration(order_type: &OrderType) -> Result<DateTime<Utc>> {
    if matches!(order_type, OrderType::GTD) {
        let exp_secs = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs() + 90;
        DateTime::from_timestamp(exp_secs as i64, 0)
            .ok_or_else(|| anyhow::anyhow!("Invalid timestamp"))
    } else {
        Ok(DateTime::<Utc>::UNIX_EPOCH)
    }
}

/// Extract error message from order response 
#[allow(dead_code)]
fn extract_order_error(response: &serde_json::Value) -> Option<String> {
    if response.is_null() {
        return None;
    }

    if let Some(s) = response.as_str() {
        return Some(s.to_string());
    }

    if let Some(obj) = response.as_object() {
        // Check direct error field
        if let Some(error_val) = obj.get("error") {
            if let Some(s) = error_val.as_str() {
                return Some(s.to_string());
            }
            if let Some(nested) = error_val.as_object() {
                if let Some(err) = nested.get("error").and_then(|v| v.as_str()) {
                    return Some(err.to_string());
                }
                if let Some(msg) = nested.get("message").and_then(|v| v.as_str()) {
                    return Some(msg.to_string());
                }
            }
        }

        // Check errorMsg field
        if let Some(s) = obj.get("errorMsg").and_then(|v| v.as_str()) {
            return Some(s.to_string());
        }

        // Check message field
        if let Some(s) = obj.get("message").and_then(|v| v.as_str()) {
            return Some(s.to_string());
        }
    }

    None
}

/// Check if error is insufficient balance or allowance
fn is_insufficient_balance_or_allowance_error(message: Option<&str>) -> bool {
    let Some(msg) = message else {
        return false;
    };
    let lower = msg.to_lowercase();
    lower.contains("not enough balance") || lower.contains("allowance")
}

/// Get order book from CLOB API
async fn get_order_book(env: &Env, asset: &str) -> Result<serde_json::Value> {
    let book_url = format!(
        "{}/book?token_id={}",
        env.clob_http_url.trim_end_matches('/'),
        asset
    );
    fetch_data(&book_url, env).await
}

/// Post order execution
pub async fn post_order(
    clob_client: &ClobClient<Authenticated<Normal>>,
    condition: &str,
    my_position: Option<&UserPosition>,
    user_position: Option<&UserPosition>,
    trade: &UserActivity,
    my_balance: f64,
    user_balance: f64,
    user_address: &str,
    config: &CopyStrategyConfig,
    env: &Env,
    _db: &Database,
    signer: &PrivateKeySigner,
) -> Result<()> {
    // Preview mode: simulate execution without actually placing orders
    if env.preview_mode {
        Logger::info("🔍 PREVIEW MODE: Simulating order execution (no actual trades will be placed)");
    }

    match condition {
        "merge" => {
            execute_merge_strategy(clob_client, trade, my_position, user_address, env, signer).await?;
        }
        "buy" => {
            execute_buy_strategy(
                clob_client,
                trade,
                my_position,
                my_balance,
                user_balance,
                user_address,
                config,
                env,
                signer,
            )
            .await?;
        }
        "sell" => {
            execute_sell_strategy(
                clob_client,
                trade,
                my_position,
                user_position,
                user_address,
                config,
                env,
                signer,
            )
            .await?;
        }
        _ => {
            Logger::error(&format!("Unknown condition: {}", condition));
        }
    }
    Ok(())
}

/// Execute MERGE strategy
async fn execute_merge_strategy(
    clob_client: &ClobClient<Authenticated<Normal>>,
    trade: &UserActivity,
    my_position: Option<&UserPosition>,
    _user_address: &str,
    env: &Env,
    signer: &PrivateKeySigner,
) -> Result<()> {
    Logger::info("Executing MERGE strategy...");

    let my_position = match my_position {
        Some(p) => p,
        None => {
            Logger::warning("No position to merge");
            return Ok(());
        }
    };

    let asset = &trade.asset;
    if asset.is_empty() {
        Logger::warning("No asset specified");
        return Ok(());
    }

    let mut remaining = my_position.size;

    // Check minimum order size
    if remaining < MIN_ORDER_SIZE_TOKENS {
        Logger::warning(&format!(
            "Position size ({:.2} tokens) too small to merge - skipping",
            remaining
        ));
        return Ok(());
    }

    let mut retry = 0u32;

    while remaining > 0.0 && retry < env.retry_limit {
        let order_book = get_order_book(env, asset).await?;
        let bids = order_book
            .get("bids")
            .and_then(|b| b.as_array())
            .ok_or_else(|| anyhow::anyhow!("No bids in order book"))?;

        if bids.is_empty() {
            Logger::warning("No bids available in order book");
            break;
        }

        // Find best bid (maximum price)
        let best_bid = bids
            .iter()
            .filter_map(|b| {
                let price: f64 = b.get("price").and_then(|p| p.as_str()).and_then(|s| s.parse().ok())?;
                let size: f64 = b.get("size").and_then(|s| s.as_str()).and_then(|s| s.parse().ok())?;
                Some((price, size))
            })
            .max_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));

        let (best_price, best_size) = match best_bid {
            Some(bid) => bid,
            None => {
                Logger::warning("No valid bids found");
                break;
            }
        };

        Logger::info(&format!("Best bid: {} @ ${}", best_size, best_price));

        let sell_amount = remaining.min(best_size);
        if sell_amount < MIN_ORDER_SIZE_TOKENS {
            Logger::info("Remaining amount below minimum - completing sell");
            break;
        }

        let size_decimal = limit_order_shares_decimal(sell_amount)?;
        let shares_for_order = size_decimal.to_f64().unwrap_or(sell_amount);
        if shares_for_order <= 0.0 {
            Logger::warning("Limit sell size rounds to zero — skipping slice");
            break;
        }

        // Preview mode: simulate order without actually placing it
        if env.preview_mode {
            Logger::order_result(
                true,
                &format!(
                    "[PREVIEW] Would sell {:.2} tokens at ${} (${:.2} total)",
                    shares_for_order,
                    best_price,
                    shares_for_order * best_price
                ),
            );
            remaining -= shares_for_order;
            retry = 0;
            continue;
        }

        // Create sell order
        let token_id = U256::from_str_radix(asset.trim_start_matches("0x"), 16)
            .or_else(|_| U256::from_str(asset))?;
        let price_decimal = limit_order_price_decimal(clob_client, token_id, best_price).await?;

        let exp = limit_order_expiration(&env.clob_order_type)?;

        let order = attach_optional_polymarket_builder_code(
            env.poly_builder_code,
            clob_client
                .limit_order()
                .token_id(token_id)
                .size(size_decimal)
                .price(price_decimal)
                .side(Side::Sell)
                .order_type(env.clob_order_type.clone())
                .expiration(exp),
        )
        .build()
        .await?;

        // Get signer from clob_client - this is a placeholder, actual implementation may differ
        // The SDK should handle signing internally
        let signed = clob_client.sign(signer, order).await?;
        let resp = clob_client.post_order(signed).await?;

        // Check response - PostOrderResponse has error_msg field
        let error_msg = resp.error_msg.as_deref();

        if resp.error_msg.as_ref().map(|s| s.is_empty()).unwrap_or(true) {
            retry = 0;
            Logger::order_result(
                true,
                &format!("Sold {:.2} tokens at ${}", shares_for_order, best_price),
            );
            remaining -= shares_for_order;
        } else {
            let error_str = error_msg.as_deref();
            if is_insufficient_balance_or_allowance_error(error_str) {
                Logger::warning(&format!(
                    "Order rejected: {}",
                    error_str.unwrap_or("Insufficient balance or allowance")
                ));
                break;
            }
            retry += 1;
            Logger::warning(&format!(
                "Order failed (attempt {}/{}){}",
                retry,
                env.retry_limit,
                error_str.map(|e| format!(" - {}", e)).unwrap_or_default()
            ));
        }
    }

    Ok(())
}

/// Execute BUY strategy
async fn execute_buy_strategy(
    clob_client: &ClobClient<Authenticated<Normal>>,
    trade: &UserActivity,
    my_position: Option<&UserPosition>,
    my_balance: f64,
    _user_balance: f64,
    _user_address: &str,
    config: &CopyStrategyConfig,
    env: &Env,
    signer: &PrivateKeySigner,
) -> Result<()> {
    Logger::info("Executing BUY strategy...");

    Logger::info(&format!("Your balance: ${:.2}", my_balance));
    Logger::info(&format!(
        "Trader bought: {:.6} outcome tokens (${:.2} notional)",
        trade.size, trade.usdc_size
    ));

    // Get current position size for position limit checks
    let current_position_value = my_position
        .map(|p| p.size * p.avg_price)
        .unwrap_or(0.0);

    let reference_price = if trade.price > 0.0 {
        trade.price
    } else if trade.size > 0.0 {
        trade.usdc_size / trade.size
    } else {
        0.0
    };

    let order_calc = calculate_order_size(
        config,
        trade.size,
        trade.usdc_size,
        reference_price,
        my_balance,
        current_position_value,
    );

    Logger::info(&format!("📊 {}", order_calc.reasoning));

    if order_calc.final_amount_tokens == 0.0 {
        Logger::warning(&format!("❌ Cannot execute: {}", order_calc.reasoning));
        if order_calc.below_minimum {
            Logger::warning("💡 Increase COPY_SIZE or wait for larger trades");
        }
        return Ok(());
    }

    // Optional fixed-price GTC limit buys (skip book take / drift guard).
    if let Some(fixed_price) = env.fixed_order_price {
        return execute_buy_fixed_gtc(
            clob_client,
            trade,
            &order_calc,
            my_balance,
            fixed_price,
            config,
            env,
            signer,
        )
        .await;
    }

    if env.copy_price_drift_max_abs > 0.0 {
        Logger::info(&format!(
            "Copy BUY price drift guard: proceed only if |trader_price − best_ask| ≤ {:.4} (per share, COPY_PRICE_DRIFT_MAX)",
            env.copy_price_drift_max_abs
        ));
    } else {
        Logger::info(
            "Copy BUY price drift guard: disabled (COPY_PRICE_DRIFT_MAX is 0)",
        );
    }

    let mut remaining = order_calc.final_amount_tokens;
    let mut available_balance = my_balance;
    let mut retry = 0u32;
    let mut total_bought_tokens = 0.0;

    while remaining > 0.0 && retry < env.retry_limit {
        let mut order_book = get_order_book(env, &trade.asset).await?;
        let mut asks = order_book
            .get("asks")
            .and_then(|a| a.as_array())
            .ok_or_else(|| anyhow::anyhow!("No asks in order book"))?;

        if asks.is_empty() {
            tokio::time::sleep(Duration::from_millis(25)).await;
            order_book = get_order_book(env, &trade.asset).await?;
            asks = order_book
                .get("asks")
                .and_then(|a| a.as_array())
                .ok_or_else(|| anyhow::anyhow!("No asks in order book"))?;
        }

        let best_ask = asks
            .iter()
            .filter_map(|a| {
                let price: f64 = a.get("price").and_then(|p| p.as_str()).and_then(|s| s.parse().ok())?;
                let size: f64 = a.get("size").and_then(|s| s.as_str()).and_then(|s| s.parse().ok())?;
                Some((price, size))
            })
            .min_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));

        let (best_price, best_size, book_best_ask) = if let Some(ask) = best_ask {
            (ask.0, ask.1, Some(ask.0))
        } else if asks.is_empty() {
            let p = reference_price.max(1e-9);
            Logger::warning(&format!(
                "No ask liquidity on book — sizing with reference price ${:.6} (trader fill; end-of-market fast path)",
                p
            ));
            (p, f64::INFINITY, None)
        } else {
            let p = reference_price.max(1e-9);
            Logger::warning(&format!(
                "Ask side not parseable — using reference price ${:.6}",
                p
            ));
            (p, f64::INFINITY, None)
        };

        Logger::info(&format!("Best ask: {} @ ${}", best_size, best_price));

        if env.copy_price_drift_max_abs > 0.0 {
            if let Some(bp) = book_best_ask {
                Logger::info(&format!(
                    "Price drift check: trader reference (implied) ${:.4} vs order book best ask ${:.4}",
                    reference_price, bp
                ));
            } else {
                Logger::info(&format!(
                    "Price drift check: trader reference (implied) ${:.4}; order book has no usable best ask",
                    reference_price
                ));
            }
            if reference_price <= 0.0 || !reference_price.is_finite() {
                Logger::warning(
                    "⏭️  Skipping copy BUY: price drift guard on but trader reference price is missing or invalid",
                );
                break;
            }
            let Some(ask_from_book) = book_best_ask else {
                Logger::warning(
                    "⏭️  Skipping copy BUY: price drift guard requires a parseable best ask from the book",
                );
                break;
            };
            let diff = (reference_price - ask_from_book).abs();
            Logger::info(&format!(
                "Price drift: |trader_ref − best_ask| = {:.4} (max allowed {:.4})",
                diff, env.copy_price_drift_max_abs
            ));
            if diff > env.copy_price_drift_max_abs {
                Logger::warning(&format!(
                    "⏭️  Skipping copy BUY: drift {:.4} exceeds COPY_PRICE_DRIFT_MAX {:.4}",
                    diff, env.copy_price_drift_max_abs
                ));
                break;
            }
            Logger::info("Price drift within limit — proceeding with this slice.");
        }

        if remaining < config.min_order_size_tokens {
            Logger::info(&format!(
                "Remaining outcome tokens ({:.6}) below MIN_ORDER_SIZE_TOKENS — completing trade",
                remaining
            ));
            break;
        }

        let slice_tokens_raw = remaining.min(best_size);
        let slice_after_max_cap = slice_tokens_raw.min(config.max_order_size_tokens);
        let token_order = slice_after_max_cap
            .max(config.min_order_size_tokens)
            .min(remaining)
            .min(best_size);

        const SLICE_EPS: f64 = 1e-9;
        if slice_after_max_cap + SLICE_EPS < slice_tokens_raw {
            Logger::info(&format!(
                "📌 MAX_ORDER_SIZE_TOKENS (book slice): raw {:.6} tokens → capped to {:.6}",
                slice_tokens_raw, slice_after_max_cap
            ));
        }
        if token_order > slice_after_max_cap + SLICE_EPS {
            Logger::info(&format!(
                "📌 MIN_ORDER_SIZE_TOKENS (book slice): raw {:.6} tokens → raised to {:.6}",
                slice_after_max_cap, token_order
            ));
        }

        let mut order_size_usd = token_order * best_price;

        if order_size_usd < POLYMARKET_MIN_BUY_USD {
            if available_balance >= POLYMARKET_MIN_BUY_USD {
                Logger::info(&format!(
                    "⚠️  Order notional ${:.2} is below Polymarket minimum $1.00, adjusting to $1.00",
                    order_size_usd
                ));
                order_size_usd = POLYMARKET_MIN_BUY_USD;
            } else {
                Logger::warning(&format!(
                    "❌ Cannot execute: order notional ${:.2} is below Polymarket minimum $1.00, and insufficient balance (${:.2}) to adjust",
                    order_size_usd, available_balance
                ));
                break;
            }
        }

        if available_balance < order_size_usd {
            Logger::warning(&format!(
                "Insufficient balance: Need ${:.2} but only have ${:.2}",
                order_size_usd, available_balance
            ));
            break;
        }

        let usdc_amount = round_market_buy_usdc_to_api(order_size_usd)?;
        let order_size_usd = usdc_amount
            .to_string()
            .parse::<f64>()
            .unwrap_or(order_size_usd);

        if order_size_usd + 1e-9 < POLYMARKET_MIN_BUY_USD {
            Logger::warning(
                "Order notional rounded below $1.00 — increase slice size or COPY_SIZE",
            );
            break;
        }

        let tokens_executed = order_size_usd / best_price;

        // Preview mode: simulate order without actually placing it
        if env.preview_mode {
            total_bought_tokens += tokens_executed;
            Logger::order_result(
                true,
                &format!(
                    "[PREVIEW] Would buy {:.6} tokens (${:.2} at ${})",
                    tokens_executed, order_size_usd, best_price
                ),
            );
            remaining = (remaining - tokens_executed).max(0.0);
            available_balance -= order_size_usd;
            retry = 0;
            continue;
        }

        // Create buy order
        let token_id = U256::from_str_radix(trade.asset.trim_start_matches("0x"), 16)
            .or_else(|_| U256::from_str(&trade.asset))?;

        let exp_secs = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs() + 90;
        let exp = DateTime::from_timestamp(exp_secs as i64, 0)
            .ok_or_else(|| anyhow::anyhow!("Invalid timestamp"))?;

        let balance_for_fees = Decimal::from_str(&format!("{:.2}", available_balance))
            .map_err(|e| anyhow::anyhow!("Invalid balance for CLOB fee sizing: {}", e))?;

        let order = attach_optional_polymarket_builder_code(
            env.poly_builder_code,
            clob_client
                .market_order()
                .token_id(token_id)
                .amount(Amount::usdc(usdc_amount)?)
                .side(Side::Buy)
                .order_type(env.clob_order_type.clone())
                .expiration(exp)
                .user_usdc_balance(balance_for_fees),
        )
        .build()
        .await?;

        let signed = clob_client.sign(signer, order).await?;
        let resp = clob_client.post_order(signed).await?;

        let error_msg = resp.error_msg.as_deref();

        if resp.error_msg.as_ref().map(|s| s.is_empty()).unwrap_or(true) {
            retry = 0;
            total_bought_tokens += tokens_executed;
            Logger::order_result(
                true,
                &format!(
                    "Bought {:.6} outcome tokens (${:.2} at ${})",
                    tokens_executed, order_size_usd, best_price
                ),
            );
            remaining = (remaining - tokens_executed).max(0.0);
            available_balance -= order_size_usd;
        } else {
            let error_str = error_msg;
            
            // Check if error is about minimum order size for market buy orders
            let is_min_size_error = error_str
                .map(|e| e.to_lowercase().contains("min size") || 
                         e.contains("invalid amount") && e.contains("min size"))
                .unwrap_or(false);
            
            if is_min_size_error && order_size_usd < POLYMARKET_MIN_BUY_USD && available_balance >= POLYMARKET_MIN_BUY_USD {
                Logger::info(&format!(
                    "⚠️  Order rejected due to minimum size. Retrying with Polymarket minimum $1.00 (was ${:.2})",
                    order_size_usd
                ));
                
                let adjusted_order_size = POLYMARKET_MIN_BUY_USD;
                let token_id_retry = U256::from_str_radix(trade.asset.trim_start_matches("0x"), 16)
                    .or_else(|_| U256::from_str(&trade.asset))?;
                let usdc_amount_retry = round_market_buy_usdc_to_api(adjusted_order_size)?;
                
                let exp_secs_retry = SystemTime::now().duration_since(UNIX_EPOCH)?.as_secs() + 90;
                let exp_retry = DateTime::from_timestamp(exp_secs_retry as i64, 0)
                    .ok_or_else(|| anyhow::anyhow!("Invalid timestamp"))?;
                
                let balance_retry =
                    Decimal::from_str(&format!("{:.2}", available_balance)).map_err(|e| {
                        anyhow::anyhow!("Invalid balance for CLOB fee sizing: {}", e)
                    })?;

                let order_retry = attach_optional_polymarket_builder_code(
                    env.poly_builder_code,
                    clob_client
                        .market_order()
                        .token_id(token_id_retry)
                        .amount(Amount::usdc(usdc_amount_retry)?)
                        .side(Side::Buy)
                        .order_type(env.clob_order_type.clone())
                        .expiration(exp_retry)
                        .user_usdc_balance(balance_retry),
                )
                .build()
                .await?;
                
                let signed_retry = clob_client.sign(signer, order_retry).await?;
                let resp_retry = clob_client.post_order(signed_retry).await?;
                
                if resp_retry.error_msg.as_ref().map(|s| s.is_empty()).unwrap_or(true) {
                    retry = 0;
                    let tokens_bought = adjusted_order_size / best_price;
                    total_bought_tokens += tokens_bought;
                    Logger::order_result(
                        true,
                        &format!(
                            "Bought {:.6} outcome tokens (${:.2} at ${}) [adjusted to minimum]",
                            tokens_bought, adjusted_order_size, best_price
                        ),
                    );
                    remaining = (remaining - tokens_bought).max(0.0);
                    available_balance -= adjusted_order_size;
                } else {
                    // Even $1.00 failed, log and break
                    Logger::warning(&format!(
                        "Order failed even with minimum $1.00: {}",
                        resp_retry.error_msg.as_deref().unwrap_or("Unknown error")
                    ));
                    break;
                }
            } else if is_insufficient_balance_or_allowance_error(error_str) {
                Logger::warning(&format!(
                    "Order rejected: {}",
                    error_str.unwrap_or("Insufficient balance or allowance")
                ));
                break;
            } else {
                retry += 1;
                Logger::warning(&format!(
                    "Order failed (attempt {}/{}){}",
                    retry,
                    env.retry_limit,
                    error_str.map(|e| format!(" - {}", e)).unwrap_or_default()
                ));
            }
        }
    }

    if total_bought_tokens > 0.0 {
        Logger::info(&format!(
            "📝 Tracked purchase: {:.2} tokens for future sell calculations",
            total_bought_tokens
        ));
    }

    Ok(())
}

/// Copy BUY as resting GTC limits at a fixed price (`FIXED_ORDER_PRICE`).
/// Token budget from copy strategy; no ask-book take / drift guard.
async fn execute_buy_fixed_gtc(
    clob_client: &ClobClient<Authenticated<Normal>>,
    trade: &UserActivity,
    order_calc: &OrderSizeCalculation,
    my_balance: f64,
    fixed_price: f64,
    config: &CopyStrategyConfig,
    env: &Env,
    signer: &PrivateKeySigner,
) -> Result<()> {
    Logger::info(&format!(
        "FIXED_ORDER_PRICE={:.4}: posting GTC limit BUY(s) at this price (skipping drift guard / ask take)",
        fixed_price
    ));

    let mut remaining = order_calc.final_amount_tokens;
    let mut available_balance = my_balance;
    let mut retry = 0u32;
    let mut total_posted_tokens = 0.0;

    while remaining > 0.0 && retry < env.retry_limit {
        if remaining < config.min_order_size_tokens {
            Logger::info(&format!(
                "Remaining outcome tokens ({:.6}) below MIN_ORDER_SIZE_TOKENS — completing trade",
                remaining
            ));
            break;
        }

        let slice_after_max_cap = remaining.min(config.max_order_size_tokens);
        let mut token_order = slice_after_max_cap
            .max(config.min_order_size_tokens)
            .min(remaining);

        const SLICE_EPS: f64 = 1e-9;
        if slice_after_max_cap + SLICE_EPS < remaining
            && remaining > config.max_order_size_tokens
        {
            Logger::info(&format!(
                "📌 MAX_ORDER_SIZE_TOKENS: remaining {:.6} → slice {:.6}",
                remaining, slice_after_max_cap
            ));
        }

        let mut order_size_usd = token_order * fixed_price;

        if order_size_usd < POLYMARKET_MIN_BUY_USD {
            if available_balance >= POLYMARKET_MIN_BUY_USD && fixed_price > 0.0 {
                let min_tokens = POLYMARKET_MIN_BUY_USD / fixed_price;
                Logger::info(&format!(
                    "⚠️  Order notional ${:.2} below $1.00 — raising size to ~{:.6} tokens at ${:.4}",
                    order_size_usd, min_tokens, fixed_price
                ));
                token_order = min_tokens.min(remaining).max(token_order);
                order_size_usd = token_order * fixed_price;
                if order_size_usd + 1e-9 < POLYMARKET_MIN_BUY_USD {
                    Logger::warning(
                        "❌ Cannot reach Polymarket $1.00 minimum with remaining tokens at FIXED_ORDER_PRICE",
                    );
                    break;
                }
            } else {
                Logger::warning(&format!(
                    "❌ Cannot execute: order notional ${:.2} is below $1.00, and insufficient balance (${:.2})",
                    order_size_usd, available_balance
                ));
                break;
            }
        }

        let size_decimal = limit_order_shares_decimal(token_order)?;
        let shares_for_order = size_decimal.to_f64().unwrap_or(token_order);
        if shares_for_order <= 0.0 {
            Logger::warning("Limit buy size rounds to zero — skipping");
            break;
        }
        order_size_usd = shares_for_order * fixed_price;

        if available_balance < order_size_usd {
            Logger::warning(&format!(
                "Insufficient balance: Need ${:.2} but only have ${:.2}",
                order_size_usd, available_balance
            ));
            break;
        }

        if env.preview_mode {
            total_posted_tokens += shares_for_order;
            Logger::order_result(
                true,
                &format!(
                    "[PREVIEW] Would post GTC limit BUY {:.6} tokens @ ${:.4} (${:.2})",
                    shares_for_order, fixed_price, order_size_usd
                ),
            );
            remaining = (remaining - shares_for_order).max(0.0);
            available_balance -= order_size_usd;
            retry = 0;
            continue;
        }

        let token_id = U256::from_str_radix(trade.asset.trim_start_matches("0x"), 16)
            .or_else(|_| U256::from_str(&trade.asset))?;
        let price_decimal =
            limit_order_price_decimal(clob_client, token_id, fixed_price).await?;
        let exp = limit_order_expiration(&OrderType::GTC)?;

        let order = attach_optional_polymarket_builder_code(
            env.poly_builder_code,
            clob_client
                .limit_order()
                .token_id(token_id)
                .size(size_decimal)
                .price(price_decimal)
                .side(Side::Buy)
                .order_type(OrderType::GTC)
                .expiration(exp),
        )
        .build()
        .await?;

        let signed = clob_client.sign(signer, order).await?;
        let resp = clob_client.post_order(signed).await?;
        let error_msg = resp.error_msg.as_deref();

        if resp.error_msg.as_ref().map(|s| s.is_empty()).unwrap_or(true) {
            retry = 0;
            total_posted_tokens += shares_for_order;
            Logger::order_result(
                true,
                &format!(
                    "Posted GTC limit BUY {:.6} tokens @ ${:.4} (${:.2})",
                    shares_for_order, fixed_price, order_size_usd
                ),
            );
            remaining = (remaining - shares_for_order).max(0.0);
            available_balance -= order_size_usd;
        } else if is_insufficient_balance_or_allowance_error(error_msg) {
            Logger::warning(&format!(
                "Order rejected: {}",
                error_msg.unwrap_or("Insufficient balance or allowance")
            ));
            break;
        } else {
            retry += 1;
            Logger::warning(&format!(
                "Order failed (attempt {}/{}){}",
                retry,
                env.retry_limit,
                error_msg.map(|e| format!(" - {}", e)).unwrap_or_default()
            ));
        }
    }

    if total_posted_tokens > 0.0 {
        Logger::info(&format!(
            "📝 Tracked GTC buy posts: {:.2} tokens (may rest unfilled)",
            total_posted_tokens
        ));
    }

    Ok(())
}

/// Execute SELL strategy
async fn execute_sell_strategy(
    clob_client: &ClobClient<Authenticated<Normal>>,
    trade: &UserActivity,
    my_position: Option<&UserPosition>,
    user_position: Option<&UserPosition>,
    _user_address: &str,
    config: &CopyStrategyConfig,
    env: &Env,
    signer: &PrivateKeySigner,
) -> Result<()> {
    Logger::info("Executing SELL strategy...");

    let my_position = match my_position {
        Some(p) => p,
        None => {
            Logger::warning("No position to sell");
            return Ok(());
        }
    };

    let remaining = if env.sell_all_on_trader_sell {
        // Any trader sell of this token → dump your full same-side balance immediately.
        Logger::info(&format!(
            "SELL_ALL_ON_TRADER_SELL=true → Selling all your {:.2} tokens (trader sold {:.2})",
            my_position.size, trade.size
        ));
        my_position.size
    } else if user_position.is_none() {
        // Trader sold entire position - we sell entire position too
        let remaining = my_position.size;
        Logger::info(&format!(
            "Trader closed entire position → Selling all your {:.2} tokens",
            remaining
        ));
        remaining
    } else {
        let user_pos = user_position.unwrap();
        // Calculate the % of position the trader is selling
        let trader_sell_percent = trade.size / (user_pos.size + trade.size);
        let trader_position_before = user_pos.size + trade.size;

        Logger::info(&format!(
            "Position comparison: Trader has {:.2} tokens, You have {:.2} tokens",
            trader_position_before, my_position.size
        ));
        Logger::info(&format!(
            "Trader selling: {:.2} tokens ({:.2}% of their position)",
            trade.size,
            trader_sell_percent * 100.0
        ));

        // Calculate sell size based on trader's percentage
        let base_sell_size = my_position.size * trader_sell_percent;

        // Apply tiered or single multiplier
        let multiplier = get_trade_multiplier(config, trade.usdc_size);
        let remaining = base_sell_size * multiplier;

        if multiplier != 1.0 {
            Logger::info(&format!(
                "Applying {}x multiplier (based on trader's ${:.2} order): {:.2} → {:.2} tokens",
                multiplier, trade.usdc_size, base_sell_size, remaining
            ));
        }
        remaining
    };

    if remaining <= 0.0 {
        Logger::warning("❌ Cannot execute: computed sell size is zero (nothing to sell)");
        return Ok(());
    }

    // Polymarket minimum sell is MIN_ORDER_SIZE_TOKENS; bump proportional copy up when possible.
    let mut remaining = if remaining < MIN_ORDER_SIZE_TOKENS {
        if my_position.size >= MIN_ORDER_SIZE_TOKENS {
            Logger::info(&format!(
                "Calculated sell {:.4} tokens < exchange minimum ({:.1}) — raising to {:.1} tokens",
                remaining, MIN_ORDER_SIZE_TOKENS, MIN_ORDER_SIZE_TOKENS
            ));
            MIN_ORDER_SIZE_TOKENS
        } else {
            Logger::warning(&format!(
                "❌ Cannot execute: Sell amount {:.4} tokens below minimum ({:.1}); position only {:.4}",
                remaining,
                MIN_ORDER_SIZE_TOKENS,
                my_position.size
            ));
            return Ok(());
        }
    } else {
        remaining
    };

    // Cap sell amount to available position size
    remaining = if remaining > my_position.size {
        Logger::warning(&format!(
            "⚠️  Calculated sell {:.2} tokens > Your position {:.2} tokens",
            remaining, my_position.size
        ));
        Logger::warning(&format!(
            "Capping to maximum available: {:.2} tokens",
            my_position.size
        ));
        my_position.size
    } else {
        remaining
    };

    if remaining < MIN_ORDER_SIZE_TOKENS {
        Logger::warning(&format!(
            "❌ Cannot execute: position {:.4} tokens is below exchange sell minimum ({:.1})",
            remaining, MIN_ORDER_SIZE_TOKENS
        ));
        return Ok(());
    }

    let mut retry = 0u32;

    while remaining > 0.0 && retry < env.retry_limit {
        let order_book = get_order_book(env, &trade.asset).await?;
        let bids = order_book
            .get("bids")
            .and_then(|b| b.as_array())
            .ok_or_else(|| anyhow::anyhow!("No bids in order book"))?;

        if bids.is_empty() {
            Logger::warning("No bids available in order book");
            break;
        }

        // Find best bid (maximum price)
        let best_bid = bids
            .iter()
            .filter_map(|b| {
                let price: f64 = b.get("price").and_then(|p| p.as_str()).and_then(|s| s.parse().ok())?;
                let size: f64 = b.get("size").and_then(|s| s.as_str()).and_then(|s| s.parse().ok())?;
                Some((price, size))
            })
            .max_by(|a, b| a.0.partial_cmp(&b.0).unwrap_or(std::cmp::Ordering::Equal));

        let (best_price, best_size) = match best_bid {
            Some(bid) => bid,
            None => {
                Logger::warning("No valid bids found");
                break;
            }
        };

        Logger::info(&format!("Best bid: {} @ ${}", best_size, best_price));

        if remaining < MIN_ORDER_SIZE_TOKENS {
            Logger::info("Remaining amount below minimum - completing trade");
            break;
        }

        let cap = remaining.min(best_size);
        let after_max = cap.min(config.max_order_size_tokens);
        let mut sell_amount = after_max;
        if sell_amount > 0.0 && sell_amount < config.min_order_size_tokens {
            if remaining >= config.min_order_size_tokens && best_size >= config.min_order_size_tokens {
                sell_amount = config
                    .min_order_size_tokens
                    .min(remaining)
                    .min(best_size);
            }
        }

        if sell_amount < MIN_ORDER_SIZE_TOKENS {
            Logger::info("Order amount below minimum - completing trade");
            break;
        }

        const SLICE_EPS: f64 = 1e-9;
        if after_max + SLICE_EPS < cap {
            Logger::info(&format!(
                "📌 MAX_ORDER_SIZE_TOKENS (sell slice): raw {:.6} tokens → capped to {:.6}",
                cap, after_max
            ));
        }

        let size_decimal = limit_order_shares_decimal(sell_amount)?;
        let shares_for_order = size_decimal.to_f64().unwrap_or(sell_amount);
        if shares_for_order <= 0.0 {
            Logger::warning("Limit sell size rounds to zero — skipping slice");
            break;
        }

        // Preview mode: simulate order without actually placing it
        if env.preview_mode {
            Logger::order_result(
                true,
                &format!(
                    "[PREVIEW] Would sell {:.2} tokens at ${} (${:.2} total)",
                    shares_for_order,
                    best_price,
                    shares_for_order * best_price
                ),
            );
            remaining -= shares_for_order;
            retry = 0;
            continue;
        }

        // Create sell order
        let token_id = U256::from_str_radix(trade.asset.trim_start_matches("0x"), 16)
            .or_else(|_| U256::from_str(&trade.asset))?;
        let price_decimal = limit_order_price_decimal(clob_client, token_id, best_price).await?;

        let exp = limit_order_expiration(&env.clob_order_type)?;

        let order = attach_optional_polymarket_builder_code(
            env.poly_builder_code,
            clob_client
                .limit_order()
                .token_id(token_id)
                .size(size_decimal)
                .price(price_decimal)
                .side(Side::Sell)
                .order_type(env.clob_order_type.clone())
                .expiration(exp),
        )
        .build()
        .await?;

        let signed = clob_client.sign(signer, order).await?;
        let resp = clob_client.post_order(signed).await?;

        let error_msg = resp.error_msg.as_deref();

        if resp.error_msg.as_ref().map(|s| s.is_empty()).unwrap_or(true) {
            retry = 0;
            Logger::order_result(
                true,
                &format!("Sold {:.2} tokens at ${}", shares_for_order, best_price),
            );
            remaining -= shares_for_order;
        } else {
            let error_str = error_msg;
            if is_insufficient_balance_or_allowance_error(error_str) {
                Logger::warning(&format!(
                    "Order rejected: {}",
                    error_str.unwrap_or("Insufficient balance or allowance")
                ));
                break;
            }
            retry += 1;
            Logger::warning(&format!(
                "Order failed (attempt {}/{}){}",
                retry,
                env.retry_limit,
                error_str.map(|e| format!(" - {}", e)).unwrap_or_default()
            ));
        }
    }

    Ok(())
}
