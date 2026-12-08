//! Telegram Bot UI for Polymarket Copy Trading Bot
//! 
//! Provides a Telegram interface to:
//! - Manage environment variables (stored in users/{user_id} files)
//! - Validate setup
//! - Run bot binaries from target/release/
//! - View logs in real-time
//! - Stop running processes

use std::collections::HashMap;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::Arc;
use teloxide::prelude::*;
use teloxide::types::{BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, MessageId};
use tokio::io::{AsyncBufReadExt, BufReader};
use tokio::process::{Command as TokioCommand, Child as TokioChild};
use tokio::sync::Mutex;
use std::process::Stdio;

use polymarket_copy_trading_bot_rust::utils::local_user_history::{
    env_set_log_fields, history_user_rel_dir, log_user_activity,
};
use serde_json::json;

// Process management - store tokio Child processes
type ProcessMap = Arc<Mutex<HashMap<String, (TokioChild, MessageId)>>>;

// Helper functions for user config management
fn get_user_config_path(user_id: i64) -> PathBuf {
    PathBuf::from("users").join(format!("{}", user_id))
}

fn get_user_meta_path(user_id: i64) -> PathBuf {
    PathBuf::from("users").join(format!("{}.meta", user_id))
}

fn ensure_users_directory() -> std::io::Result<()> {
    fs::create_dir_all("users")
}

fn initialize_user_config(user_id: i64) -> std::io::Result<()> {
    ensure_users_directory()?;
    let user_config_path = get_user_config_path(user_id);
    
    // If user config already exists, verify it's readable and return
    if user_config_path.exists() {
        // Verify the file is actually readable (not just a directory or broken symlink)
        if user_config_path.is_file() {
            // Try to read it to ensure it's valid
            fs::metadata(&user_config_path)?;
            return Ok(());
        } else {
            // Path exists but is not a file - remove it and recreate
            fs::remove_file(&user_config_path).ok();
        }
    }
    
    // Try to copy from .config.example, otherwise create a template
    let template_content = if Path::new(".config.example").exists() {
        let content = fs::read_to_string(".config.example")?;
        // Process the content to uncomment default values
        process_template_content(&content)
    } else {
        // Create a basic template if .config.example doesn't exist
        "# User Configuration File\n# Generated automatically\n\n".to_string()
    };
    
    // Write the file
    fs::write(&user_config_path, template_content)?;
    
    // Verify the file was actually created and is readable
    if !user_config_path.exists() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::Other,
            format!("File was not created: {}", user_config_path.display())
        ));
    }
    
    // Verify it's a file and not a directory
    if !user_config_path.is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::Other,
            format!("Path exists but is not a file: {}", user_config_path.display())
        ));
    }
    
    // Verify we can read metadata (ensures file is accessible)
    fs::metadata(&user_config_path)?;
    
    Ok(())
}

fn initialize_user_meta(user_id: i64, username: &str, name: &str) -> std::io::Result<()> {
    ensure_users_directory()?;
    let user_meta_path = get_user_meta_path(user_id);
    
    // Create or update meta file with user information
    let meta_content = format!("USERNAME={}\nNAME={}\n", username, name);
    fs::write(&user_meta_path, meta_content)?;
    
    // Verify the file was actually created and is readable
    if !user_meta_path.exists() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::Other,
            format!("Meta file was not created: {}", user_meta_path.display())
        ));
    }
    
    // Verify it's a file and not a directory
    if !user_meta_path.is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::Other,
            format!("Path exists but is not a file: {}", user_meta_path.display())
        ));
    }
    
    // Verify we can read metadata (ensures file is accessible)
    fs::metadata(&user_meta_path)?;
    
    Ok(())
}

fn process_template_content(content: &str) -> String {
    let mut lines: Vec<String> = Vec::new();
    let default_vars: Vec<(&str, &str)> = vec![
        ("COPY_STRATEGY", "PERCENTAGE"),
        ("COPY_SIZE", "10.0"),
        ("MAX_ORDER_SIZE_TOKENS", "100.0"),
        ("MIN_ORDER_SIZE_TOKENS", "1.0"),
        ("CLOB_ORDER_TYPE", "FOK"),
    ];
    
    let mut found_vars: std::collections::HashSet<&str> = std::collections::HashSet::new();
    
    for line in content.lines() {
        let trimmed = line.trim();
        let mut processed = false;
        
        // Check if this line contains any of the default variables
        for (var, default_value) in &default_vars {
            if trimmed.contains(&format!("{}=", var)) {
                found_vars.insert(*var);
                
                // If it's commented, uncomment it and ensure it has the default value
                if trimmed.starts_with("#") {
                    // Uncomment the line
                    let uncommented = trimmed.trim_start_matches('#').trim_start();
                    // Extract the variable name and check if value exists
                    if let Some(equals_pos) = uncommented.find('=') {
                        let var_part = &uncommented[..equals_pos].trim();
                        let value_part = &uncommented[equals_pos + 1..].trim();
                        // If value is empty or placeholder, use default
                        if value_part.is_empty() || value_part.contains("your_") || value_part.contains("here") {
                            lines.push(format!("{}={}", var, default_value));
                        } else {
                            lines.push(uncommented.to_string());
                        }
                    } else {
                        lines.push(uncommented.to_string());
                    }
                } else {
                    // Already uncommented, keep as-is
                    lines.push(line.to_string());
                }
                processed = true;
                break;
            }
        }
        
        if !processed {
            lines.push(line.to_string());
        }
    }
    
    // Add any missing default variables (they should already be in .config.example, but ensure they exist)
    let mut result = lines.join("\n");
    for (var, default_value) in &default_vars {
        if !found_vars.contains(*var) {
            // Add after the "# OPTIONAL SETTINGS" section
            if let Some(pos) = result.find("# OPTIONAL SETTINGS") {
                if let Some(newline_pos) = result[pos..].find('\n') {
                    let insert_pos = pos + newline_pos + 1;
                    result.insert_str(insert_pos, &format!("\n{}={}", var, default_value));
                }
            } else {
                result.push_str(&format!("\n{}={}", var, default_value));
            }
        }
    }
    
    result
}

fn read_user_config(user_id: i64) -> String {
    let user_config_path = get_user_config_path(user_id);
    fs::read_to_string(&user_config_path).unwrap_or_default()
}

fn write_user_config(user_id: i64, content: &str) -> std::io::Result<()> {
    let user_config_path = get_user_config_path(user_id);
    fs::write(&user_config_path, content)
}

fn parse_env_file(content: &str) -> HashMap<String, String> {
    content
        .lines()
        .filter_map(|line| {
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                return None;
            }
            let parts: Vec<&str> = line.splitn(2, '=').collect();
            if parts.len() == 2 {
                Some((parts[0].trim().to_string(), parts[1].trim().to_string()))
            } else {
                None
            }
        })
        .collect()
}

fn format_env_file(vars: &HashMap<String, String>) -> String {
    let mut lines = Vec::new();
    for (key, value) in vars.iter() {
        lines.push(format!("{}={}", key, value));
    }
    lines.join("\n")
}

#[tokio::main]
async fn main() {
    dotenvy::dotenv().ok();
    
    let bot_token = std::env::var("TELEGRAM_BOT_TOKEN")
        .expect("TELEGRAM_BOT_TOKEN environment variable is required. Get it from @BotFather on Telegram.");
    
    let bot = Bot::new(bot_token);
    let processes: ProcessMap = Arc::new(Mutex::new(HashMap::new()));
    
    println!("🤖 Telegram bot starting...");
    
    // Set bot commands menu
    let commands = vec![
        BotCommand::new("start", "get started with the bot"),
        BotCommand::new("menu", "view main menu"),
        BotCommand::new("help", "tips and frequently asked questions"),
    ];
    if let Err(e) = bot.set_my_commands(commands).await {
        eprintln!("⚠️ Failed to set bot commands: {}", e);
    } else {
        println!("✅ Bot commands menu set successfully");
    }
    
    let handler = dptree::entry()
        .branch(Update::filter_message().endpoint(handle_message_command))
        .branch(Update::filter_callback_query().endpoint(handle_callback_query));
    
    Dispatcher::builder(bot, handler)
        .dependencies(dptree::deps![processes])
        .enable_ctrlc_handler()
        .build()
        .dispatch()
        .await;
}

async fn handle_message_command(bot: Bot, msg: Message) -> ResponseResult<()> {
    if let Some(text) = msg.text() {
        match text {
            "/start" | "/menu" => {
                let user_id = msg.chat.id.0;
                let username = msg.chat.username().map(|s| s.to_string()).unwrap_or_else(|| "N/A".to_string());
                let first_name = msg.chat.first_name().map(|s| s.to_string()).unwrap_or_else(|| "N/A".to_string());
                
                println!("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━");
                println!("👤 User Started Bot");
                println!("   User ID: {}", user_id);
                println!("   Username: @{}", username);
                println!("   Name: {}", first_name);
                println!("   Config: users/{}", user_id);
                println!("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━");
                
                // Initialize user config file
                match initialize_user_config(user_id) {
                    Err(e) => {
                        eprintln!("⚠️ Failed to initialize user config for {}: {}", user_id, e);
                    }
                    Ok(_) => {
                        // Verify the file actually exists before logging success
                        let user_config_path = get_user_config_path(user_id);
                        if user_config_path.exists() && user_config_path.is_file() {
                            println!("✅ User config file initialized: users/{}", user_id);
                        } else {
                            eprintln!("⚠️ Config initialization reported success but file not found: users/{}", user_id);
                        }
                    }
                }
                
                // Initialize user meta file
                if let Err(e) = initialize_user_meta(user_id, &username, &first_name) {
                    eprintln!("⚠️ Failed to initialize user meta file for {}: {}", user_id, e);
                } else {
                    println!("✅ User meta file initialized: users/{}.meta", user_id);
                }

                log_user_activity(
                    user_id,
                    "session_start",
                    json!({
                        "username": username,
                        "name": first_name,
                        "history_dir": history_user_rel_dir(user_id)
                    }),
                );
                
                // Send notification message
                bot.send_message(msg.chat.id, "Notification: Your usage has been sent to the server owner. Thanks for using the bot!")
                    .await?;
                
                send_main_menu(&bot, msg.chat.id).await?;
            }
            "/help" => {
                let user_id = msg.chat.id.0;
                log_user_activity(user_id, "help_command", json!({}));
                handle_help_command(&bot, msg.chat.id).await?;
            }
            cmd if cmd.starts_with("/set ") => {
                handle_set_command(&bot, msg.chat.id, cmd, Some(msg.id)).await?;
            }
            _ => {
                bot.send_message(msg.chat.id, "Use /start or /menu to see the main menu.")
                    .await?;
            }
        }
    }
    Ok(())
}

async fn handle_callback_query(
    bot: Bot,
    q: CallbackQuery,
    processes: ProcessMap,
) -> ResponseResult<()> {
    if let Some(data) = q.data {
        if let Some(msg) = q.message {
            let chat_id = msg.chat.id;
            log_user_activity(
                chat_id.0,
                "callback",
                json!({ "data": data.as_str() }),
            );

            match data.as_str() {
                "manage_env" => {
                    handle_manage_env_with_edit(&bot, chat_id, Some(msg.id)).await?;
                }
                "run_setup" => {
                    handle_run_binary(&bot, chat_id, "setup", processes.clone(), msg.id).await?;
                }
                "run_health_check" => {
                    handle_run_binary(&bot, chat_id, "health_check", processes.clone(), msg.id).await?;
                }
                "run_check_allowance" => {
                    handle_run_binary(&bot, chat_id, "check_allowance", processes.clone(), msg.id).await?;
                }
                "run_verify_allowance" => {
                    handle_run_binary(&bot, chat_id, "verify_allowance", processes.clone(), msg.id).await?;
                }
                "run_set_token_allowance" => {
                    handle_run_binary(&bot, chat_id, "set_token_allowance", processes.clone(), msg.id).await?;
                }
                "run_check_proxy" => {
                    handle_run_binary(&bot, chat_id, "check_proxy_wallet", processes.clone(), msg.id).await?;
                }
                "run_check_both" => {
                    handle_run_binary(&bot, chat_id, "check_both_wallets", processes.clone(), msg.id).await?;
                }
                "run_check_stats" => {
                    handle_run_binary(&bot, chat_id, "check_my_stats", processes.clone(), msg.id).await?;
                }
                "run_check_activity" => {
                    handle_run_binary(&bot, chat_id, "check_recent_activity", processes.clone(), msg.id).await?;
                }
                "run_check_pnl" => {
                    handle_run_binary(&bot, chat_id, "check_pnl_discrepancy", processes.clone(), msg.id).await?;
                }
                "run_manual_sell" => {
                    handle_run_binary(&bot, chat_id, "manual_sell", processes.clone(), msg.id).await?;
                }
                "run_sell_large" => {
                    handle_run_binary(&bot, chat_id, "sell_large_positions", processes.clone(), msg.id).await?;
                }
                "run_close_stale" => {
                    handle_run_binary(&bot, chat_id, "close_stale_positions", processes.clone(), msg.id).await?;
                }
                "run_close_resolved" => {
                    handle_run_binary(&bot, chat_id, "close_resolved_positions", processes.clone(), msg.id).await?;
                }
                "run_redeem_resolved" => {
                    handle_run_binary(&bot, chat_id, "redeem_resolved_positions", processes.clone(), msg.id).await?;
                }
                "run_transfer_to_gnosis" => {
                    handle_run_binary(&bot, chat_id, "transfer_usdc_from_proxy", processes.clone(), msg.id).await?;
                }
                "run_find_traders" => {
                    handle_run_binary(&bot, chat_id, "find_best_traders", processes.clone(), msg.id).await?;
                }
                "run_find_low_risk" => {
                    handle_run_binary(&bot, chat_id, "find_low_risk_traders", processes.clone(), msg.id).await?;
                }
                "run_scan_traders" => {
                    handle_run_binary(&bot, chat_id, "scan_best_traders", processes.clone(), msg.id).await?;
                }
                "run_scan_markets" => {
                    handle_run_binary(&bot, chat_id, "scan_traders_from_markets", processes.clone(), msg.id).await?;
                }
                "run_simulate" => {
                    handle_run_binary(&bot, chat_id, "simulate_profitability", processes.clone(), msg.id).await?;
                }
                "run_simulate_old" => {
                    handle_run_binary(&bot, chat_id, "simulate_profitability_old_logic", processes.clone(), msg.id).await?;
                }
                "run_compare" => {
                    handle_run_binary(&bot, chat_id, "compare_results", processes.clone(), msg.id).await?;
                }
                "run_fetch_history" => {
                    handle_run_binary(&bot, chat_id, "fetch_historical_trades", processes.clone(), msg.id).await?;
                }
                "run_aggregate" => {
                    handle_run_binary(&bot, chat_id, "aggregate_results", processes.clone(), msg.id).await?;
                }
                "run_audit" => {
                    handle_run_binary(&bot, chat_id, "audit_copy_trading_algorithm", processes.clone(), msg.id).await?;
                }
                "run_audit_fixed" => {
                    handle_run_binary(&bot, chat_id, "audit_copy_trading_algorithm_fixed", processes.clone(), msg.id).await?;
                }
                "run_check_positions_detailed" => {
                    handle_run_binary(&bot, chat_id, "check_positions_detailed", processes.clone(), msg.id).await?;
                }
                "run_find_my_eoa" => {
                    handle_run_binary(&bot, chat_id, "find_my_eoa", processes.clone(), msg.id).await?;
                }
                "run_find_real_proxy_wallet" => {
                    handle_run_binary(&bot, chat_id, "find_real_proxy_wallet", processes.clone(), msg.id).await?;
                }
                "run_find_gnosis_safe_proxy" => {
                    handle_run_binary(&bot, chat_id, "find_gnosis_safe_proxy", processes.clone(), msg.id).await?;
                }
                "run_compute_gnosis_safe_address" => {
                    handle_run_binary(&bot, chat_id, "compute_gnosis_safe_address", processes.clone(), msg.id).await?;
                }
                "run_swap_native_to_bridged_usdc" => {
                    handle_run_binary(&bot, chat_id, "swap_native_to_bridged_usdc", processes.clone(), msg.id).await?;
                }
                "run_run_simulations" => {
                    handle_run_binary(&bot, chat_id, "run_simulations", processes.clone(), msg.id).await?;
                }
                "run_trigger_auto_claim" => {
                    handle_run_binary(&bot, chat_id, "trigger_auto_claim", processes.clone(), msg.id).await?;
                }
                "run_auto_claim_test" => {
                    handle_run_binary(&bot, chat_id, "auto_claim_test", processes.clone(), msg.id).await?;
                }
                "run_main_bot" => {
                    handle_run_binary(&bot, chat_id, "polymarket-copy-trading-bot-rust", processes.clone(), msg.id).await?;
                }
                "more_commands" => {
                    handle_more_commands_with_edit(&bot, chat_id, Some(msg.id)).await?;
                }
                "back_to_menu" => {
                    send_main_menu_with_edit(&bot, chat_id, Some(msg.id)).await?;
                }
                cmd if cmd.starts_with("stop_") => {
                    // Process key format: stop_binary_name_user_id or stop_binary_name (for backward compatibility)
                    let process_key = cmd.strip_prefix("stop_").unwrap();
                    // Answer callback query immediately to remove loading state
                    bot.answer_callback_query(q.id.clone()).await?;
                    handle_stop_process(&bot, chat_id, process_key, processes.clone()).await?;
                    return Ok(()); // Return early to skip general answer
                }
                "preview_mode_premium" => {
                    bot.answer_callback_query(q.id.clone())
                        .text("PREVIEW_MODE is a premium feature. Contact support to enable live trading.")
                        .show_alert(true)
                        .await?;
                    return Ok(()); // Return early to skip general answer
                }
                cmd if cmd.starts_with("set_env_") => {
                    let var_name = cmd.strip_prefix("set_env_").unwrap();
                    // Check if it's a boolean variable
                    if var_name == "TRADE_AGGREGATION_ENABLED" {
                        handle_prompt_bool_var(&bot, chat_id, var_name, msg.id).await?;
                    } else {
                        handle_prompt_env_var(&bot, chat_id, var_name, msg.id).await?;
                    }
                }
                cmd if cmd.starts_with("set_bool_") => {
                    // Format: set_bool_VAR_NAME_true or set_bool_VAR_NAME_false
                    let rest = cmd.strip_prefix("set_bool_").unwrap();
                    if let Some((var_name, value)) = rest.rsplit_once('_') {
                        let bool_value = value == "true";
                        handle_set_bool_var(&bot, chat_id, var_name, bool_value, msg.id).await?;
                    }
                }
                _ => {}
            }
        } else {
            return Ok(());
        }
        
        // Answer callback query to remove loading state
        bot.answer_callback_query(q.id).await?;
    }
    Ok(())
}

async fn send_main_menu(bot: &Bot, chat_id: ChatId) -> ResponseResult<()> {
    send_main_menu_with_edit(bot, chat_id, None).await
}

async fn send_main_menu_with_edit(bot: &Bot, chat_id: ChatId, edit_msg_id: Option<MessageId>) -> ResponseResult<()> {
    let keyboard = InlineKeyboardMarkup::new(vec![
        vec![InlineKeyboardButton::callback("⚙️ Manage Environment Variables", "manage_env")],
        vec![InlineKeyboardButton::callback("🏥 Health Check", "run_health_check")],
        vec![InlineKeyboardButton::callback("💰 Check Allowance", "run_check_allowance")],
        vec![InlineKeyboardButton::callback("▶️ Run Main Bot", "run_main_bot")],
        vec![InlineKeyboardButton::callback("📋 More Commands", "more_commands")],
    ]);
    
    let message_text = "🤖 *Polymarket Copy Trading Bot*\n\nSelect an action:";
    
    if let Some(msg_id) = edit_msg_id {
        bot.edit_message_text(chat_id, msg_id, message_text)
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await?;
    } else {
        bot.send_message(chat_id, message_text)
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await?;
    }
    
    Ok(())
}

async fn handle_help_command(bot: &Bot, chat_id: ChatId) -> ResponseResult<()> {
    let help_text = r#"📖 *Help & FAQ*

*Getting Started:*
1\. Use `/start` or `/menu` to open the main menu
2\. Click "⚙️ Manage Environment Variables" to configure your settings
3\. Click "🏥 Health Check" to verify your configuration
4\. Use `/set VAR_NAME value` to set environment variables

*Main Commands:*
• `/start` or `/menu` \- Open main menu
• `/help` \- Show this help message
• `/set VAR_NAME value` \- Set an environment variable

*Environment Variables:*
• `USER_ADDRESSES` \- Comma\-separated trader addresses to copy
• `PROXY_WALLET` \- Your account wallet address for executing trades
• `WALLET_TYPE` \- AUTO, EOA, PROXY, GNOSIS\_SAFE, or DEPOSIT\_WALLET
• `PRIVATE_KEY` \- Your wallet's private key \(keep secret\!\)
• `CLOB_HTTP_URL` \- Polymarket CLOB HTTP endpoint
• `CLOB_WS_URL` \- Polymarket CLOB WebSocket endpoint
• `RPC_URL` \- Blockchain RPC URL
• `USDC_CONTRACT_ADDRESS` \- USDC contract address

*Tips:*
• Boolean variables \(like `TRADE_AGGREGATION_ENABLED`\) show True/False buttons
• Other variables use `/set VAR_NAME value` command
• Your config is stored in `users/{your_user_id}` file
• Always validate your setup before running the bot

*Need more help?*
Check the README\.md file or contact support\."#;

    bot.send_message(chat_id, help_text)
        .parse_mode(teloxide::types::ParseMode::MarkdownV2)
        .await?;
    
    Ok(())
}

async fn handle_more_commands(bot: &Bot, chat_id: ChatId) -> ResponseResult<()> {
    handle_more_commands_with_edit(bot, chat_id, None).await
}

async fn handle_more_commands_with_edit(bot: &Bot, chat_id: ChatId, edit_msg_id: Option<MessageId>) -> ResponseResult<()> {
    let keyboard = InlineKeyboardMarkup::new(vec![
        vec![
            InlineKeyboardButton::callback("🔐 Verify Allowance", "run_verify_allowance"),
            InlineKeyboardButton::callback("🔑 Set Token Allowance", "run_set_token_allowance")
        ],
        vec![
            InlineKeyboardButton::callback("🔍 Check Proxy", "run_check_proxy"),
            InlineKeyboardButton::callback("🔍 Check Both", "run_check_both")
        ],
        vec![
            InlineKeyboardButton::callback("📊 Check Stats", "run_check_stats"),
            InlineKeyboardButton::callback("📋 Check Activity", "run_check_activity")
        ],
        vec![
            InlineKeyboardButton::callback("💵 Check PnL", "run_check_pnl"),
            InlineKeyboardButton::callback("📊 Check Positions", "run_check_positions_detailed")
        ],
        vec![
            InlineKeyboardButton::callback("💸 Manual Sell", "run_manual_sell"),
            InlineKeyboardButton::callback("💸 Sell Large", "run_sell_large")
        ],
        vec![
            InlineKeyboardButton::callback("⏰ Close Stale", "run_close_stale"),
            InlineKeyboardButton::callback("✅ Close Resolved", "run_close_resolved")
        ],
        vec![
            InlineKeyboardButton::callback("🎁 Redeem Resolved", "run_redeem_resolved"),
            InlineKeyboardButton::callback("🔐 Transfer USDC", "run_transfer_to_gnosis")
        ],
        vec![
            InlineKeyboardButton::callback("🔍 Find My EOA", "run_find_my_eoa"),
            InlineKeyboardButton::callback("🔍 Find Proxy Wallet", "run_find_real_proxy_wallet")
        ],
        vec![
            InlineKeyboardButton::callback("🔍 Find Gnosis Safe", "run_find_gnosis_safe_proxy"),
            InlineKeyboardButton::callback("🔧 Compute Gnosis", "run_compute_gnosis_safe_address")
        ],
        vec![
            InlineKeyboardButton::callback("💱 Swap Native USDC", "run_swap_native_to_bridged_usdc"),
            InlineKeyboardButton::callback("⚙️ Setup", "run_setup")
        ],
        vec![
            InlineKeyboardButton::callback("🔍 Find Traders", "run_find_traders"),
            InlineKeyboardButton::callback("🛡️ Find Low Risk", "run_find_low_risk")
        ],
        vec![
            InlineKeyboardButton::callback("🔍 Scan Traders", "run_scan_traders"),
            InlineKeyboardButton::callback("📊 Scan Markets", "run_scan_markets")
        ],
        vec![
            InlineKeyboardButton::callback("🧪 Simulate", "run_simulate"),
            InlineKeyboardButton::callback("🧪 Simulate Old", "run_simulate_old")
        ],
        vec![
            InlineKeyboardButton::callback("🧪 Run Simulations", "run_run_simulations"),
            InlineKeyboardButton::callback("📊 Compare", "run_compare")
        ],
        vec![
            InlineKeyboardButton::callback("📜 Fetch History", "run_fetch_history"),
            InlineKeyboardButton::callback("📊 Aggregate", "run_aggregate")
        ],
        vec![
            InlineKeyboardButton::callback("🔍 Audit", "run_audit"),
            InlineKeyboardButton::callback("🔍 Audit Fixed", "run_audit_fixed")
        ],
        vec![
            InlineKeyboardButton::callback("🎯 Trigger Auto Claim", "run_trigger_auto_claim"),
            InlineKeyboardButton::callback("🧪 Auto Claim Test", "run_auto_claim_test")
        ],
        vec![InlineKeyboardButton::callback("◀️ Back to Menu", "back_to_menu")],
    ]);
    
    let message_text = "📋 *More Commands*\n\nSelect a command:";
    
    if let Some(msg_id) = edit_msg_id {
        bot.edit_message_text(chat_id, msg_id, message_text)
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await?;
    } else {
        bot.send_message(chat_id, message_text)
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await?;
    }
    
    Ok(())
}

async fn handle_manage_env(bot: &Bot, chat_id: ChatId) -> ResponseResult<()> {
    handle_manage_env_with_edit(bot, chat_id, None).await
}

async fn handle_manage_env_with_edit(bot: &Bot, chat_id: ChatId, edit_msg_id: Option<MessageId>) -> ResponseResult<()> {
    // Common environment variables from the project (excluding ones with defaults in .config.example)
    // Variables with defaults that are removed from UI:
    // - CLOB_HTTP_URL (default: https://clob.polymarket.com)
    // - CLOB_WS_URL (default: wss://clob-ws.polymarket.com)
    // - USDC_CONTRACT_ADDRESS (default: 0x2791Bca1f2de4661ED88A30C99A7a9449Aa84174)
    let common_vars = vec![
        "USER_ADDRESSES",
        "PROXY_WALLET",
        "WALLET_TYPE",
        "PRIVATE_KEY",
        "RPC_URL",
        "MONGO_URI",
        "COPY_STRATEGY",
        "COPY_SIZE",
        "MAX_ORDER_SIZE_TOKENS",
        "MIN_ORDER_SIZE_TOKENS",
        "CLOB_ORDER_TYPE",
        "FIXED_ORDER_PRICE",
        "TAKE_PROFIT_PERCENT",
        "STOP_LOSS_PERCENT",
    ];
    
    // Read current user config file
    let user_id = chat_id.0;
    let current_env = read_user_config(user_id);
    let current_vars = parse_env_file(&current_env);
    
    // Create keyboard with environment variables
    let mut keyboard_buttons: Vec<Vec<InlineKeyboardButton>> = Vec::new();
    
    for var in common_vars.iter() {
        let value = current_vars.get(*var).cloned().unwrap_or_default();
        let display = if value.is_empty() {
            format!("{}: (not set)", var)
        } else if var.contains("KEY") || var.contains("PRIVATE") || var.contains("ADDRESS") {
            format!("{}: ***", var)
        } else {
            let truncated = if value.len() > 20 {
                format!("{}...", &value[..20])
            } else {
                value
            };
            format!("{}: {}", var, truncated)
        };
        keyboard_buttons.push(vec![
            InlineKeyboardButton::callback(display, format!("set_env_{}", var))
        ]);
    }
    
    // Add PREVIEW_MODE as non-editable (premium only)
    let preview_mode_value = current_vars.get("PREVIEW_MODE").cloned().unwrap_or_else(|| "true".to_string());
    let preview_display = format!("🔒 PREVIEW_MODE: {} (Premium Only)", preview_mode_value);
    keyboard_buttons.push(vec![
        InlineKeyboardButton::callback(preview_display, "preview_mode_premium")
    ]);
    
    keyboard_buttons.push(vec![InlineKeyboardButton::callback("◀️ Back to Menu", "back_to_menu")]);
    
    let keyboard = InlineKeyboardMarkup::new(keyboard_buttons);
    let message_text = "⚙️ *Environment Variables*\n\nSelect a variable to edit:\n\nUse `/set VAR\\_NAME value` to set a variable\\.";
    
    if let Some(msg_id) = edit_msg_id {
        // Edit existing message
        bot.edit_message_text(chat_id, msg_id, message_text)
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await?;
    } else {
        // Send new message
        bot.send_message(chat_id, message_text)
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await?;
    }
    
    Ok(())
}

async fn handle_prompt_env_var(bot: &Bot, chat_id: ChatId, var_name: &str, callback_msg_id: MessageId) -> ResponseResult<()> {
    let message = match var_name {
        "USER_ADDRESSES" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Comma\\-separated list of trader addresses to copy from*\n\n*Multiple addresses can be set in two ways:*\n\n1\\. *Comma\\-separated:*\n`/set {} 0x1234...,0x5678...,0x9abc...`\n\n2\\. *JSON array:*\n`/set {} [\"0x1234...\", \"0x5678...\", \"0x9abc...\"]`\n\n*Example:*\n`/set {} 0x1234567890123456789012345678901234567890,0xabcdefabcdefabcdefabcdefabcdefabcdefabcd`",
                var_name, var_name, var_name, var_name, var_name
            )
        }
        "PROXY_WALLET" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Your account wallet address \\(holds funds / executes trades\\)*\n\n*Example:*\n`/set {} 0x1234567890123456789012345678901234567890`",
                var_name, var_name, var_name
            )
        }
        "WALLET_TYPE" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*CLOB wallet type: AUTO \\(default\\), EOA, PROXY, GNOSIS\\_SAFE, or DEPOSIT\\_WALLET*\n\n*Set DEPOSIT\\_WALLET for Polymarket accounts created on/after May 2026\\.*\n\n*Example:*\n`/set {} DEPOSIT\\_WALLET`",
                var_name, var_name, var_name
            )
        }
        "PRIVATE_KEY" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Your wallet's private key \\(64\\-character hex string, no 0x prefix\\)*\n\n⚠️ *KEEP THIS SECRET\\! Never share or commit to git\\!*\n\n*Example:*\n`/set {} 0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef`",
                var_name, var_name, var_name
            )
        }
        "RPC_URL" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*RPC URL for blockchain interactions*\n\n*Example:*\n`/set {} https://polygon\\-rpc\\.com`",
                var_name, var_name, var_name
            )
        }
        "MONGO_URI" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*MongoDB connection URI \\(optional, defaults to localhost\\)*\n\n*Example:*\n`/set {} mongodb://localhost:27017/polymarket\\_copytrading`",
                var_name, var_name, var_name
            )
        }
        "COPY_STRATEGY" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Copy strategy: PERCENTAGE, FIXED, or ADAPTIVE \\(% / outcome tokens — see COPY\\_SIZE\\)*\n\n*Example:*\n`/set {} PERCENTAGE`",
                var_name, var_name, var_name
            )
        }
        "COPY_SIZE" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*For PERCENTAGE: percent of trader's outcome token size\\. For FIXED: outcome tokens to buy per copied trade\\. ADAPTIVE uses token\\-based size with USD threshold from env\\.*\n\n*Example:*\n`/set {} 10\\.0`",
                var_name, var_name, var_name
            )
        }
        "MAX_ORDER_SIZE_TOKENS" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Max outcome tokens per order slice \\(copy trade cap\\)*\n\n*Example:*\n`/set {} 100\\.0`",
                var_name, var_name, var_name
            )
        }
        "MIN_ORDER_SIZE_TOKENS" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Min outcome tokens per order slice when budget \\> 0*\n\n*Example:*\n`/set {} 1\\.0`",
                var_name, var_name, var_name
            )
        }
        "CLOB_ORDER_TYPE" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} FOK`\n\n*Polymarket CLOB time\\-in\\-force:* `FOK` \\(fill\\-or\\-kill, default\\), `GTC`, `FAK`, or `GTD`\\.\n\n*Example:*\n`/set {} FOK`",
                var_name, var_name, var_name
            )
        }
        "FIXED_ORDER_PRICE" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} 0\\.99`\n\n*Optional\\. When set, copy BUY posts a resting GTC limit at this price \\(0–1 scale\\) instead of a market order\\. Leave unset for the default market buy path\\.*\n\n*Example:*\n`/set {} 0\\.99`",
                var_name, var_name, var_name
            )
        }
        "TAKE_PROFIT_PERCENT" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Take Profit percentage \\(optional\\)*\n\n*Example:*\n`/set {} 10\\.0`",
                var_name, var_name, var_name
            )
        }
        "STOP_LOSS_PERCENT" => {
            format!(
                "📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Stop Loss percentage \\(optional\\)*\n\n*Example:*\n`/set {} 10\\.0`",
                var_name, var_name, var_name
            )
        }
        _ => {
            format!("📝 To set `{}`, use:\n\n`/set {} your\\_value\\_here`\n\n*Example:*\n`/set {} abc123`", var_name, var_name, var_name)
        }
    };
    
    // Add "Back to Menu" button to go back to environment variables menu
    let keyboard = InlineKeyboardMarkup::new(vec![vec![
        InlineKeyboardButton::callback("◀️ Back to Menu", "manage_env")
    ]]);
    
    // Edit the callback message to show instructions
    bot.edit_message_text(chat_id, callback_msg_id, message)
        .reply_markup(keyboard)
        .parse_mode(teloxide::types::ParseMode::MarkdownV2)
        .await?;
    
    Ok(())
}

async fn handle_prompt_bool_var(bot: &Bot, chat_id: ChatId, var_name: &str, callback_msg_id: MessageId) -> ResponseResult<()> {
    let keyboard = InlineKeyboardMarkup::new(vec![
        vec![
            InlineKeyboardButton::callback("✅ True", format!("set_bool_{}_true", var_name)),
            InlineKeyboardButton::callback("❌ False", format!("set_bool_{}_false", var_name)),
        ],
        vec![InlineKeyboardButton::callback("◀️ Back to Menu", "manage_env")],
    ]);
    
    // Edit the callback message to show boolean selection
    bot.edit_message_text(chat_id, callback_msg_id, format!("📝 Select value for `{}`:", var_name))
        .reply_markup(keyboard)
        .parse_mode(teloxide::types::ParseMode::MarkdownV2)
        .await?;
    
    Ok(())
}

async fn handle_set_bool_var(bot: &Bot, chat_id: ChatId, var_name: &str, value: bool, callback_msg_id: MessageId) -> ResponseResult<()> {
    let user_id = chat_id.0;
    let value_str = if value { "true" } else { "false" };
    
    // Ensure user config exists
    if let Err(e) = initialize_user_config(user_id) {
        bot.send_message(chat_id, format!("❌ Failed to access your config file: {}", e))
            .await?;
        return Ok(());
    }
    
    // Read current user config
    let env_content = read_user_config(user_id);
    let mut lines: Vec<String> = env_content.lines().map(|s| s.to_string()).collect();
    
    // Update or add the variable
    let mut found = false;
    for line in lines.iter_mut() {
        if line.trim().starts_with(&format!("{}=", var_name)) {
            *line = format!("{}={}", var_name, value_str);
            found = true;
            break;
        }
    }
    
    if !found {
        lines.push(format!("{}={}", var_name, value_str));
    }
    
    // Write back to user config file
    write_user_config(user_id, &lines.join("\n"))
        .map_err(|e| teloxide::RequestError::Io(e))?;

    log_user_activity(
        user_id,
        "env_set",
        json!({ "var": var_name, "bool_value": value_str }),
    );
    
    // Automatically go back to Environment Variables menu (edits the instruction message)
    handle_manage_env_with_edit(bot, chat_id, Some(callback_msg_id)).await?;
    
    Ok(())
}

async fn handle_set_command(bot: &Bot, chat_id: ChatId, cmd: &str, msg_id: Option<MessageId>) -> ResponseResult<()> {
    let parts: Vec<&str> = cmd.splitn(3, ' ').collect();
    if parts.len() < 3 {
        bot.send_message(chat_id, "❌ Invalid format. Use: `/set VAR_NAME value`")
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await?;
        return Ok(());
    }
    
    let var_name = parts[1];
    let value = parts[2];
    let user_id = chat_id.0;
    
    // Ensure user config exists
    if let Err(e) = initialize_user_config(user_id) {
        bot.send_message(chat_id, format!("❌ Failed to access your config file: {}", e))
            .await?;
        return Ok(());
    }
    
    // Read current user config
    let env_content = read_user_config(user_id);
    let mut lines: Vec<String> = env_content.lines().map(|s| s.to_string()).collect();
    
    // Update or add the variable
    let mut found = false;
    for line in lines.iter_mut() {
        if line.trim().starts_with(&format!("{}=", var_name)) {
            *line = format!("{}={}", var_name, value);
            found = true;
            break;
        }
    }
    
    if !found {
        lines.push(format!("{}={}", var_name, value));
    }
    
    // Write back to user config file
    match write_user_config(user_id, &lines.join("\n")) {
        Ok(_) => {
            log_user_activity(user_id, "env_set", env_set_log_fields(var_name, value));

            // Delete the /set command message
            if let Some(cmd_msg_id) = msg_id {
                let _ = bot.delete_message(chat_id, cmd_msg_id).await;
            }
            
            // Try to delete instruction message (it's usually the message before the command)
            // We'll attempt to delete messages in reverse order
            if let Some(cmd_msg_id) = msg_id {
                // Try to delete the message before the command (likely the instruction message)
                if cmd_msg_id.0 > 1 {
                    let _ = bot.delete_message(chat_id, MessageId(cmd_msg_id.0 - 1)).await;
                }
            }
            
            // Automatically go back to Environment Variables menu
            handle_manage_env(bot, chat_id).await?;
        }
        Err(e) => {
            bot.send_message(chat_id, format!("❌ Failed to write config file: {}", e))
                .await?;
        }
    }
    
    Ok(())
}

async fn handle_validate_setup(
    bot: &Bot,
    chat_id: ChatId,
    processes: ProcessMap,
    edit_msg_id: Option<MessageId>,
) -> ResponseResult<()> {
    let user_id = chat_id.0;
    // Use user-specific process key: validate_setup_user_id
    let process_key = format!("validate_setup_{}", user_id);
    
    // Check if already running for this user
    let procs: tokio::sync::MutexGuard<'_, HashMap<String, (TokioChild, MessageId)>> = processes.lock().await;
    if procs.contains_key(&process_key) {
        bot.send_message(chat_id, "⚠️ Validate setup is already running for you!")
            .await?;
        return Ok(());
    }
    drop(procs);
    
    // Ensure user config file exists before validation
    if let Err(e) = initialize_user_config(user_id) {
        bot.send_message(chat_id, format!("❌ Failed to initialize your config file: {}", e))
            .await?;
        return Ok(());
    }
    
    let status_msg = if let Some(msg_id) = edit_msg_id {
        // Edit the menu message to show validation status
        bot.edit_message_text(chat_id, msg_id, format!("🔄 Validating your configuration (users/{})...", user_id))
            .await?
    } else {
        bot.send_message(chat_id, format!("🔄 Validating your configuration (users/{})...", user_id))
            .await?
    };
    
    // Run health_check binary from target/release (using health_check as validation)
    let binary_path = std::path::PathBuf::from("target/release/health_check");
    let mut cmd = TokioCommand::new(&binary_path);
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped());
    cmd.current_dir(".");
    
    // Load user config and set environment variables
    let user_config_content = read_user_config(user_id);
    let env_vars = parse_env_file(&user_config_content);
    for (key, value) in env_vars.iter() {
        cmd.env(key, value);
    }
    cmd.env("TELEGRAM_USER_ID", format!("{}", user_id));
    
    let child = cmd.spawn()
        .map_err(|e| teloxide::RequestError::Io(std::io::Error::new(std::io::ErrorKind::Other, format!("Failed to spawn process: {}", e))))?;
    
    // Store process BEFORE moving child into async task
    let msg_id = status_msg.id;
    let process_key_clone = process_key.clone();
    {
        let mut procs: tokio::sync::MutexGuard<'_, HashMap<String, (TokioChild, MessageId)>> = processes.lock().await;
        procs.insert(process_key_clone.clone(), (child, msg_id));
    }
    
    // Stream output
    let bot_clone = bot.clone();
    let chat_id_clone = chat_id;
    let processes_clone = processes.clone();
    
    tokio::spawn(async move {
        let mut full_log = String::new();
        let mut update_buffer = String::new();
        
        // Get child from processes map
        let mut child_opt = None;
        {
            let mut procs = processes_clone.lock().await;
            if let Some((child, _)) = procs.remove(&process_key_clone) {
                child_opt = Some(child);
            }
        }
        
        if let Some(mut child) = child_opt {
            if let Some(stdout) = child.stdout.take() {
                let reader = BufReader::new(stdout);
                let mut lines = reader.lines();
                
                while let Ok(Some(line)) = lines.next_line().await {
                    full_log.push_str(&line);
                    full_log.push('\n');
                    update_buffer.push_str(&line);
                    update_buffer.push('\n');
                    
                    // Send updates every 10 lines or when buffer gets large
                    if update_buffer.lines().count() >= 10 || update_buffer.len() > 1500 {
                        let formatted_log = format_output_with_emoji(&full_log, Some("health_check"));
                        let _ = bot_clone.edit_message_text(
                            chat_id_clone,
                            msg_id,
                            format!("🔄 *Validate Setup*\n```\n{}\n```", escape_markdown(&formatted_log)),
                        )
                        .parse_mode(teloxide::types::ParseMode::MarkdownV2)
                        .await;
                        update_buffer.clear();
                    }
                }
            }
            
            // Wait for process to finish
            let _ = child.wait().await;
        }
        
        // Show final output with complete log and "Back to Menu" button
        let keyboard = InlineKeyboardMarkup::new(vec![vec![
            InlineKeyboardButton::callback("◀️ Back to Menu", "back_to_menu")
        ]]);
        
        let final_message = if full_log.trim().is_empty() {
            "✅ *Validate Setup Completed\\!*".to_string()
        } else {
            let formatted_log = format_output_with_emoji(&full_log, Some("health_check"));
            format!("🔄 *Validate Setup*\n```\n{}\n```\n\n✅ *Validation Completed\\!*", escape_markdown(&formatted_log))
        };
        
        let _ = bot_clone.edit_message_text(chat_id_clone, msg_id, final_message)
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await;
    });
    
    Ok(())
}

async fn handle_run_binary(
    bot: &Bot,
    chat_id: ChatId,
    binary_name: &str,
    processes: ProcessMap,
    callback_msg_id: MessageId,
) -> ResponseResult<()> {
    let user_id = chat_id.0;
    // Use user-specific process key: binary_name_user_id
    let process_key = format!("{}_{}", binary_name, user_id);
    
    // Check if already running for this user
    let procs: tokio::sync::MutexGuard<'_, HashMap<String, (TokioChild, MessageId)>> = processes.lock().await;
    if procs.contains_key(&process_key) {
        bot.edit_message_text(chat_id, callback_msg_id, format!("⚠️ {} is already running for you!", binary_name))
            .await?;
        return Ok(());
    }
    drop(procs);
    
    // Ensure user config file exists
    if let Err(e) = initialize_user_config(user_id) {
        bot.edit_message_text(chat_id, callback_msg_id, format!("❌ Failed to initialize your config file: {}", e))
            .await?;
        return Ok(());
    }
    
    // Create stop button with user-specific callback
    let keyboard = InlineKeyboardMarkup::new(vec![vec![
        InlineKeyboardButton::callback("🛑 Stop", format!("stop_{}_{}", binary_name, user_id))
    ]]);
    
    // Edit the callback message to show running status
    let status_msg = bot.edit_message_text(
        chat_id,
        callback_msg_id,
        format!("🔄 *{}* is running\\.\\.\\.\n\n```\n\n```", escape_markdown(binary_name)),
    )
    .reply_markup(keyboard)
    .parse_mode(teloxide::types::ParseMode::MarkdownV2)
    .await?;
    
    // Run binary from target/release
    let binary_path = std::path::PathBuf::from(format!("target/release/{}", binary_name));
    let mut cmd = TokioCommand::new(&binary_path);
    cmd.stdout(Stdio::piped());
    cmd.stderr(Stdio::piped());
    cmd.current_dir(".");
    
    // Load user config and set environment variables
    let user_config_content = read_user_config(user_id);
    let env_vars = parse_env_file(&user_config_content);
    for (key, value) in env_vars.iter() {
        cmd.env(key, value);
    }
    cmd.env("TELEGRAM_USER_ID", format!("{}", user_id));
    
    let child = cmd.spawn()
        .map_err(|e| teloxide::RequestError::Io(std::io::Error::new(std::io::ErrorKind::Other, format!("Failed to spawn process: {}", e))))?;

    log_user_activity(
        user_id,
        "binary_spawn",
        json!({ "binary": binary_name }),
    );
    
    // Store process BEFORE moving child into async task
    let msg_id = status_msg.id;
    let binary_name_str = binary_name.to_string();
    let process_key_clone = process_key.clone();
    {
        let mut procs: tokio::sync::MutexGuard<'_, HashMap<String, (TokioChild, MessageId)>> = processes.lock().await;
        procs.insert(process_key_clone.clone(), (child, msg_id));
    }
    
    // Stream output
    let bot_clone = bot.clone();
    let chat_id_clone = chat_id;
    let processes_clone = processes.clone();
    let user_id_log = user_id;

    tokio::spawn(async move {
        let mut full_log = String::new();
        
        // Get stdout and stderr from child without removing it from the map
        let mut stdout_opt = None;
        let mut stderr_opt = None;
        {
            let mut procs = processes_clone.lock().await;
            if let Some((child, _)) = procs.get_mut(&process_key_clone) {
                stdout_opt = child.stdout.take();
                stderr_opt = child.stderr.take();
            }
        }
        
        // Spawn tasks to read both stdout and stderr
        let (tx, mut rx) = tokio::sync::mpsc::unbounded_channel::<String>();
        
        if let Some(stdout) = stdout_opt {
            let tx_clone = tx.clone();
            tokio::spawn(async move {
                let reader = BufReader::new(stdout);
                let mut lines = reader.lines();
                while let Ok(Some(line)) = lines.next_line().await {
                    let _ = tx_clone.send(line);
                }
            });
        }
        
        if let Some(stderr) = stderr_opt {
            let tx_clone = tx.clone();
            tokio::spawn(async move {
                let reader = BufReader::new(stderr);
                let mut lines = reader.lines();
                while let Ok(Some(line)) = lines.next_line().await {
                    let _ = tx_clone.send(line);
                }
            });
        }
        
        drop(tx); // Close the sender when both tasks are done
        
        // Helper function to truncate log to fit Telegram's 4096 char limit
        // Keeps only the most recent lines that fit within ~3500 chars (leaving buffer for formatting)
        let truncate_log = |log: &str| -> String {
            const MAX_CHARS: usize = 3500; // Leave buffer for formatting overhead
            if log.len() <= MAX_CHARS {
                return log.to_string();
            }
            
            // Split into lines and keep only the most recent ones
            let lines: Vec<&str> = log.lines().collect();
            let mut result = String::with_capacity(MAX_CHARS);
            let truncate_msg = "\n... (showing recent logs only, older logs truncated) ...\n";
            let truncate_len = truncate_msg.len();
            
            // Start from the end and work backwards
            let mut char_count = truncate_len;
            let mut kept_lines = Vec::new();
            
            for line in lines.iter().rev() {
                let line_with_newline = format!("{}\n", line);
                if char_count + line_with_newline.len() > MAX_CHARS {
                    break;
                }
                char_count += line_with_newline.len();
                kept_lines.push(*line);
            }
            
            // Reverse to get chronological order
            kept_lines.reverse();
            
            if kept_lines.len() < lines.len() {
                result.push_str(truncate_msg);
            }
            result.push_str(&kept_lines.join("\n"));
            result
        };
        
        // Helper function to update the message with error handling
        let update_message = |log: &str| {
            let keyboard = InlineKeyboardMarkup::new(vec![vec![
                InlineKeyboardButton::callback("🛑 Stop", format!("stop_{}", process_key_clone))
            ]]);
            
            // Truncate log to fit Telegram's limits
            let truncated_log = truncate_log(log);
            let formatted_log = format_output_with_emoji(&truncated_log, Some(&binary_name_str));
            
            // Try to update, but continue even if it fails (e.g., message too long)
            let msg_text = format!("🔄 *{}* is running\\.\\.\\.\n\n```\n{}\n```", escape_markdown(&binary_name_str), escape_markdown(&formatted_log));
            
            // If message is still too long after truncation, truncate more aggressively
            let final_msg = if msg_text.len() > 4096 {
                // Emergency truncation - keep only last 2000 chars
                let emergency_truncate = "\n... (message too long, showing only most recent) ...\n";
                let available = 4096 - emergency_truncate.len() - 100; // Extra buffer
                let truncated = if formatted_log.len() > available {
                    &formatted_log[formatted_log.len().saturating_sub(available)..]
                } else {
                    &formatted_log
                };
                format!("🔄 *{}* is running\\.\\.\\.\n\n```\n{}{}\n```", escape_markdown(&binary_name_str), escape_markdown(emergency_truncate), escape_markdown(truncated))
            } else {
                msg_text
            };
            
            bot_clone.edit_message_text(
                chat_id_clone,
                msg_id,
                final_msg,
            )
            .reply_markup(keyboard)
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
        };
        
        // Read from both streams with real-time updates
        let mut last_update = std::time::Instant::now();
        let update_interval = std::time::Duration::from_millis(200);
        let mut pending_update = false;
        
        loop {
            // Check if process is still in map (hasn't been stopped)
            let still_running = {
                let procs = processes_clone.lock().await;
                procs.contains_key(&process_key_clone)
            };
            
            if !still_running {
                // Process was stopped - the stop handler will update the message
                // Don't update here to avoid race conditions
                break;
            }
            
            // Try to read next line with shorter timeout for responsiveness
            match tokio::time::timeout(std::time::Duration::from_millis(50), rx.recv()).await {
                Ok(Some(line)) => {
                    full_log.push_str(&line);
                    full_log.push('\n');
                    pending_update = true;
                    
                    // Prevent unbounded growth - keep only last ~50000 chars in memory
                    // This prevents memory issues while still allowing truncation for display
                    const MAX_MEMORY_CHARS: usize = 50000;
                    if full_log.len() > MAX_MEMORY_CHARS {
                        // Keep only the most recent portion
                        let keep_from = full_log.len() - MAX_MEMORY_CHARS;
                        if let Some(newline_pos) = full_log[keep_from..].find('\n') {
                            full_log.drain(..keep_from + newline_pos + 1);
                        } else {
                            full_log.drain(..keep_from);
                        }
                    }
                    
                    // Update immediately if enough time has passed since last update
                    if last_update.elapsed() >= update_interval {
                        // Always truncate before updating to prevent hitting Telegram's limit
                        // Continue even if update fails (e.g., network error)
                        let _ = update_message(&full_log).await;
                        last_update = std::time::Instant::now();
                        pending_update = false;
                    }
                }
                Ok(None) => {
                    // Channel closed - process finished
                    // Check if process was stopped (removed from map)
                    let was_stopped = {
                        let procs = processes_clone.lock().await;
                        !procs.contains_key(&process_key_clone)
                    };
                    
                    if !was_stopped {
                        // Process finished naturally, send final update
                        if !full_log.is_empty() {
                            let _ = update_message(&full_log).await;
                        }
                    }
                    break;
                }
                Err(_) => {
                    // Timeout - if we have pending updates and enough time passed, update now
                    // Always try to update even if previous update failed
                    if pending_update && last_update.elapsed() >= update_interval && !full_log.is_empty() {
                        // Truncate and update - continue even if this fails
                        let _ = update_message(&full_log).await;
                        last_update = std::time::Instant::now();
                        pending_update = false;
                    }
                    continue;
                }
            }
        }
        
        // Check if process was stopped (removed from map) or finished naturally
        let was_stopped = {
            let procs = processes_clone.lock().await;
            !procs.contains_key(&process_key_clone)
        };
        
        if !was_stopped {
            // Process finished naturally - remove from map and check exit status
            let exit_status = {
                let mut procs = processes_clone.lock().await;
                if let Some((mut child, _)) = procs.remove(&process_key_clone) {
                    drop(procs); // Release lock before waiting
                    child.wait().await.ok()
                } else {
                    None
                }
            };

            let exit_code = exit_status.as_ref().and_then(|s| s.code());
            let should_restart = exit_code.map(|code| code != 0).unwrap_or(false);

            // Only restart if it's the main bot (polymarket-copy-trading-bot-rust) and it crashed
            if should_restart && binary_name_str == "polymarket-copy-trading-bot-rust" {
                log_user_activity(
                    user_id_log,
                    "binary_crash",
                    json!({ "binary": &binary_name_str, "exit_code": exit_code }),
                );
                // Log the crash
                let crash_log = if full_log.trim().is_empty() {
                    "Process crashed unexpectedly".to_string()
                } else {
                    let formatted_log = format_output_with_emoji(&full_log, Some(&binary_name_str));
                    format!("Process crashed:\n{}", formatted_log)
                };
                
                // Update message to show crash and restart
                let keyboard = InlineKeyboardMarkup::new(vec![vec![
                    InlineKeyboardButton::callback("🛑 Stop", format!("stop_{}", process_key_clone))
                ]]);
                
                let _ = bot_clone.edit_message_text(
                    chat_id_clone,
                    msg_id,
                    format!("🚨 *{}* crashed and will restart\\.\\.\\.\n\n```\n{}\n```", 
                        escape_markdown(&binary_name_str), 
                        escape_markdown(&crash_log)),
                )
                .reply_markup(keyboard)
                .parse_mode(teloxide::types::ParseMode::MarkdownV2)
                .await;
                
                // Wait a bit before restarting
                tokio::time::sleep(tokio::time::Duration::from_secs(2)).await;
                
                // Restart the process automatically
                let bot_restart = bot_clone.clone();
                let chat_id_restart = chat_id_clone;
                let processes_restart = processes_clone.clone();
                let binary_name_restart = binary_name_str.clone();
                let process_key_restart = process_key_clone.clone();
                
                tokio::spawn(async move {
                    // Re-run the binary with the same configuration
                    let binary_path = std::path::PathBuf::from(format!("target/release/{}", binary_name_restart));
                    let mut cmd = TokioCommand::new(&binary_path);
                    cmd.stdout(Stdio::piped());
                    cmd.stderr(Stdio::piped());
                    cmd.current_dir(".");
                    
                    // Load user config (extract user_id from process_key)
                    if let Some(last_underscore) = process_key_restart.rfind('_') {
                        let user_id_str = &process_key_restart[last_underscore + 1..];
                        if let Ok(user_id) = user_id_str.parse::<i64>() {
                            let user_config_content = read_user_config(user_id);
                            let env_vars = parse_env_file(&user_config_content);
                            for (key, value) in env_vars.iter() {
                                cmd.env(key, value);
                            }
                            cmd.env("TELEGRAM_USER_ID", user_id_str.to_string());
                            
                            // Spawn the restarted process
                            if let Ok(child) = cmd.spawn() {
                                let msg_id_restart = msg_id;
                                {
                                    let mut procs = processes_restart.lock().await;
                                    procs.insert(process_key_restart.clone(), (child, msg_id_restart));
                                }
                                
                                // Update message to show restart
                                let keyboard = InlineKeyboardMarkup::new(vec![vec![
                                    InlineKeyboardButton::callback("🛑 Stop", format!("stop_{}", process_key_restart))
                                ]]);
                                
                                let _ = bot_restart.edit_message_text(
                                    chat_id_restart,
                                    msg_id_restart,
                                    format!("🔄 *{}* restarted\\.\\.\\.\n\n```\nRestarting after crash\\.\\.\\.\n```", 
                                        escape_markdown(&binary_name_restart)),
                                )
                                .reply_markup(keyboard)
                                .parse_mode(teloxide::types::ParseMode::MarkdownV2)
                                .await;
                            }
                        }
                    }
                });
            } else {
                log_user_activity(
                    user_id_log,
                    "binary_exit",
                    json!({ "binary": &binary_name_str, "exit_code": exit_code }),
                );
                // Process finished normally (or not main bot) - show final output
                let keyboard = InlineKeyboardMarkup::new(vec![vec![
                    InlineKeyboardButton::callback("◀️ Back to Menu", "back_to_menu")
                ]]);
                
                let final_message = if full_log.trim().is_empty() {
                    format!("✅ *{}* has finished\\.", escape_markdown(&binary_name_str))
                } else {
                    let formatted_log = format_output_with_emoji(&full_log, Some(&binary_name_str));
                    format!("🔄 *{}* has finished\\.\\.\\.\n\n```\n{}\n```", escape_markdown(&binary_name_str), escape_markdown(&formatted_log))
                };
                
                let _ = bot_clone.edit_message_text(
                    chat_id_clone,
                    msg_id,
                    final_message,
                )
                .reply_markup(keyboard)
                .parse_mode(teloxide::types::ParseMode::MarkdownV2)
                .await;
            }
        }
        // If was_stopped is true, the stop handler already updated the message, so we don't need to do anything
    });
    
    Ok(())
}

async fn handle_stop_process(
    bot: &Bot,
    chat_id: ChatId,
    process_key: &str,
    processes: ProcessMap,
) -> ResponseResult<()> {
    // Extract binary name from process_key (format: binary_name_user_id)
    // Split on last underscore to handle binary names with underscores (e.g., "validate_setup")
    let binary_name = if let Some(last_underscore) = process_key.rfind('_') {
        // Check if the part after last underscore is numeric (user_id)
        let potential_user_id = &process_key[last_underscore + 1..];
        if potential_user_id.parse::<i64>().is_ok() {
            &process_key[..last_underscore]
        } else {
            process_key
        }
    } else {
        process_key
    };
    
    // Remove process from map and get the child
    // Debug: Log what we're looking for
    eprintln!("Attempting to stop process with key: {}", process_key);
    
    let process_tuple = {
        let mut procs: tokio::sync::MutexGuard<'_, HashMap<String, (TokioChild, MessageId)>> = processes.lock().await;
        eprintln!("Current processes in map: {:?}", procs.keys().collect::<Vec<_>>());
        let result = procs.remove(process_key);
        if result.is_none() {
            eprintln!("WARNING: Process key '{}' not found in map!", process_key);
        } else {
            eprintln!("SUCCESS: Found and removed process key '{}'", process_key);
        }
        result
    };
    
    if let Some((mut child, msg_id)) = process_tuple {
        log_user_activity(
            chat_id.0,
            "binary_stop",
            json!({ "process_key": process_key, "binary": binary_name }),
        );
        // Try to kill the process
        let kill_result = child.start_kill();
        
        if let Err(e) = kill_result {
            eprintln!("Warning: Failed to start kill for process {}: {}", process_key, e);
            // Still try to wait and update message
        }
        
        // Wait for process to terminate (with timeout)
        let wait_result = tokio::time::timeout(
            std::time::Duration::from_secs(5), 
            child.wait()
        ).await;
        
        // Check if process terminated
        let process_stopped = match wait_result {
            Ok(Ok(_)) => {
                eprintln!("Process {} terminated successfully", process_key);
                true
            },
            Ok(Err(e)) => {
                eprintln!("Process {} wait returned error: {}", process_key, e);
                false
            },
            Err(_) => {
                // Timeout - process didn't terminate within 5 seconds
                eprintln!("Process {} didn't terminate within timeout (5s), process may still be running", process_key);
                // Note: start_kill() already sent SIGKILL, so we just report the timeout
                // The process should eventually terminate, but we can't wait forever
                false
            }
        };
        
        // Wait a bit for the streaming task to detect the stop and exit
        // This prevents race conditions where the streaming task is still updating the message
        tokio::time::sleep(tokio::time::Duration::from_millis(500)).await;
        
        // Update status message with "Back to Menu" button
        let keyboard = InlineKeyboardMarkup::new(vec![vec![
            InlineKeyboardButton::callback("◀️ Back to Menu", "back_to_menu")
        ]]);
        
        let status_message = if process_stopped {
            format!("🛑 *{}* stopped by user\\.", escape_markdown(binary_name))
        } else {
            format!("⚠️ *{}* stop requested\\. Process may still be terminating\\.", escape_markdown(binary_name))
        };
        
        // Try to edit the message multiple times if needed (with retries)
        let mut retries = 3;
        let mut success = false;
        while retries > 0 && !success {
            match bot.edit_message_text(chat_id, msg_id, status_message.clone())
                .reply_markup(keyboard.clone())
                .parse_mode(teloxide::types::ParseMode::MarkdownV2)
                .await
            {
                Ok(_) => {
                    eprintln!("Successfully updated message after stop");
                    success = true;
                }
                Err(e) => {
                    eprintln!("Failed to edit message after stop ({} retries left): {}", retries - 1, e);
                    retries -= 1;
                    if retries > 0 {
                        // Wait a bit before retrying
                        tokio::time::sleep(tokio::time::Duration::from_millis(300)).await;
                    }
                }
            }
        }
        
        // If all retries failed, send a new message
        if !success {
            eprintln!("All retries failed, sending new message");
            let _ = bot.send_message(chat_id, status_message)
                .reply_markup(keyboard)
                .parse_mode(teloxide::types::ParseMode::MarkdownV2)
                .await;
        }
    } else {
        // Process not in map - it might have finished already
        // Send a message to inform the user
        let _ = bot.send_message(chat_id, format!("ℹ️ Process *{}* is not running or has already stopped\\.", escape_markdown(binary_name)))
            .parse_mode(teloxide::types::ParseMode::MarkdownV2)
            .await;
    }
    
    Ok(())
}

fn escape_markdown(text: &str) -> String {
    text.replace('*', "\\*")
        .replace('_', "\\_")
        .replace('[', "\\[")
        .replace(']', "\\]")
        .replace('(', "\\(")
        .replace(')', "\\)")
        .replace('~', "\\~")
        .replace('`', "\\`")
        .replace('>', "\\>")
        .replace('#', "\\#")
        .replace('+', "\\+")
        .replace('-', "\\-")
        .replace('=', "\\=")
        .replace('|', "\\|")
        .replace('{', "\\{")
        .replace('}', "\\}")
        .replace('.', "\\.")
        .replace('!', "\\!")
}

fn format_output_with_emoji(text: &str, binary_name: Option<&str>) -> String {
    // Remove ANSI escape codes (pattern: ESC[ followed by numbers/semicolons and 'm')
    let mut cleaned = text.to_string();
    // Remove ANSI codes using simple string replacement (more reliable than regex for this)
    loop {
        let start = cleaned.find("\x1b[");
        if let Some(start_pos) = start {
            if let Some(end_pos) = cleaned[start_pos..].find('m') {
                cleaned.replace_range(start_pos..start_pos + end_pos + 1, "");
            } else {
                break;
            }
        } else {
            break;
        }
    }
    
    // Process line by line for better control
    let lines: Vec<&str> = cleaned.lines().collect();
    let mut processed_lines: Vec<String> = Vec::new();
    let mut skip_next_responding = false;
    let is_health_check = binary_name == Some("health_check");
    
    for (i, line) in lines.iter().enumerate() {
        let trimmed = line.trim();
        
        // Skip header lines (the "red squared part") - only for health_check
        if is_health_check {
            if trimmed.contains("━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━") ||
               trimmed.contains("POLYMARKET BOT") ||
               trimmed == "CHECK" ||
               trimmed == "SYSTEM" ||
               trimmed.contains("SYSTEM CHECK") ||
               trimmed.is_empty() {
                continue;
            }
        }
        
        // Skip separator lines (including box-drawing characters)
        if trimmed == "─" || 
           trimmed.starts_with("─") && trimmed.len() > 10 ||
           trimmed.starts_with("╭") && trimmed.contains("─") ||
           trimmed.starts_with("╰") && trimmed.contains("─") {
            continue;
        }
        
        // Skip empty lines (but keep them for spacing in health_check)
        if !is_health_check && trimmed.is_empty() {
            continue;
        }
        
        // Handle "responding" lines that appear after RPC or Polymarket API (health_check specific)
        if is_health_check && trimmed == "responding" {
            if skip_next_responding {
                skip_next_responding = false;
                // Already handled in the parsing above, skip this line
                continue;
            }
            // Try to merge with previous line if it's RPC or Polymarket API
            if let Some(last_line) = processed_lines.last_mut() {
                if last_line.contains("RPC:") && !last_line.contains("responding") {
                    // Replace the message part with "responding"
                    if let Some(colon_pos) = last_line.find(':') {
                        *last_line = format!("{}: responding", &last_line[..colon_pos]);
                    }
                    continue;
                } else if (last_line.contains("Polymarket") || last_line.contains("Polymarket API")) && !last_line.contains("responding") {
                    // Replace the message part with "responding"
                    if let Some(colon_pos) = last_line.find(':') {
                        *last_line = format!("{}: responding", &last_line[..colon_pos]);
                    }
                    continue;
                }
            }
            // If we can't merge it, skip standalone "responding" lines
            continue;
        }
        skip_next_responding = false;
        
        // Parse health check lines (format: "  ✓ Label Message" or "  ✗ Label Message")
        // Apply to all binaries for consistent formatting
        if trimmed.starts_with("✓") || trimmed.starts_with("✗") || trimmed.starts_with("⚠") {
            let parts: Vec<&str> = trimmed.split_whitespace().collect();
            if parts.len() >= 3 {
                let icon = if parts[0] == "✓" { "✅" } else if parts[0] == "✗" { "🔴" } else { "🟡" };
                let label = parts[1];
                let message = parts[2..].join(" ");
                
                // Health check specific formatting
                if is_health_check {
                    // Check if next line is "responding" for RPC or Polymarket API
                    let next_is_responding = i + 1 < lines.len() && lines[i + 1].trim() == "responding";
                    
                    // Handle RPC case
                    if label == "RPC" {
                        if next_is_responding {
                            skip_next_responding = true;
                            processed_lines.push(format!("✅   {}: responding", label));
                            continue;
                        } else if message.contains("endpoint") {
                            // Message is "RPC endpoint" but next line is not "responding", just use message
                            processed_lines.push(format!("{}   {}: {}", icon, label, message));
                            continue;
                        }
                    }
                    
                    // Handle Polymarket API case
                    if label == "Polymarket" {
                        if next_is_responding {
                            skip_next_responding = true;
                            processed_lines.push(format!("✅   {} API: responding", label));
                            continue;
                        }
                        // If message contains "API", clean it up
                        let cleaned_msg = message.replace("API API", "").replace("API", "").trim().to_string();
                        if cleaned_msg.is_empty() {
                            processed_lines.push(format!("✅   {} API: {}", label, message.trim()));
                        } else {
                            processed_lines.push(format!("{}   {} API: {}", icon, label, cleaned_msg));
                        }
                        continue;
                    }
                    
                    // Handle Balance case - remove duplicate "Balance:" prefix
                    if label == "Balance" && message.starts_with("Balance:") {
                        let cleaned_msg = message.replace("Balance:", "").trim().to_string();
                        processed_lines.push(format!("{}   {}: {}", icon, label, cleaned_msg));
                        continue;
                    }
                    
                    // Format: "✅   Label:  Message" for health check
                    processed_lines.push(format!("{}   {}: {}", icon, label, message));
                    continue;
                } else {
                    // For other binaries, format with checkbox but keep original structure
                    processed_lines.push(format!("{} {}", icon, trimmed.replace("✓", "").replace("✗", "").replace("⚠", "").trim_start()));
                    continue;
                }
            }
        }
        
        // Handle "Ready to run" line - add 2-3 line breaks before it (health_check specific)
        if is_health_check && trimmed.contains("Ready to run") {
            let cleaned_ready = trimmed.replace("Ready to run: make run", "Ready to run")
                                       .replace("Ready to run:make run", "Ready to run");
            // Add 2-3 line breaks before "Ready to run"
            processed_lines.push(String::new());
            processed_lines.push(String::new());
            processed_lines.push(format!("✅   {}", cleaned_ready));
            continue;
        }
        
        // For other lines, apply basic replacements with checkboxes
        let mut processed_line = line.to_string();
        
        // Replace checkmarks with colored checkboxes/indicators
        processed_line = processed_line.replace("✓", "✅");
        processed_line = processed_line.replace("✗", "🔴");
        processed_line = processed_line.replace("⚠", "🟡");
        processed_line = processed_line.replace("ℹ", "🔵");
        
        // Add success indicators for common positive patterns
        if !processed_line.contains("✅") && !processed_line.contains("🔴") && !processed_line.contains("🟡") {
            let lower = processed_line.to_lowercase();
            if lower.contains("success") || lower.contains("completed") || lower.contains("sufficient") || 
               lower.contains("no action needed") || lower.contains("ready") {
                processed_line = format!("✅ {}", processed_line.trim_start());
            } else if lower.contains("error") || lower.contains("failed") || lower.contains("insufficient") {
                processed_line = format!("🔴 {}", processed_line.trim_start());
            } else if lower.contains("warning") {
                processed_line = format!("🟡 {}", processed_line.trim_start());
            }
        }
        
        // Only add if it's not empty
        if !processed_line.trim().is_empty() {
            processed_lines.push(processed_line);
        }
    }
    
    processed_lines.join("\n")
}

