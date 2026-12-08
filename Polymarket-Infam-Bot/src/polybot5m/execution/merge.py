"""Merge equal YES+NO outcome pairs back into pUSD via CTF (deposit-wallet relayer).

Uses Polymarket CLOB SDK for balances and py-builder-relayer-client for gasless WALLET batches.
https://docs.polymarket.com/developers/CTF/merge
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

from eth_abi import encode
from eth_utils import keccak, to_checksum_address

from polybot5m.constants import (
    PUSD_ADDRESS,
    RELAYER_URL,
    collateral_adapter_address,
    merge_target_for_deposit_wallet,
)
from polybot5m.execution.redeem import (
    HASH_ZERO,
    _condition_id_to_bytes32,
    _is_rate_limit_error,
    _load_builder_creds_pool,
    ordered_builder_cred_pool,
    resolve_deposit_wallet_address,
)
from polybot5m.execution.split import (
    _build_relay_client,
    _submit_deposit_wallet_batch,
    client_get_deployed,
    resolve_collateral_adapter,
)

_COLLATERAL_RAW_DECIMALS = 1_000_000
_DEFAULT_PARTITION = [1, 2]


def _function_selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def _encode_merge_calldata(
    collateral_token: str,
    condition_id_b32: bytes,
    partition: list[int],
    amount: int,
) -> str:
    selector = _function_selector(
        "mergePositions(address,bytes32,bytes32,uint256[],uint256)"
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


def _merge_via_deposit_wallet(
    condition_id: str,
    merge_amount_raw: int,
    private_key: str,
    chain_id: int,
    builder_api_key: str,
    builder_api_secret: str,
    builder_api_passphrase: str,
    *,
    relayer_url: str,
    merge_contract: str,
    collateral_token: str,
    deposit_wallet_address: str,
) -> dict[str, Any]:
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

    condition_id_b32 = _condition_id_to_bytes32(condition_id)
    merge_data = _encode_merge_calldata(
        collateral_token, condition_id_b32, _DEFAULT_PARTITION, merge_amount_raw
    )
    client = _build_relay_client(
        private_key,
        chain_id,
        builder_api_key,
        builder_api_secret,
        builder_api_passphrase,
        relayer_url,
    )
    merge_call = DepositWalletCall(
        target=merge_contract,
        value="0",
        data=merge_data,
    )
    print(
        f"  [merge] deposit wallet merge {merge_amount_raw / _COLLATERAL_RAW_DECIMALS:.4f} sets "
        f"→ contract {merge_contract[:10]}…",
        flush=True,
    )
    return _submit_deposit_wallet_batch(client, wallet_address=wallet, calls=[merge_call])


async def merge_position(
    condition_id: str,
    merge_amount_raw: int,
    private_key: str,
    chain_id: int = 137,
    *,
    yes_token_id: str,
    clob_client: Any,
    cred_index: int = 0,
    api_key: str | None = None,
    api_secret: str | None = None,
    api_passphrase: str | None = None,
    relayer_url: str = RELAYER_URL,
    adapter_address: str | None = None,
    collateral_token: str = PUSD_ADDRESS,
    deposit_wallet_address: str = "",
    builder_cred_rotation_seconds: float = 0.0,
    builder_cred_rotation_stagger_markets: bool = False,
) -> dict[str, Any]:
    """Merge full YES+NO sets into pUSD for one condition."""
    if merge_amount_raw <= 0:
        return {"tx_hash": None, "error": "merge_amount_raw must be > 0"}

    cred_pool = _load_builder_creds_pool()
    if not cred_pool and api_key and api_secret and api_passphrase:
        cred_pool = [(api_key, api_secret, api_passphrase)]
    if not cred_pool:
        return {
            "tx_hash": None,
            "error": "Merge requires relayer. Set POLYBOT5M_EXECUTION__BUILDER_API_KEY/SECRET/PASSPHRASE.",
        }

    v2_adapter = adapter_address or await resolve_collateral_adapter(yes_token_id, clob_client)
    neg_risk = False
    if clob_client is not None:
        try:
            neg_risk = bool(await clob_client.get_neg_risk(yes_token_id))
        except Exception:
            neg_risk = False
    if adapter_address is None:
        v2_adapter = collateral_adapter_address(neg_risk=neg_risk)

    merge_contract = merge_target_for_deposit_wallet(neg_risk=neg_risk)
    print(
        f"  [merge] contract={merge_contract} v2_adapter={v2_adapter} "
        f"amount={merge_amount_raw / _COLLATERAL_RAW_DECIMALS:.4f}",
        flush=True,
    )

    ordered_pool = ordered_builder_cred_pool(
        cred_pool,
        cred_index,
        rotation_seconds=builder_cred_rotation_seconds,
        stagger_markets=builder_cred_rotation_stagger_markets,
    )
    last_error: str | None = None
    for idx, (key, secret, passphrase) in enumerate(ordered_pool):
        result = await asyncio.to_thread(
            _merge_via_deposit_wallet,
            condition_id,
            merge_amount_raw,
            private_key,
            chain_id,
            key,
            secret,
            passphrase,
            relayer_url=relayer_url,
            merge_contract=merge_contract,
            collateral_token=collateral_token,
            deposit_wallet_address=deposit_wallet_address,
        )
        err = result.get("error")
        if not err:
            return result
        last_error = err
        if _is_rate_limit_error(err) and idx < len(ordered_pool) - 1:
            print(f"  Rate limit on merge — retrying cred ({idx + 2}/{len(ordered_pool)})")
        else:
            break
    return {"tx_hash": None, "error": last_error or "Merge failed"}


def _dedupe_slugs(slugs: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for s in slugs:
        slug = (s or "").strip()
        if not slug or slug in seen:
            continue
        seen.add(slug)
        out.append(slug)
    return out


async def run_configured_merges(
    settings: Any,
    *,
    clob_client: Any,
    export_path: Any = None,
) -> list[dict[str, Any]]:
    """Merge YES+NO pairs for each slug in liquidity_maker.merge_slugs (startup batch)."""
    from polybot5m.data.gamma import GammaClient

    lm = settings.liquidity_maker
    exe = settings.execution
    if not bool(getattr(lm, "merge_enabled", False)):
        return []

    slugs = _dedupe_slugs(list(getattr(lm, "merge_slugs", None) or []))
    if not slugs:
        print("  MERGE enabled but merge_slugs is empty — nothing to merge")
        return []

    if settings.bot.paper_trading:
        print("  MERGE (paper): skipped")
        return [{"slug": s, "tx_hash": "paper", "error": None} for s in slugs]
    if settings.bot.dry_run:
        print(f"  MERGE (dry-run): would merge {len(slugs)} slug(s)")
        return [{"slug": s, "tx_hash": "dry_run", "error": None} for s in slugs]
    if not (exe.private_key or "").strip():
        print("  MERGE skip: no execution.private_key")
        return [{"slug": s, "tx_hash": None, "error": "no private_key"} for s in slugs]
    if clob_client is None:
        print("  MERGE skip: CLOB client required")
        return [{"slug": s, "tx_hash": None, "error": "no clob_client"} for s in slugs]

    builder_api_key = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_KEY", "")
    builder_api_secret = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_SECRET", "")
    builder_api_passphrase = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_PASSPHRASE", "")
    if not (builder_api_key and builder_api_secret and builder_api_passphrase):
        print("  MERGE skip: set POLYBOT5M_EXECUTION__BUILDER_API_KEY/SECRET/PASSPHRASE")
        return [
            {"slug": s, "tx_hash": None, "error": "missing builder creds"} for s in slugs
        ]

    wallet_addr = resolve_deposit_wallet_address(
        private_key=exe.private_key,
        chain_id=exe.chain_id,
        configured_funder=exe.funder or "",
    )
    collateral = (getattr(exe, "collateral_token", "") or "").strip() or PUSD_ADDRESS
    delay_s = max(0.0, float(getattr(lm, "merge_delay_between_slugs_s", 2.0) or 0.0))

    print(f"\n{'='*50}")
    print(f"MERGE batch  slugs={len(slugs)}  wallet={wallet_addr[:10]}…")
    print(f"{'='*50}")

    results: list[dict[str, Any]] = []
    import aiohttp

    async with aiohttp.ClientSession() as session:
        gamma = GammaClient(settings.api.gamma_url, session)
        for i, slug in enumerate(slugs):
            if i > 0 and delay_s > 0:
                await asyncio.sleep(delay_s)
            record: dict[str, Any] = {
                "slug": slug,
                "tx_hash": None,
                "error": None,
                "merge_amount_usdc": 0.0,
                "yes_balance": 0.0,
                "no_balance": 0.0,
            }
            try:
                event = await gamma.fetch_event_by_slug(slug)
            except ValueError as e:
                record["error"] = str(e)
                print(f"  [merge] {slug} ERROR: {e}")
                results.append(record)
                continue

            asset_ids = event.all_asset_ids()
            if len(asset_ids) != 2:
                record["error"] = f"expected 2 tokens, got {len(asset_ids)}"
                print(f"  [merge] {slug} ERROR: {record['error']}")
                results.append(record)
                continue

            condition_id = event.markets[0].condition_id
            yes_token, no_token = asset_ids[0], asset_ids[1]
            yes_raw, no_raw, merge_raw = await clob_client.get_mergeable_amount_raw(
                yes_token,
                no_token,
                sync=True,
                wallet_address=wallet_addr,
                rpc_url=exe.rpc_url,
            )
            record["yes_balance"] = yes_raw / _COLLATERAL_RAW_DECIMALS
            record["no_balance"] = no_raw / _COLLATERAL_RAW_DECIMALS
            record["condition_id"] = condition_id

            if merge_raw <= 0:
                print(
                    f"  [merge] {slug} skip: no full sets "
                    f"(YES={record['yes_balance']:.4f} NO={record['no_balance']:.4f} "
                    f"yes_token={str(yes_token)[:16]}… no_token={str(no_token)[:16]}…)",
                )
                results.append(record)
                continue

            record["merge_amount_usdc"] = merge_raw / _COLLATERAL_RAW_DECIMALS
            print(
                f"  [merge] {slug} condition={condition_id[:18]}… "
                f"YES={record['yes_balance']:.4f} NO={record['no_balance']:.4f} "
                f"→ merge {record['merge_amount_usdc']:.4f} pUSD",
            )

            merge_result = await merge_position(
                condition_id,
                merge_raw,
                private_key=exe.private_key,
                chain_id=exe.chain_id,
                yes_token_id=yes_token,
                clob_client=clob_client,
                cred_index=i,
                api_key=builder_api_key,
                api_secret=builder_api_secret,
                api_passphrase=builder_api_passphrase,
                collateral_token=collateral,
                deposit_wallet_address=wallet_addr,
                builder_cred_rotation_seconds=float(
                    getattr(exe, "builder_cred_rotation_seconds", 0.0) or 0.0
                ),
                builder_cred_rotation_stagger_markets=bool(
                    getattr(exe, "builder_cred_rotation_stagger_markets", False)
                ),
            )
            record["tx_hash"] = merge_result.get("tx_hash")
            record["error"] = merge_result.get("error")
            if record["error"]:
                print(f"  [merge] {slug} ERROR: {record['error']}")
            else:
                print(f"  [merge] {slug} OK tx={record['tx_hash']}")

            if export_path is not None:
                _append_merge_export(export_path, record)
            results.append(record)

    ok = sum(1 for r in results if r.get("tx_hash") and not r.get("error"))
    print(f"MERGE batch done: {ok}/{len(slugs)} succeeded")
    return results


def _append_merge_export(export_path: Any, record: dict[str, Any]) -> None:
    import json
    from datetime import UTC, datetime

    from polybot5m.time_utils import format_utc_iso_z

    try:
        export_path.parent.mkdir(parents=True, exist_ok=True)
        rows: list[dict[str, Any]] = []
        if export_path.exists() and export_path.stat().st_size > 0:
            with open(export_path) as f:
                rows = json.load(f)
        rows.append(
            {
                "ts_utc": format_utc_iso_z(datetime.now(UTC)),
                "type": "merge",
                "slug": record.get("slug"),
                "condition_id": record.get("condition_id"),
                "merge_amount_usdc": record.get("merge_amount_usdc"),
                "yes_balance": record.get("yes_balance"),
                "no_balance": record.get("no_balance"),
                "tx_hash": record.get("tx_hash"),
                "error": record.get("error"),
            }
        )
        with open(export_path, "w") as f:
            json.dump(rows, f, indent=2)
    except Exception as e:
        print(f"  Export write error: {e}")
