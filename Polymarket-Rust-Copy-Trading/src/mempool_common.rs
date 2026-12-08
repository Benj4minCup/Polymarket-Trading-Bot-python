//! Shared pending-tx parsing for mempool monitors (copy-trading bot + whale Up/Down worker).

use chrono::Utc;
use memchr::memmem;
use serde_json::Value;

use crate::interfaces::UserActivity;
use crate::config::MempoolWsProvider;

pub fn mempool_subscribe_message(provider: MempoolWsProvider, to_addrs: &[String]) -> Value {
    match provider {
        MempoolWsProvider::Alchemy => {
            let to_refs: Vec<&str> = to_addrs.iter().map(|s| s.as_str()).collect();
            serde_json::json!({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "eth_subscribe",
                "params": ["alchemy_pendingTransactions", {
                    "toAddress": to_refs,
                    "hashesOnly": false
                }]
            })
        }
        MempoolWsProvider::QuickNode => serde_json::json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "eth_subscribe",
            "params": ["newPendingTransactions", true]
        }),
    }
}

pub fn tx_to_matches_mempool_targets(tx: &Value, targets: &[String]) -> bool {
    let Some(to_raw) = tx.get("to").and_then(|v| v.as_str()) else {
        return false;
    };
    if to_raw.is_empty() {
        return false;
    }
    let to_norm = to_raw.trim().to_lowercase();
    targets
        .iter()
        .any(|t| t.trim().to_lowercase() == to_norm)
}

pub fn tx_hash_from_pending_result(result: &Value) -> Option<&str> {
    result
        .get("hash")
        .or_else(|| result.get("transactionHash"))
        .and_then(|v| v.as_str())
}

pub fn tx_input_from_pending_result(result: &Value) -> Option<&str> {
    result
        .get("input")
        .or_else(|| result.get("data"))
        .and_then(|v| v.as_str())
}

pub fn raw_address_40_bytes(addr: &str) -> Vec<u8> {
    addr.trim_start_matches("0x")
        .trim_start_matches("0X")
        .to_lowercase()
        .into_bytes()
}

pub fn padded_address_word(addr: &str) -> Vec<u8> {
    let h = addr.trim_start_matches("0x").trim_start_matches("0X").to_lowercase();
    format!("000000000000000000000000{}", h).into_bytes()
}

pub fn pending_msg_matches_any_trader(haystack: &[u8], user_addresses: &[String]) -> bool {
    for addr in user_addresses {
        let raw = raw_address_40_bytes(addr);
        if raw.len() != 40 {
            continue;
        }
        let padded = padded_address_word(addr);
        if memmem::find(haystack, &raw).is_some() || memmem::find(haystack, &padded).is_some() {
            return true;
        }
        if contains_bytes_ignore_case_slow(haystack, &raw)
            || contains_bytes_ignore_case_slow(haystack, &padded)
        {
            return true;
        }
    }
    false
}

#[inline(never)]
fn contains_bytes_ignore_case_slow(haystack: &[u8], needle: &[u8]) -> bool {
    if needle.is_empty() || needle.len() > haystack.len() {
        return false;
    }
    haystack.windows(needle.len()).any(|w| {
        w.iter()
            .zip(needle.iter())
            .all(|(h, n)| h.to_ascii_lowercase() == *n)
    })
}

#[inline(never)]
fn find_bytes_ignore_case_slow(haystack: &[u8], needle: &[u8]) -> Option<usize> {
    if needle.is_empty() || needle.len() > haystack.len() {
        return None;
    }
    haystack.windows(needle.len()).position(|w| {
        w.iter()
            .zip(needle.iter())
            .all(|(h, n)| h.to_ascii_lowercase() == *n)
    })
}

pub fn find_trader_padded_offset_in_input(input_bytes: &[u8], user_addresses: &[String]) -> Option<usize> {
    for addr in user_addresses {
        let padded = padded_address_word(addr);
        if let Some(pos) = memmem::find(input_bytes, &padded) {
            return Some(pos);
        }
        if let Some(pos) = find_bytes_ignore_case_slow(input_bytes, &padded) {
            return Some(pos);
        }
    }
    None
}

pub fn extract_subscription_id(text: &str) -> Option<String> {
    if let Ok(val) = serde_json::from_str::<Value>(text) {
        if val.get("params").is_none() && val.get("method").is_none() {
            if let Some(s) = val.get("result").and_then(|r| r.as_str()) {
                return Some(s.to_string());
            }
        }
    }
    let idx = text.find("\"result\":\"")?;
    let start = idx + 10;
    let rest = text.get(start..)?;
    let end = rest.find('"')?;
    Some(rest[..end].to_string())
}

pub fn try_bootstrap_sub_id_from_params(val: &Value, sub_id: &mut Option<String>) {
    if sub_id.is_some() {
        return;
    }
    if let Some(sid) = val
        .get("params")
        .and_then(|p| p.get("subscription"))
        .and_then(|s| s.as_str())
    {
        *sub_id = Some(sid.to_string());
    }
}

#[inline(always)]
pub fn parse_hex_u64_chunk(s: &str) -> u64 {
    let trimmed = s.trim_start_matches('0');
    if trimmed.is_empty() {
        0
    } else {
        u64::from_str_radix(trimmed, 16).unwrap_or(0)
    }
}

pub fn hex_word_to_decimal_token_id(token_hex: &str) -> String {
    let h = token_hex.strip_prefix("0x").unwrap_or(token_hex);
    let trimmed = h.trim_start_matches('0');
    if trimmed.is_empty() {
        return "0".to_string();
    }
    if trimmed.len() <= 32 {
        if let Ok(v) = u128::from_str_radix(trimmed, 16) {
            return v.to_string();
        }
    }
    if h.len() >= 64 {
        let slice = &h[h.len() - 64..];
        if let Ok(bytes) = hex::decode(slice) {
            let mut arr = [0u8; 32];
            if bytes.len() == 32 {
                arr.copy_from_slice(&bytes);
                let u = alloy::primitives::U256::from_be_slice(&arr);
                return u.to_string();
            }
        }
    }
    String::new()
}

pub fn parse_mempool_order(
    sub_id: &Option<String>,
    msg_sub: &str,
    base: usize,
    tx_hash: &str,
    trader_wallet: &str,
    user_addresses: &[String],
    input: &str,
) -> Option<UserActivity> {
    if sub_id.as_deref() != Some(msg_sub) {
        return None;
    }
    if input.len() < base + 640 {
        return None;
    }

    let token_id_hex = input.get(base + 192..base + 256)?;
    let maker_amt = parse_hex_u64_chunk(input.get(base + 256..base + 320)?);
    let taker_amt = parse_hex_u64_chunk(input.get(base + 320..base + 384)?);
    let side_val = parse_hex_u64_chunk(input.get(base + 576..base + 640)?);

    let side_str = if side_val == 0 { "BUY" } else { "SELL" };
    let (usd, shares) = if side_val == 0 {
        (maker_amt as f64 / 1e6, taker_amt as f64 / 1e6)
    } else {
        (taker_amt as f64 / 1e6, maker_amt as f64 / 1e6)
    };

    if shares <= 0.0 {
        return None;
    }

    let price = usd / shares;
    let token_decimal = hex_word_to_decimal_token_id(token_id_hex);

    let trader_idx = user_addresses
        .iter()
        .position(|a| a.eq_ignore_ascii_case(trader_wallet))?;

    Some(UserActivity {
        id: None,
        proxy_wallet: user_addresses[trader_idx].clone(),
        timestamp: Utc::now().timestamp_millis(),
        condition_id: String::new(),
        r#type: "MEMPOOL".to_string(),
        size: shares,
        usdc_size: usd,
        transaction_hash: tx_hash.to_string(),
        price,
        asset: token_decimal,
        side: side_str.to_string(),
        outcome_index: 0,
        title: String::new(),
        slug: String::new(),
        icon: String::new(),
        event_slug: String::new(),
        outcome: String::new(),
        name: String::new(),
        pseudonym: String::new(),
        bio: String::new(),
        profile_image: String::new(),
        profile_image_optimized: String::new(),
        bot: false,
        bot_executed_time: 0,
        my_bought_size: None,
    })
}

pub fn wallet_from_input_offset(input: &str, base: usize, user_addresses: &[String]) -> Option<String> {
    let end = base.checked_add(64)?;
    let word = input.get(base..end)?;
    let addr_hex = word.get(24..64)?;
    if addr_hex.len() != 40 {
        return None;
    }
    let addr_lower = addr_hex.to_ascii_lowercase();
    user_addresses
        .iter()
        .find(|a| {
            a.trim_start_matches("0x")
                .trim_start_matches("0X")
                .to_lowercase()
                == addr_lower
        })
        .cloned()
}

/// If this WS text contains a parsable mempool trade from one of `whales`, return it.
pub fn try_parse_mempool_activity(
    text: &str,
    sub_id: &mut Option<String>,
    to_addrs: &[String],
    whales: &[String],
) -> Option<UserActivity> {
    if sub_id.is_none() && text.contains("\"result\"") {
        if let Some(id) = extract_subscription_id(text) {
            *sub_id = Some(id);
        }
    }

    let val: Value = serde_json::from_str(text).ok()?;
    try_bootstrap_sub_id_from_params(&val, sub_id);

    if let Some(params) = val.get("params") {
        if params.get("subscription").is_some() {
            if let Some(result) = params.get("result") {
                if result.is_string() {
                    return None;
                }
                if result.is_object() && !tx_to_matches_mempool_targets(result, to_addrs) {
                    return None;
                }
            }
        }
    }

    if !pending_msg_matches_any_trader(text.as_bytes(), whales) {
        return None;
    }

    let params = val.get("params")?;
    let msg_sub = params.get("subscription").and_then(|s| s.as_str())?;
    if sub_id.as_deref() != Some(msg_sub) {
        return None;
    }
    let result = params.get("result")?;
    if !result.is_object() {
        return None;
    }
    let input = tx_input_from_pending_result(result)?;
    let tx_hash = tx_hash_from_pending_result(result)?;

    let input_bytes = input.as_bytes();
    let base = find_trader_padded_offset_in_input(input_bytes, whales)?;
    let trader_wallet = wallet_from_input_offset(input, base, whales)?;
    parse_mempool_order(
        sub_id,
        msg_sub,
        base,
        tx_hash,
        &trader_wallet,
        whales,
        input,
    )
}
