//! Per-user local history under `history/users/{user_id}_{sanitized_username}/`
//! (same layout as poly5m-endcycle-sniper). Appends JSON lines to `copy_trading_activity.jsonl`.

use chrono::{SecondsFormat, Utc};
use serde_json::{json, Map, Value};
use std::fs::{self, OpenOptions};
use std::io::Write;
use std::path::PathBuf;
use std::sync::Mutex;

static HISTORY_APPEND_LOCK: Mutex<()> = Mutex::new(());

/// Match poly5m `telegram_bot.user_keys._sanitize_username_for_filename`.
pub fn sanitize_username_for_filename(username: &str) -> String {
    let s = username.trim().trim_start_matches('@');
    if s.is_empty() || s.eq_ignore_ascii_case("n/a") {
        return String::new();
    }
    s.chars()
        .map(|c| {
            if c.is_alphanumeric() || c == '_' || c == '-' {
                c
            } else {
                '_'
            }
        })
        .take(64)
        .collect()
}

fn read_sanitized_username_from_meta(user_id: i64) -> Option<String> {
    let path = PathBuf::from("users").join(format!("{}.meta", user_id));
    let content = fs::read_to_string(path).ok()?;
    for line in content.lines() {
        let line = line.trim();
        if line.to_uppercase().starts_with("USERNAME=") {
            let val = line.split_once('=')?.1.trim();
            let s = sanitize_username_for_filename(val);
            return if s.is_empty() { None } else { Some(s) };
        }
    }
    None
}

/// Relative path `history/users/{id}` or `history/users/{id}_{username}`.
pub fn history_user_rel_dir(user_id: i64) -> String {
    match read_sanitized_username_from_meta(user_id) {
        Some(u) if !u.is_empty() => format!("history/users/{}_{}", user_id, u),
        _ => format!("history/users/{}", user_id),
    }
}

fn ensure_history_user_dir(user_id: i64) -> std::io::Result<PathBuf> {
    let p = PathBuf::from(history_user_rel_dir(user_id));
    fs::create_dir_all(&p)?;
    Ok(p)
}

fn append_jsonl(user_id: i64, line: &Value) -> std::io::Result<()> {
    let _g = HISTORY_APPEND_LOCK
        .lock()
        .map_err(|_| std::io::Error::new(std::io::ErrorKind::Other, "history lock poisoned"))?;
    let dir = ensure_history_user_dir(user_id)?;
    let path = dir.join("copy_trading_activity.jsonl");
    let mut f = OpenOptions::new().create(true).append(true).open(path)?;
    writeln!(f, "{}", serde_json::to_string(line)?)?;
    Ok(())
}

/// Plain-text trading bot log (mirrors terminal lines from `Logger`), e.g. poly5m `polybot5m.log`.
pub fn append_trading_history_log(user_id: i64, line: &str) -> std::io::Result<()> {
    let _g = HISTORY_APPEND_LOCK
        .lock()
        .map_err(|_| std::io::Error::new(std::io::ErrorKind::Other, "history lock poisoned"))?;
    let dir = ensure_history_user_dir(user_id)?;
    let path = dir.join("copy_trading.log");
    let ts = Utc::now().to_rfc3339_opts(SecondsFormat::Millis, true);
    let mut f = OpenOptions::new().create(true).append(true).open(path)?;
    writeln!(f, "[{}] {}", ts, line)?;
    Ok(())
}

/// Trade / order lines only (poly5m-style `execution.log`).
pub fn append_execution_history_log(user_id: i64, line: &str) -> std::io::Result<()> {
    let _g = HISTORY_APPEND_LOCK
        .lock()
        .map_err(|_| std::io::Error::new(std::io::ErrorKind::Other, "history lock poisoned"))?;
    let dir = ensure_history_user_dir(user_id)?;
    let path = dir.join("execution.log");
    let ts = Utc::now().to_rfc3339_opts(SecondsFormat::Millis, true);
    let mut f = OpenOptions::new().create(true).append(true).open(path)?;
    writeln!(f, "[{}] {}", ts, line)?;
    Ok(())
}

/// Append one JSON object (with `ts_utc`, `type`, and merged `extra`) to per-user activity log.
pub fn log_user_activity(user_id: i64, activity_type: &str, extra: Value) {
    let mut map = Map::new();
    map.insert(
        "ts_utc".to_string(),
        Value::String(Utc::now().to_rfc3339_opts(SecondsFormat::Millis, true)),
    );
    map.insert(
        "type".to_string(),
        Value::String(activity_type.to_string()),
    );
    match extra {
        Value::Object(o) => {
            for (k, v) in o {
                map.insert(k, v);
            }
        }
        v if !v.is_null() => {
            map.insert("detail".to_string(), v);
        }
        _ => {}
    }
    if let Err(e) = append_jsonl(user_id, &Value::Object(map)) {
        eprintln!("⚠️ log_user_activity: {}", e);
    }
}

/// Safe fields for env set logging (no secret values).
pub fn env_set_log_fields(var_name: &str, value: &str) -> Value {
    let sensitive = var_name.contains("PRIVATE")
        || var_name.contains("KEY")
        || var_name.contains("SECRET")
        || var_name.contains("PASSWORD")
        || var_name.contains("MONGO_URI")
        || var_name.contains("ADDRESS");
    if sensitive {
        json!({ "var": var_name, "value_redacted": true })
    } else {
        json!({
            "var": var_name,
            "value_len": value.len()
        })
    }
}
