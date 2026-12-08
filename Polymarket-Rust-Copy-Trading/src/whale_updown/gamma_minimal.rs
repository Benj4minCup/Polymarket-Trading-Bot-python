//! Fill `title` / `slug` / `event_slug` / `outcome` using Gamma when missing (mempool path).

use std::time::Duration;

use anyhow::Result;
use reqwest::Client;
use serde_json::Value;

use crate::interfaces::UserActivity;

const GAMMA: &str = "https://gamma-api.polymarket.com";

pub async fn enrich_activity_from_gamma(activity: &mut UserActivity, timeout_ms: u64) -> Result<()> {
    if activity.asset.is_empty() {
        return Ok(());
    }
    let client = Client::builder()
        .timeout(Duration::from_millis(timeout_ms.max(1000)))
        .build()?;
    let resp = client
        .get(format!("{}/markets", GAMMA))
        .query(&[("clob_token_ids", activity.asset.trim())])
        .send()
        .await?;
    if !resp.status().is_success() {
        return Ok(());
    }
    let val: Value = resp.json().await?;
    let Some(m) = val.as_array().and_then(|a| a.first()) else {
        return Ok(());
    };

    if activity.condition_id.is_empty() {
        if let Some(s) = m.get("conditionId").and_then(|v| v.as_str()) {
            activity.condition_id = s.to_string();
        }
    }
    if activity.title.is_empty() {
        if let Some(s) = m
            .get("question")
            .and_then(|v| v.as_str())
            .or_else(|| m.get("title").and_then(|v| v.as_str()))
        {
            activity.title = s.to_string();
        }
    }
    if activity.slug.is_empty() {
        if let Some(s) = m.get("slug").and_then(|v| v.as_str()) {
            activity.slug = s.to_string();
        }
    }
    if let Some(ev) = m.get("events").and_then(|v| v.as_array()).and_then(|a| a.first()) {
        if activity.event_slug.is_empty() {
            if let Some(s) = ev.get("slug").and_then(|v| v.as_str()) {
                activity.event_slug = s.to_string();
            }
        }
    }

    if activity.outcome.trim().is_empty() {
        outcome_from_token_match(m, activity);
    }

    Ok(())
}

fn outcome_from_token_match(market: &Value, activity: &mut UserActivity) {
    let tid = activity.asset.trim();
    if tid.is_empty() {
        return;
    }

    if let Some(arr) = market.get("tokens").and_then(|v| v.as_array()) {
        for t in arr {
            let id_match = t
                .get("tokenId")
                .or_else(|| t.get("token_id"))
                .and_then(|v| v.as_str())
                .map(|s| s == tid)
                .unwrap_or(false);
            if id_match {
                if let Some(o) = t.get("outcome").and_then(|v| v.as_str()) {
                    activity.outcome = o.to_string();
                    return;
                }
            }
        }
    }

    let outcomes = market.get("outcomes").and_then(|v| v.as_array());
    let tok_ids = market
        .get("clobTokenIds")
        .or_else(|| market.get("clob_token_ids"))
        .and_then(|v| v.as_array());
    if let (Some(outcomes), Some(ids)) = (outcomes, tok_ids) {
        for (i, idv) in ids.iter().enumerate() {
            let id_s = idv.as_str().unwrap_or("");
            if id_s == tid && i < outcomes.len() {
                if let Some(o) = outcomes[i].as_str() {
                    activity.outcome = o.to_string();
                    return;
                }
            }
        }
    }
}
