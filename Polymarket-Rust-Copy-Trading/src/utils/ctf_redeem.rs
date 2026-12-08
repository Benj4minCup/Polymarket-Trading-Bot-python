//! On-chain CTF `redeemPositions` via HTTP JSON-RPC only (no Polymarket builder / relayer APIs).
//! See https://docs.polymarket.com/trading/ctf/redeem — standard binary markets use indexSets `[1, 2]`.

use alloy::network::TransactionBuilder;
use alloy::primitives::{Address, Bytes};
use alloy::providers::Provider;
use alloy::signers::local::PrivateKeySigner;
use alloy::signers::Signer;
use anyhow::{Context, Result};
use ethers::abi::{encode, Token};
use ethers::types::{Address as EthAddress, U256};
use ethers::utils::id;
use std::str::FromStr;

pub const CTF_CONTRACT: &str = "0x4D97DCd97eC945f40cF65F87097ACe5EA0476045";

const POLYGON_CHAIN_ID: u64 = 137;

/// Polygon RPC list: primary URL first (e.g. QuikNode from `RPC_URL`), then public endpoints.
pub fn polygon_rpc_urls(custom_rpc: &str) -> Vec<String> {
    const PUBLIC_RPCS: &[&str] = &[
        "https://polygon-rpc.com",
        "https://rpc.ankr.com/polygon",
        "https://polygon.llamarpc.com",
        "https://polygon-mainnet.public.blastapi.io",
        "https://1rpc.io/matic",
        "https://polygon-bor-rpc.publicnode.com",
        "https://polygon.drpc.org",
        "https://polygon.meowrpc.com",
    ];
    let mut urls = Vec::new();
    let t = custom_rpc.trim();
    if !t.is_empty() {
        urls.push(t.to_string());
    }
    for u in PUBLIC_RPCS {
        urls.push((*u).to_string());
    }
    urls
}

/// `eth_getCode` — true if address is a contract (e.g. Gnosis Safe proxy).
pub async fn address_is_contract(rpc_url: &str, address: &str) -> Result<bool> {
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
        .timeout(std::time::Duration::from_secs(15))
        .send()
        .await?;
    let json: serde_json::Value = resp.json().await?;
    let result = json
        .get("result")
        .and_then(|v| v.as_str())
        .ok_or_else(|| anyhow::anyhow!("eth_getCode: no result"))?;
    let code = result.trim_start_matches("0x");
    Ok(!code.is_empty() && code.chars().any(|c| c != '0'))
}

pub fn parse_condition_id(hex_str: &str) -> Result<[u8; 32]> {
    let hex = hex_str.trim().trim_start_matches("0x");
    if hex.len() != 64 {
        anyhow::bail!(
            "conditionId must be 32 bytes (64 hex chars), got {} chars",
            hex.len()
        );
    }
    let mut out = [0u8; 32];
    for i in 0..32 {
        out[i] = u8::from_str_radix(&hex[i * 2..i * 2 + 2], 16)
            .with_context(|| format!("invalid hex in condition_id at byte {}", i))?;
    }
    Ok(out)
}

/// ABI-encoded call data for `redeemPositions(address,bytes32,bytes32,uint256[])`.
pub fn redeem_positions_calldata(collateral: EthAddress, condition_id: [u8; 32]) -> Vec<u8> {
    let parent = [0u8; 32];
    let sig = id("redeemPositions(address,bytes32,bytes32,uint256[])");
    let mut data: Vec<u8> = Vec::with_capacity(4 + 256);
    data.extend_from_slice(&sig[..4]);
    let params = encode(&[
        Token::Address(collateral),
        Token::FixedBytes(parent.to_vec()),
        Token::FixedBytes(condition_id.to_vec()),
        Token::Array(vec![
            Token::Uint(U256::from(1u64)),
            Token::Uint(U256::from(2u64)),
        ]),
    ]);
    data.extend_from_slice(&params);
    data
}

fn normalize_pk(pk: &str) -> String {
    if pk.starts_with("0x") {
        pk.to_string()
    } else {
        format!("0x{}", pk)
    }
}

/// Redeem CTF positions for each unique condition. Requires EOA `PROXY_WALLET` equal to address
/// derived from `PRIVATE_KEY` (tokens are held by `msg.sender`).
pub async fn redeem_conditions_via_rpc(
    rpc_urls: &[String],
    private_key: &str,
    proxy_wallet: &str,
    usdc_collateral: &str,
    condition_ids: &[[u8; 32]],
    preview_mode: bool,
) -> Result<Vec<(String, Option<alloy::primitives::TxHash>)>> {
    let pk = normalize_pk(private_key);
    let signer = PrivateKeySigner::from_str(&pk)
        .with_context(|| "invalid PRIVATE_KEY")?
        .with_chain_id(Some(POLYGON_CHAIN_ID));

    let signer_str = format!("0x{:x}", signer.address()).to_lowercase();
    let proxy_low = proxy_wallet.trim().to_lowercase();
    if signer_str != proxy_low {
        anyhow::bail!(
            "Direct CTF redeem requires PRIVATE_KEY to match PROXY_WALLET (same EOA that holds outcome tokens). \
             Signer is {} but PROXY_WALLET is {}. \
             Gnosis Safe and other contract wallets must redeem via Safe UI or a Safe exec transaction.",
            signer_str,
            proxy_low
        );
    }

    let check_rpc = rpc_urls
        .iter()
        .find(|u| !u.trim().is_empty())
        .map(|s| s.as_str())
        .unwrap_or("https://polygon-rpc.com");
    if address_is_contract(check_rpc, proxy_wallet).await? {
        anyhow::bail!(
            "PROXY_WALLET {} is a contract. This tool only sends txs from an EOA equal to PROXY_WALLET. \
             Use https://app.safe.global/ or Polymarket to redeem.",
            proxy_wallet
        );
    }

    let ctf: Address = CTF_CONTRACT.parse()?;
    let collateral: EthAddress = usdc_collateral
        .trim()
        .parse()
        .context("invalid USDC_CONTRACT_ADDRESS")?;

    let mut results = Vec::new();

    for cond in condition_ids {
        let id_hex = format!("0x{}", hex::encode(cond));

        if preview_mode {
            results.push((id_hex, None));
            continue;
        }

        let calldata = redeem_positions_calldata(collateral, *cond);
        let tx_hash = send_raw_tx_rpc_fallback(rpc_urls, &signer, ctf, calldata).await?;
        results.push((id_hex, Some(tx_hash)));
    }

    Ok(results)
}

async fn send_raw_tx_rpc_fallback(
    rpc_urls: &[String],
    signer: &PrivateKeySigner,
    to: Address,
    calldata: Vec<u8>,
) -> Result<alloy::primitives::TxHash> {
    let mut last_err: Option<String> = None;

    for rpc in rpc_urls {
        let url: url::Url = match rpc.parse() {
            Ok(u) => u,
            Err(e) => {
                last_err = Some(format!("bad rpc url {}: {}", rpc, e));
                continue;
            }
        };

        let provider = alloy::providers::ProviderBuilder::new()
            .wallet(signer.clone())
            .with_chain_id(POLYGON_CHAIN_ID)
            .connect_http(url);

        let tx = alloy::rpc::types::TransactionRequest::default()
            .with_to(to)
            .with_gas_limit(600_000u64)
            .with_input(Bytes::from(calldata.clone()));

        match provider.send_transaction(tx).await {
            Ok(pending) => {
                let hash = *pending.tx_hash();
                let _ = pending.get_receipt().await;
                return Ok(hash);
            }
            Err(e) => {
                last_err = Some(format!("{}: {}", rpc, e));
            }
        }
    }

    Err(anyhow::anyhow!(
        "failed to send redeem tx on all RPC endpoints. Last error: {:?}",
        last_err
    ))
}
