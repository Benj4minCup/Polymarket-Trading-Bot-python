use anyhow::Result;
use polymarket_client_sdk_v2::auth::state::Authenticated;
use polymarket_client_sdk_v2::auth::Normal;
use polymarket_client_sdk_v2::clob::types::SignatureType;
use polymarket_client_sdk_v2::clob::Client as ClobClient;
use polymarket_client_sdk_v2::types::Address;
use polymarket_client_sdk_v2::POLYGON;

use alloy::signers::local::PrivateKeySigner;
use alloy::signers::Signer as _;
use std::str::FromStr;

use crate::config::{Env, WalletType};
use crate::utils::logger::Logger;

fn parse_proxy_address(proxy_wallet: &str) -> Result<Address> {
    Address::from_str(proxy_wallet.trim()).map_err(|e| anyhow::anyhow!("Invalid PROXY_WALLET: {}", e))
}

async fn is_contract_address(rpc_url: &str, address: &str) -> Result<bool> {
    let addr_trimmed = address.trim().trim_start_matches("0x");
    let body = serde_json::json!({
        "jsonrpc": "2.0",
        "method": "eth_getCode",
        "params": [format!("0x{}", addr_trimmed), "latest"],
        "id": 1
    });
    let client = reqwest::Client::new();
    let resp = client
        .post(rpc_url)
        .json(&body)
        .timeout(std::time::Duration::from_secs(10))
        .send()
        .await?;
    let json: serde_json::Value = resp.json().await?;
    let result = json
        .get("result")
        .and_then(|v| v.as_str())
        .ok_or_else(|| anyhow::anyhow!("No result in RPC response"))?;
    // If code is not "0x" or empty, it's a contract
    let code = result.trim_start_matches("0x");
    Ok(!code.is_empty() && code.chars().any(|c| c != '0'))
}

/// Resolve CLOB signature type from `WALLET_TYPE` (or AUTO bytecode heuristic).
async fn resolve_signature_type(env: &Env) -> Result<(SignatureType, &'static str)> {
    if let Some(sig) = env.wallet_type.signature_type() {
        return Ok((sig, env.wallet_type.display_name()));
    }

    // AUTO: contract bytecode → Gnosis Safe; otherwise EOA.
    // Deposit Wallet is also a contract — set WALLET_TYPE=DEPOSIT_WALLET explicitly.
    let is_proxy_safe = is_contract_address(&env.rpc_url, &env.proxy_wallet).await?;
    if is_proxy_safe {
        Ok((
            SignatureType::GnosisSafe,
            WalletType::GnosisSafe.display_name(),
        ))
    } else {
        Ok((SignatureType::Eoa, WalletType::Eoa.display_name()))
    }
}

pub async fn create_clob_client(env: &Env) -> Result<(ClobClient<Authenticated<Normal>>, PrivateKeySigner)> {
    let chain_id = POLYGON;
    let host = &env.clob_http_url;

    // Create signer from private key
    let private_key = if env.private_key.starts_with("0x") {
        env.private_key.clone()
    } else {
        format!("0x{}", env.private_key)
    };
    let signer = PrivateKeySigner::from_str(&private_key)
        .map_err(|e| anyhow::anyhow!("Invalid private key: {}", e))?
        .with_chain_id(Some(chain_id));

    let (signature_type, wallet_label) = resolve_signature_type(env).await?;
    Logger::info(&format!(
        "Wallet type: {} (WALLET_TYPE={:?})",
        wallet_label, env.wallet_type
    ));

    let proxy_address = parse_proxy_address(&env.proxy_wallet)?;

    // Create CLOB client and authenticate (V2-compatible client; `.funder` required for
    // Proxy / GnosisSafe / Deposit Wallet (Poly1271) signatures)
    let clob_client = ClobClient::new(host, Default::default())?;
    let authenticated = if matches!(signature_type, SignatureType::Eoa) {
        clob_client
            .authentication_builder(&signer)
            .signature_type(signature_type)
            .authenticate()
            .await?
    } else {
        clob_client
            .authentication_builder(&signer)
            .signature_type(signature_type)
            .funder(proxy_address)
            .authenticate()
            .await?
    };

    Ok((authenticated, signer))
}
