"""Load numbered execution wallets from env and build CLOB clients."""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any

from polybot5m.config import Settings

_ENV_PREFIX = "POLYBOT5M_EXECUTION__"
_MAX_NUMBERED_WALLETS = 19


@dataclass(frozen=True)
class WalletConfig:
    """One Polymarket deposit wallet (POLY_1271)."""

    index: int
    private_key: str
    api_key: str = ""
    api_secret: str = ""
    api_passphrase: str = ""
    funder: str = ""


@dataclass
class WalletRuntime:
    """Resolved wallet + live CLOB client."""

    index: int
    funder: str
    clob_client: Any


def _env_wallet_field(suffix: str, field: str, fallback: str = "") -> str:
    key = f"{_ENV_PREFIX}{field}{suffix}"
    return (os.getenv(key, "") or fallback).strip()


def load_wallet_configs(settings: Settings) -> list[WalletConfig]:
    """
    Wallet 0: settings.execution (+ base env vars).
    Wallet 1..N: POLYBOT5M_EXECUTION__PRIVATE_KEY_1, API_KEY_1, … (any index with a private key).
    """
    exe = settings.execution
    wallets: list[WalletConfig] = []

    base_pk = (exe.private_key or "").strip()
    if base_pk:
        wallets.append(
            WalletConfig(
                index=0,
                private_key=base_pk,
                api_key=(exe.api_key or _env_wallet_field("", "API_KEY")).strip(),
                api_secret=(exe.api_secret or _env_wallet_field("", "API_SECRET")).strip(),
                api_passphrase=(
                    exe.api_passphrase or _env_wallet_field("", "API_PASSPHRASE")
                ).strip(),
                funder=(exe.funder or "").strip(),
            )
        )

    for i in range(1, _MAX_NUMBERED_WALLETS + 1):
        suffix = f"_{i}"
        pk = _env_wallet_field(suffix, "PRIVATE_KEY")
        if not pk:
            continue
        wallets.append(
            WalletConfig(
                index=i,
                private_key=pk,
                api_key=_env_wallet_field(suffix, "API_KEY"),
                api_secret=_env_wallet_field(suffix, "API_SECRET"),
                api_passphrase=_env_wallet_field(suffix, "API_PASSPHRASE"),
                funder=_env_wallet_field(suffix, "FUNDER"),
            )
        )

    return wallets


async def build_wallet_runtimes(
    settings: Settings,
    *,
    host: str,
    deposit_addresses: dict[int, str] | None = None,
) -> list[WalletRuntime]:
    """Create one ClobClient per configured wallet. Skips wallets that fail init."""
    from polybot5m.execution.clob_client import ClobClient

    exe = settings.execution
    configs = load_wallet_configs(settings)
    if not configs:
        return []

    addrs = deposit_addresses or {}
    builder_code = (
        getattr(exe, "builder_code", "") or os.getenv("POLYBOT5M_EXECUTION__BUILDER_CODE", "")
    ).strip()
    runtimes: list[WalletRuntime] = []

    for wc in configs:
        funder = addrs.get(wc.index, (wc.funder or "").strip())
        try:
            client = ClobClient(
                private_key=wc.private_key,
                api_key=wc.api_key,
                api_secret=wc.api_secret,
                api_passphrase=wc.api_passphrase,
                host=host,
                chain_id=exe.chain_id,
                signature_type=int(getattr(exe, "signature_type", 3) or 3),
                funder=funder,
                derive_api_creds=bool(getattr(exe, "derive_clob_api_creds", True)),
                rpc_url=exe.rpc_url or "",
                builder_code=builder_code,
            )
            runtimes.append(WalletRuntime(index=wc.index, funder=funder, clob_client=client))
        except Exception as e:
            print(f"  WARNING: wallet {wc.index} CLOB client init failed ({e})")

    return runtimes


async def close_wallet_runtimes(runtimes: list[WalletRuntime]) -> None:
    for wr in runtimes:
        try:
            await wr.clob_client.close()
        except Exception:
            pass
