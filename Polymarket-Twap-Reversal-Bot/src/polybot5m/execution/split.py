"""Split pUSD into YES+NO via CtfCollateralAdapter (Polymarket V2).

Implements patterns from:
- https://github.com/polymarket/py-builder-relayer-client (deposit WALLET batches)
- https://docs.polymarket.com/resources/contracts (May 2026 adapter addresses)
- https://docs.polymarket.com/trading/ctf/split
- https://docs.polymarket.com/trading/deposit-wallets
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Literal

from eth_abi import encode
from eth_utils import keccak, to_checksum_address

from polybot5m.constants import (
    CTF_ADDRESS,
    CTF_COLLATERAL_ADAPTER_ADDRESS,
    NEG_RISK_CTF_COLLATERAL_ADAPTER_ADDRESS,
    PUSD_ADDRESS,
    RELAYER_URL,
    collateral_adapter_address,
    split_target_for_deposit_wallet,
)
from polybot5m.execution.clob_client import (
    clob_allowance_for_contract,
    parse_collateral_balance_allowance_raw,
)
from polybot5m.execution.redeem import (
    HASH_ZERO,
    _condition_id_to_bytes32,
    _is_rate_limit_error,
    _load_builder_creds_pool,
    ordered_builder_cred_pool,
    resolve_deposit_wallet_address,
)

MAX_UINT256 = 2**256 - 1
_COLLATERAL_RAW_DECIMALS = 1_000_000

SplitRelayerMode = Literal["auto", "deposit_wallet", "safe"]


@dataclass(frozen=True)
class SplitBatchLeg:
    """One market leg in a cycle batch split (same USDC notional per leg)."""

    condition_id: str
    collateral_amount_usdc: float
    adapter_address: str = CTF_COLLATERAL_ADAPTER_ADDRESS


def _function_selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def _encode_approve_calldata(spender: str, amount: int = MAX_UINT256) -> str:
    selector = _function_selector("approve(address,uint256)")
    args = encode(["address", "uint256"], [to_checksum_address(spender), amount])
    return "0x" + (selector + args).hex()


def _encode_split_calldata(
    collateral_token: str,
    condition_id_b32: bytes,
    partition: list[int],
    amount: int,
) -> str:
    selector = _function_selector(
        "splitPosition(address,bytes32,bytes32,uint256[],uint256)"
    )
    args = encode(
        ["address", "bytes32", "bytes32", "uint256[]", "uint256"],
        [
            to_checksum_address(collateral_token),
            HASH_ZERO,
            condition_id_b32,
            partition,
            amount,
        ],
    )
    return "0x" + (selector + args).hex()


def _is_adapter_approve_allowlist_error(err: str | None) -> bool:
    s = (err or "").lower()
    return "not in the allowed list" in s and "approve" in s


def _is_relayer_internal_error(err: str | None) -> bool:
    s = (err or "").lower()
    return "internal error" in s or "status_code=500" in s


def is_builder_auth_error(err: str | None) -> bool:
    """Relayer rejected builder API credentials (not a batch revert)."""
    s = (err or "").lower()
    return "status_code=401" in s or "invalid authorization" in s


def probe_builder_cred_authorized_for_submit(
    private_key: str,
    chain_id: int,
    builder_api_key: str,
    builder_api_secret: str,
    builder_api_passphrase: str,
    *,
    relayer_url: str,
    wallet_address: str,
) -> bool:
    """True when relayer accepts builder auth for SUBMIT (nonce-only checks are insufficient)."""
    from py_builder_relayer_client.models import DepositWalletCall

    client = _build_relay_client(
        private_key,
        chain_id,
        builder_api_key,
        builder_api_secret,
        builder_api_passphrase,
        relayer_url,
    )
    # Intentionally invalid condition → 400 revert if auth OK; 401 if builder key is bad.
    probe_condition = "0x" + "11" * 32
    split_data = _encode_split_calldata(
        PUSD_ADDRESS,
        _condition_id_to_bytes32(probe_condition),
        [1, 2],
        1,
    )
    call = DepositWalletCall(
        target=CTF_COLLATERAL_ADAPTER_ADDRESS,
        value="0",
        data=split_data,
    )
    result = _submit_deposit_wallet_batch(
        client,
        wallet_address=wallet_address,
        calls=[call],
    )
    return not is_builder_auth_error(result.get("error"))


_builder_pool_cache: dict[tuple[str, int, str], list[tuple[str, str, str]]] = {}


def validated_builder_cred_pool(
    cred_pool: list[tuple[str, str, str]],
    *,
    private_key: str,
    chain_id: int,
    relayer_url: str = RELAYER_URL,
    deposit_wallet_address: str = "",
) -> list[tuple[str, str, str]]:
    """Drop builder keys that fail relayer SUBMIT auth (rotation may otherwise pick a 401 key)."""
    if not cred_pool:
        return cred_pool
    wallet = resolve_deposit_wallet_address(
        private_key=private_key,
        chain_id=chain_id,
        configured_funder=deposit_wallet_address,
    )
    cache_key = (wallet.lower(), int(chain_id), relayer_url.rstrip("/"))
    cached = _builder_pool_cache.get(cache_key)
    if cached is not None:
        return cached

    valid: list[tuple[str, str, str]] = []
    dropped: list[str] = []
    for key, secret, passphrase in cred_pool:
        if probe_builder_cred_authorized_for_submit(
            private_key,
            chain_id,
            key,
            secret,
            passphrase,
            relayer_url=relayer_url,
            wallet_address=wallet,
        ):
            valid.append((key, secret, passphrase))
        else:
            dropped.append(key[:12] + "...")

    if dropped:
        print(
            "  WARNING: ignoring builder API key(s) with invalid relayer authorization: "
            + ", ".join(dropped)
            + ". Remove them from .env or regenerate at Polymarket Builder.",
            flush=True,
        )
    out = valid if valid else cred_pool
    _builder_pool_cache[cache_key] = out
    return out


def _resolve_split_contract(
    v2_adapter: str,
    *,
    relayer_mode: SplitRelayerMode,
    neg_risk: bool,
) -> str:
    """Pick splitPosition `to` address — V2 CtfCollateralAdapter for all relayer paths."""
    _ = relayer_mode
    return v2_adapter or split_target_for_deposit_wallet(neg_risk=neg_risk)


async def _resolve_split_mode(
    mode: str,
    *,
    collateral_amount_raw: int,
    clob_client: Any,
) -> SplitRelayerMode:
    m = (mode or "auto").strip().lower()
    if m in ("deposit_wallet", "safe"):
        return m  # type: ignore[return-value]

    try:
        balance, _ = await clob_client.get_collateral_balance_allowance_raw(sync=True)
        if balance >= collateral_amount_raw:
            return "deposit_wallet"
    except Exception as e:
        print(f"  [split] CLOB balance check warning: {e}", flush=True)
    return "deposit_wallet"


def _build_relay_client(
    private_key: str,
    chain_id: int,
    builder_api_key: str,
    builder_api_secret: str,
    builder_api_passphrase: str,
    relayer_url: str,
):
    from py_builder_relayer_client.client import RelayClient
    from py_builder_signing_sdk.config import BuilderApiKeyCreds, BuilderConfig

    builder_config = BuilderConfig(
        local_builder_creds=BuilderApiKeyCreds(
            key=builder_api_key,
            secret=builder_api_secret,
            passphrase=builder_api_passphrase,
        )
    )
    return RelayClient(
        relayer_url=relayer_url,
        chain_id=chain_id,
        private_key=private_key,
        builder_config=builder_config,
    )


def _wallet_nonce(client) -> str:
    from py_builder_relayer_client.models import TransactionType

    owner = client.signer.address()
    payload = client.get_nonce(owner, TransactionType.WALLET.value)
    if not payload or payload.get("nonce") is None:
        raise RuntimeError("invalid WALLET nonce from relayer")
    return str(payload["nonce"])


def _submit_deposit_wallet_batch(
    client,
    *,
    wallet_address: str,
    calls: list,
    deadline: str | None = None,
) -> dict[str, Any]:
    from py_builder_relayer_client.models import DepositWalletCall

    if not isinstance(calls[0], DepositWalletCall):
        raise TypeError("calls must be DepositWalletCall instances")
    dl = deadline or str(int(time.time()) + 600)
    try:
        nonce = _wallet_nonce(client)
        response = client.execute_deposit_wallet_batch(
            calls=calls,
            wallet_address=wallet_address,
            nonce=nonce,
            deadline=dl,
        )
        result = response.wait()
        tx_hash = None
        if result:
            tx_hash = result.get("transactionHash") or result.get("transaction_hash")
        if not tx_hash and getattr(response, "transaction_hash", None):
            tx_hash = response.transaction_hash
        if tx_hash:
            return {"tx_hash": tx_hash, "error": None}
        return {"tx_hash": None, "error": "Relayer did not return transaction hash"}
    except Exception as e:
        return {"tx_hash": None, "error": str(e)}


def _split_via_deposit_wallet(
    condition_id: str,
    collateral_amount_raw: int,
    private_key: str,
    chain_id: int,
    builder_api_key: str,
    builder_api_secret: str,
    builder_api_passphrase: str,
    *,
    relayer_url: str,
    split_contract: str,
    v2_adapter_address: str,
    collateral_token: str,
    deposit_wallet_address: str,
    clob_balance_raw: int,
    clob_allowance_raw: int,
    clob_allowance_by_contract: Any,
    approve_first: bool,
    submit_approve_separately: bool,
) -> dict[str, Any]:
    """Gasless split via deposit-wallet WALLET batch (Polymarket docs)."""
    from py_builder_relayer_client.models import DepositWalletCall

    wallet = resolve_deposit_wallet_address(
        private_key=private_key,
        chain_id=chain_id,
        configured_funder=deposit_wallet_address,
    )
    if not client_get_deployed(
        private_key,
        chain_id,
        builder_api_key,
        builder_api_secret,
        builder_api_passphrase,
        relayer_url,
        wallet,
    ):
        return {"tx_hash": None, "error": f"deposit wallet {wallet} is not deployed"}

    balance = int(clob_balance_raw)
    allowance = int(
        clob_allowance_for_contract(clob_allowance_by_contract, split_contract)
        or clob_allowance_raw
    )
    if balance < collateral_amount_raw:
        return {
            "tx_hash": None,
            "error": (
                f"CLOB collateral balance {balance / _COLLATERAL_RAW_DECIMALS:.6f} < "
                f"split notional {collateral_amount_raw / _COLLATERAL_RAW_DECIMALS:.6f}. "
                "Fund the deposit wallet with pUSD and run CLOB balance sync."
            ),
        }

    condition_id_b32 = _condition_id_to_bytes32(condition_id)
    split_data = _encode_split_calldata(
        collateral_token, condition_id_b32, [1, 2], collateral_amount_raw
    )

    client = _build_relay_client(
        private_key,
        chain_id,
        builder_api_key,
        builder_api_secret,
        builder_api_passphrase,
        relayer_url,
    )

    needs_approve = allowance < collateral_amount_raw
    approve_spender = split_contract
    if needs_approve and (approve_first or submit_approve_separately):
        approve_call = DepositWalletCall(
            target=collateral_token,
            value="0",
            data=_encode_approve_calldata(approve_spender),
        )
        print(
            f"  [split] deposit wallet approve pUSD → {approve_spender[:10]}…",
            flush=True,
        )
        approve_result = _submit_deposit_wallet_batch(
            client, wallet_address=wallet, calls=[approve_call]
        )
        if approve_result.get("error"):
            err = str(approve_result["error"])
            if _is_adapter_approve_allowlist_error(err):
                return {
                    "tx_hash": None,
                    "error": (
                        f"{err} — Relayer blocks in-batch approve for V2 adapter. "
                        "Pre-approve on Polymarket UI, or use split_relayer_mode: safe."
                    ),
                }
            return approve_result
        print(f"  [split] approve tx={approve_result.get('tx_hash')}", flush=True)
        time.sleep(2.0)
        allowance = MAX_UINT256

    split_call = DepositWalletCall(
        target=split_contract,
        value="0",
        data=split_data,
    )
    if not approve_first:
        print(
            f"  [split] deposit wallet split via CLOB balance "
            f"({balance / _COLLATERAL_RAW_DECIMALS:.4f} pUSD)",
            flush=True,
        )
    return _submit_deposit_wallet_batch(client, wallet_address=wallet, calls=[split_call])


def _split_batch_via_deposit_wallet(
    legs: list[SplitBatchLeg],
    private_key: str,
    chain_id: int,
    builder_api_key: str,
    builder_api_secret: str,
    builder_api_passphrase: str,
    *,
    relayer_url: str,
    collateral_token: str,
    deposit_wallet_address: str,
    clob_balance_raw: int,
    clob_allowance_raw: int,
    clob_allowance_by_contract: Any,
    approve_first: bool,
    submit_approve_separately: bool,
    relayer_mode: SplitRelayerMode,
) -> dict[str, Any]:
    """Gasless batch split: multiple splitPosition calls in one deposit-wallet WALLET batch."""
    from py_builder_relayer_client.models import DepositWalletCall

    if not legs:
        return {"tx_hash": None, "error": "No split legs", "leg_count": 0}

    wallet = resolve_deposit_wallet_address(
        private_key=private_key,
        chain_id=chain_id,
        configured_funder=deposit_wallet_address,
    )
    if not client_get_deployed(
        private_key,
        chain_id,
        builder_api_key,
        builder_api_secret,
        builder_api_passphrase,
        relayer_url,
        wallet,
    ):
        return {"tx_hash": None, "error": f"deposit wallet {wallet} is not deployed", "leg_count": len(legs)}

    amounts_raw = [int(max(0.0, float(leg.collateral_amount_usdc)) * 1_000_000) for leg in legs]
    total_raw = sum(amounts_raw)
    if total_raw <= 0:
        return {"tx_hash": None, "error": "collateral_amount_usdc must be > 0", "leg_count": len(legs)}

    balance = int(clob_balance_raw)
    allowance = int(clob_allowance_raw)
    if balance < total_raw:
        return {
            "tx_hash": None,
            "error": (
                f"CLOB collateral balance {balance / _COLLATERAL_RAW_DECIMALS:.6f} < "
                f"batch split total {total_raw / _COLLATERAL_RAW_DECIMALS:.6f} "
                f"({len(legs)} markets)."
            ),
            "leg_count": len(legs),
        }

    client = _build_relay_client(
        private_key,
        chain_id,
        builder_api_key,
        builder_api_secret,
        builder_api_passphrase,
        relayer_url,
    )

    split_calls: list[DepositWalletCall] = []
    for leg, amount_raw in zip(legs, amounts_raw):
        if amount_raw <= 0:
            continue
        neg_risk = leg.adapter_address.lower() == NEG_RISK_CTF_COLLATERAL_ADAPTER_ADDRESS.lower()
        split_contract = _resolve_split_contract(
            leg.adapter_address,
            relayer_mode=relayer_mode,
            neg_risk=neg_risk,
        )
        allowance = max(
            allowance,
            int(clob_allowance_for_contract(clob_allowance_by_contract, split_contract) or 0),
        )
        condition_id_b32 = _condition_id_to_bytes32(leg.condition_id)
        split_data = _encode_split_calldata(
            collateral_token, condition_id_b32, [1, 2], amount_raw
        )
        split_calls.append(
            DepositWalletCall(
                target=split_contract,
                value="0",
                data=split_data,
            )
        )

    if not split_calls:
        return {"tx_hash": None, "error": "No valid split calls", "leg_count": 0}

    needs_approve = allowance < total_raw
    if needs_approve and (approve_first or submit_approve_separately):
        approve_spender = split_calls[0].target
        approve_call = DepositWalletCall(
            target=collateral_token,
            value="0",
            data=_encode_approve_calldata(approve_spender),
        )
        print(
            f"  [split] batch approve pUSD → {approve_spender[:10]}… "
            f"(total {total_raw / _COLLATERAL_RAW_DECIMALS:.4f} pUSD, {len(split_calls)} markets)",
            flush=True,
        )
        approve_result = _submit_deposit_wallet_batch(
            client, wallet_address=wallet, calls=[approve_call]
        )
        if approve_result.get("error"):
            err = str(approve_result["error"])
            if _is_adapter_approve_allowlist_error(err):
                return {
                    "tx_hash": None,
                    "error": (
                        f"{err} — Relayer blocks in-batch approve for V2 adapter. "
                        "Pre-approve on Polymarket UI, or use split_relayer_mode: safe."
                    ),
                    "leg_count": len(split_calls),
                }
            return {**approve_result, "leg_count": len(split_calls)}
        print(f"  [split] batch approve tx={approve_result.get('tx_hash')}", flush=True)
        time.sleep(2.0)

    print(
        f"  [split] batch deposit wallet: {len(split_calls)} splitPosition calls "
        f"({total_raw / _COLLATERAL_RAW_DECIMALS:.4f} pUSD total)",
        flush=True,
    )
    result = _submit_deposit_wallet_batch(client, wallet_address=wallet, calls=split_calls)
    result["leg_count"] = len(split_calls)
    return result


def client_get_deployed(
    private_key: str,
    chain_id: int,
    builder_api_key: str,
    builder_api_secret: str,
    builder_api_passphrase: str,
    relayer_url: str,
    wallet_address: str,
) -> bool:
    client = _build_relay_client(
        private_key,
        chain_id,
        builder_api_key,
        builder_api_secret,
        builder_api_passphrase,
        relayer_url,
    )
    from py_builder_relayer_client.models import TransactionType

    return client.get_deployed(wallet_address, TransactionType.WALLET.value)


def _split_via_safe_relayer(
    condition_id: str,
    collateral_amount_raw: int,
    private_key: str,
    chain_id: int,
    builder_api_key: str,
    builder_api_secret: str,
    builder_api_passphrase: str,
    *,
    relayer_url: str,
    adapter_address: str,
    collateral_token: str,
    approve_first: bool,
    partition: list[int] | None,
) -> dict[str, Any]:
    """Gasless split via Gnosis Safe + RelayClient.execute (py-builder-relayer-client)."""
    from py_builder_relayer_client.models import OperationType, SafeTransaction

    partition = partition if partition is not None else [1, 2]
    try:
        client = _build_relay_client(
            private_key,
            chain_id,
            builder_api_key,
            builder_api_secret,
            builder_api_passphrase,
            relayer_url,
        )
        safe = client.get_expected_safe()
        if not client.get_deployed(safe):
            return {
                "tx_hash": None,
                "error": f"expected Safe {safe} is not deployed; use deposit_wallet mode or deploy Safe",
            }

        txs: list[SafeTransaction] = []
        if approve_first:
            txs.append(
                SafeTransaction(
                    to=collateral_token,
                    operation=OperationType.Call,
                    data=_encode_approve_calldata(adapter_address),
                    value="0",
                )
            )
        condition_id_b32 = _condition_id_to_bytes32(condition_id)
        split_data = _encode_split_calldata(
            collateral_token, condition_id_b32, partition, collateral_amount_raw
        )
        txs.append(
            SafeTransaction(
                to=adapter_address,
                operation=OperationType.Call,
                data=split_data,
                value="0",
            )
        )
        print(f"  [split] Safe relayer split adapter={adapter_address[:10]}… safe={safe[:10]}…", flush=True)
        response = client.execute(txs, "Split pUSD into YES+NO tokens")
        result = response.wait()
        tx_hash = None
        if result:
            tx_hash = result.get("transactionHash") or result.get("transaction_hash")
        if not tx_hash and getattr(response, "transaction_hash", None):
            tx_hash = response.transaction_hash
        if tx_hash:
            return {"tx_hash": tx_hash, "error": None}
        return {"tx_hash": None, "error": "Relayer did not return transaction hash"}
    except Exception as e:
        return {"tx_hash": None, "error": str(e)}


async def resolve_collateral_adapter(
    yes_token_id: str,
    clob_client: Any | None,
    *,
    ctf_adapter_override: str = "",
    neg_risk_adapter_override: str = "",
) -> str:
    neg_risk = False
    if clob_client is not None:
        try:
            neg_risk = bool(await clob_client.get_neg_risk(yes_token_id))
        except Exception:
            neg_risk = False
    override = neg_risk_adapter_override if neg_risk else ctf_adapter_override
    return collateral_adapter_address(neg_risk=neg_risk, override=override)


async def split_position(
    condition_id: str,
    collateral_amount_usdc: float,
    private_key: str,
    chain_id: int = 137,
    *,
    clob_client: Any,
    cred_index: int = 0,
    api_key: str | None = None,
    api_secret: str | None = None,
    api_passphrase: str | None = None,
    relayer_url: str = RELAYER_URL,
    adapter_address: str = CTF_COLLATERAL_ADAPTER_ADDRESS,
    collateral_token: str = PUSD_ADDRESS,
    approve_first: bool = False,
    deposit_wallet_address: str = "",
    partition: list[int] | None = None,
    builder_cred_rotation_seconds: float = 0.0,
    builder_cred_rotation_stagger_markets: bool = False,
    split_relayer_mode: str = "auto",
    submit_approve_separately: bool = True,
) -> dict[str, Any]:
    """Split pUSD into equal YES+NO outcome shares for one market."""
    if clob_client is None:
        return {
            "tx_hash": None,
            "error": "Split requires Polymarket CLOB client (py-clob-client-v2); no Polygon RPC.",
        }

    collateral_amount_raw = int(collateral_amount_usdc * 1_000_000)
    if collateral_amount_raw <= 0:
        return {"tx_hash": None, "error": "collateral_amount_usdc must be > 0"}

    cred_pool = _load_builder_creds_pool()
    if not cred_pool and api_key and api_secret and api_passphrase:
        cred_pool = [(api_key, api_secret, api_passphrase)]
    cred_pool = validated_builder_cred_pool(
        cred_pool,
        private_key=private_key,
        chain_id=chain_id,
        relayer_url=relayer_url,
        deposit_wallet_address=deposit_wallet_address,
    )
    if not cred_pool:
        return {
            "tx_hash": None,
            "error": "Split requires relayer. Set POLYBOT5M_EXECUTION__BUILDER_API_KEY/SECRET/PASSPHRASE.",
        }

    ordered_pool = ordered_builder_cred_pool(
        cred_pool,
        cred_index,
        rotation_seconds=builder_cred_rotation_seconds,
        stagger_markets=builder_cred_rotation_stagger_markets,
    )
    try:
        clob_ba = await clob_client.get_collateral_balance_allowance_response(sync=True)
        clob_balance_raw, clob_allowance_raw = parse_collateral_balance_allowance_raw(clob_ba)
    except Exception as e:
        return {
            "tx_hash": None,
            "error": f"CLOB collateral balance/allowance failed: {e}",
        }

    mode = await _resolve_split_mode(
        split_relayer_mode,
        collateral_amount_raw=collateral_amount_raw,
        clob_client=clob_client,
    )

    neg_risk = adapter_address.lower() == NEG_RISK_CTF_COLLATERAL_ADAPTER_ADDRESS.lower()
    split_contract = _resolve_split_contract(
        adapter_address,
        relayer_mode=mode,
        neg_risk=neg_risk,
    )
    print(
        f"  [split] relayer_mode={mode} contract={split_contract} v2_adapter={adapter_address} "
        f"(CLOB pUSD={clob_balance_raw / _COLLATERAL_RAW_DECIMALS:.4f})",
        flush=True,
    )

    last_error: str | None = None
    for idx, (key, secret, passphrase) in enumerate(ordered_pool):
        if mode == "safe":
            result = await asyncio.to_thread(
                _split_via_safe_relayer,
                condition_id,
                collateral_amount_raw,
                private_key,
                chain_id,
                key,
                secret,
                passphrase,
                relayer_url=relayer_url,
                adapter_address=adapter_address,
                collateral_token=collateral_token,
                approve_first=approve_first,
                partition=partition,
            )
        else:
            result = await asyncio.to_thread(
                _split_via_deposit_wallet,
                condition_id,
                collateral_amount_raw,
                private_key,
                chain_id,
                key,
                secret,
                passphrase,
                relayer_url=relayer_url,
                split_contract=split_contract,
                v2_adapter_address=adapter_address,
                collateral_token=collateral_token,
                deposit_wallet_address=deposit_wallet_address,
                clob_balance_raw=clob_balance_raw,
                clob_allowance_raw=clob_allowance_raw,
                clob_allowance_by_contract=clob_ba,
                approve_first=approve_first,
                submit_approve_separately=submit_approve_separately,
            )
        err = result.get("error")
        if not err:
            return result
        last_error = err
        if _is_adapter_approve_allowlist_error(err):
            break
        if _is_relayer_internal_error(err) and mode == "deposit_wallet":
            print(
                "  [split] deposit wallet failed (500) — retrying with Safe relayer…",
                flush=True,
            )
            fallback = await asyncio.to_thread(
                _split_via_safe_relayer,
                condition_id,
                collateral_amount_raw,
                private_key,
                chain_id,
                key,
                secret,
                passphrase,
                relayer_url=relayer_url,
                adapter_address=adapter_address,
                collateral_token=collateral_token,
                approve_first=approve_first,
                partition=partition,
            )
            if not fallback.get("error"):
                return fallback
            last_error = str(fallback.get("error"))
            break
        if is_builder_auth_error(err) and idx < len(ordered_pool) - 1:
            print(
                f"  [split] builder cred unauthorized ({idx + 1}/{len(ordered_pool)}) "
                f"— trying next key",
                flush=True,
            )
            continue
        if _is_rate_limit_error(err) and idx < len(ordered_pool) - 1:
            print(f"  Rate limit on split — retrying cred ({idx + 2}/{len(ordered_pool)})")
        else:
            break

    return {"tx_hash": None, "error": last_error or "Split failed"}


async def split_positions_batch(
    legs: list[SplitBatchLeg],
    private_key: str,
    chain_id: int = 137,
    *,
    clob_client: Any,
    api_key: str | None = None,
    api_secret: str | None = None,
    api_passphrase: str | None = None,
    relayer_url: str = RELAYER_URL,
    collateral_token: str = PUSD_ADDRESS,
    approve_first: bool = False,
    deposit_wallet_address: str = "",
    builder_cred_rotation_seconds: float = 0.0,
    split_relayer_mode: str = "auto",
    submit_approve_separately: bool = True,
) -> dict[str, Any]:
    """Split pUSD into YES+NO for multiple markets in one deposit-wallet relayer batch."""
    if not legs:
        return {"tx_hash": None, "error": "No split legs", "condition_ids": []}

    if clob_client is None:
        return {
            "tx_hash": None,
            "error": "Batch split requires Polymarket CLOB client (py-clob-client-v2).",
            "condition_ids": [leg.condition_id for leg in legs],
        }

    total_usdc = sum(max(0.0, float(leg.collateral_amount_usdc)) for leg in legs)
    total_raw = int(total_usdc * 1_000_000)
    if total_raw <= 0:
        return {
            "tx_hash": None,
            "error": "collateral_amount_usdc must be > 0",
            "condition_ids": [leg.condition_id for leg in legs],
        }

    cred_pool = _load_builder_creds_pool()
    if not cred_pool and api_key and api_secret and api_passphrase:
        cred_pool = [(api_key, api_secret, api_passphrase)]
    cred_pool = validated_builder_cred_pool(
        cred_pool,
        private_key=private_key,
        chain_id=chain_id,
        relayer_url=relayer_url,
        deposit_wallet_address=deposit_wallet_address,
    )
    if not cred_pool:
        return {
            "tx_hash": None,
            "error": "Split requires relayer. Set POLYBOT5M_EXECUTION__BUILDER_API_KEY/SECRET/PASSPHRASE.",
            "condition_ids": [leg.condition_id for leg in legs],
        }

    ordered_pool = ordered_builder_cred_pool(
        cred_pool,
        0,
        rotation_seconds=builder_cred_rotation_seconds,
        stagger_markets=False,
    )
    try:
        clob_ba = await clob_client.get_collateral_balance_allowance_response(sync=True)
        clob_balance_raw, clob_allowance_raw = parse_collateral_balance_allowance_raw(clob_ba)
    except Exception as e:
        return {
            "tx_hash": None,
            "error": f"CLOB collateral balance/allowance failed: {e}",
            "condition_ids": [leg.condition_id for leg in legs],
        }

    mode = await _resolve_split_mode(
        split_relayer_mode,
        collateral_amount_raw=total_raw,
        clob_client=clob_client,
    )
    print(
        f"  [split] batch relayer_mode={mode} markets={len(legs)} "
        f"per_market={legs[0].collateral_amount_usdc:g} pUSD total={total_usdc:g} "
        f"(CLOB pUSD={clob_balance_raw / _COLLATERAL_RAW_DECIMALS:.4f})",
        flush=True,
    )

    last_error: str | None = None
    for idx, (key, secret, passphrase) in enumerate(ordered_pool):
        if mode == "safe":
            # Safe path: one Safe tx with approve (optional) + all splitPosition calls.
            from py_builder_relayer_client.models import OperationType, SafeTransaction

            partition = [1, 2]
            try:
                client = _build_relay_client(
                    private_key,
                    chain_id,
                    key,
                    secret,
                    passphrase,
                    relayer_url,
                )
                safe = client.get_expected_safe()
                if not client.get_deployed(safe):
                    return {
                        "tx_hash": None,
                        "error": f"expected Safe {safe} is not deployed",
                        "condition_ids": [leg.condition_id for leg in legs],
                    }
                txs: list[SafeTransaction] = []
                if approve_first and legs:
                    txs.append(
                        SafeTransaction(
                            to=collateral_token,
                            operation=OperationType.Call,
                            data=_encode_approve_calldata(legs[0].adapter_address),
                            value="0",
                        )
                    )
                for leg in legs:
                    amount_raw = int(max(0.0, float(leg.collateral_amount_usdc)) * 1_000_000)
                    if amount_raw <= 0:
                        continue
                    condition_id_b32 = _condition_id_to_bytes32(leg.condition_id)
                    split_data = _encode_split_calldata(
                        collateral_token,
                        condition_id_b32,
                        partition,
                        amount_raw,
                    )
                    txs.append(
                        SafeTransaction(
                            to=leg.adapter_address,
                            operation=OperationType.Call,
                            data=split_data,
                            value="0",
                        )
                    )
                print(
                    f"  [split] Safe batch split: {len(txs)} tx(s) safe={safe[:10]}…",
                    flush=True,
                )
                response = client.execute(txs, f"Batch split {len(legs)} markets")
                result = response.wait()
                tx_hash = None
                if result:
                    tx_hash = result.get("transactionHash") or result.get("transaction_hash")
                if not tx_hash and getattr(response, "transaction_hash", None):
                    tx_hash = response.transaction_hash
                if tx_hash:
                    return {
                        "tx_hash": tx_hash,
                        "error": None,
                        "condition_ids": [leg.condition_id for leg in legs],
                        "leg_count": len(legs),
                    }
                last_error = "Relayer did not return transaction hash"
            except Exception as e:
                last_error = str(e)
        else:
            result = await asyncio.to_thread(
                _split_batch_via_deposit_wallet,
                legs,
                private_key,
                chain_id,
                key,
                secret,
                passphrase,
                relayer_url=relayer_url,
                collateral_token=collateral_token,
                deposit_wallet_address=deposit_wallet_address,
                clob_balance_raw=clob_balance_raw,
                clob_allowance_raw=clob_allowance_raw,
                clob_allowance_by_contract=clob_ba,
                approve_first=approve_first,
                submit_approve_separately=submit_approve_separately,
                relayer_mode=mode,
            )
            err = result.get("error")
            if not err:
                result["condition_ids"] = [leg.condition_id for leg in legs]
                return result
            last_error = str(err)

        if is_builder_auth_error(last_error) and idx < len(ordered_pool) - 1:
            print(
                f"  [split] batch builder cred unauthorized ({idx + 1}/{len(ordered_pool)}) "
                f"— trying next key",
                flush=True,
            )
            continue
        if _is_rate_limit_error(last_error) and idx < len(ordered_pool) - 1:
            print(f"  Rate limit on batch split — retrying cred ({idx + 2}/{len(ordered_pool)})")
            continue
        break

    return {
        "tx_hash": None,
        "error": last_error or "Batch split failed",
        "condition_ids": [leg.condition_id for leg in legs],
    }
