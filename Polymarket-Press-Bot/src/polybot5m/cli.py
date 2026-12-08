"""CLI for Polymarket monitor bot (default: monitor-only)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import click
from rich.console import Console

from polybot5m.config import load_config
from polybot5m.log_setup import install_run_logging

console = Console()


def _is_monitor_only(settings) -> bool:
    """True when no wallet/CLOB is needed (observe books / strike-spot only)."""
    lm = settings.liquidity_maker
    if bool(getattr(settings.bot, "paper_trading", False)):
        return False
    if (
        bool(getattr(lm, "split_enabled", False))
        or bool(getattr(lm, "merge_enabled", False))
        or bool(getattr(lm, "redeem_enabled", False))
    ):
        return False
    return True


@click.group()
@click.option("--config", "-c", default="config/default.yaml", help="Config file path")
@click.pass_context
def cli(ctx: click.Context, config: str) -> None:
    """Polymarket TWUP monitor (strike/spot + order books)."""
    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config


@cli.command()
@click.option("--dry-run", is_flag=True, help="Simulate without redeeming on chain")
@click.option(
    "--paper",
    "paper_trading",
    is_flag=True,
    help="Paper mode: virtual fills (not needed for monitor-only)",
)
@click.option("--cycles", type=int, default=None, help="Max cycles (0 = run forever)")
@click.option("--log-file", type=str, default=None, help="Tee stdout/stderr to this path (empty disables)")
@click.option("--log-append", is_flag=True, help="Append to log file instead of truncating")
@click.option("--log-timestamp-name", is_flag=True, help="Use polybot5m_YYYYMMDD_HHMMSS.log under log path")
@click.pass_context
def run(
    ctx: click.Context,
    dry_run: bool,
    paper_trading: bool,
    cycles: int | None,
    log_file: str | None,
    log_append: bool,
    log_timestamp_name: bool,
) -> None:
    """Run monitor loop (dry_run skips on-chain redeem)."""
    settings = load_config(ctx.obj["config_path"])

    if dry_run:
        settings.bot.dry_run = True
    if paper_trading:
        settings.bot.paper_trading = True
        settings.bot.dry_run = False
    if cycles is not None:
        settings.liquidity_maker.cycles = cycles
    if log_file is not None:
        settings.bot.log_file = log_file
    if log_append:
        settings.bot.log_append = True
    if log_timestamp_name:
        settings.bot.log_timestamp_name = True

    cleanup_log = install_run_logging(
        settings.bot.log_file,
        log_append=settings.bot.log_append,
        log_timestamp_name=settings.bot.log_timestamp_name,
    )
    try:
        _run_with_logging(settings)
    finally:
        cleanup_log()


def _run_with_logging(settings) -> None:
    lm = settings.liquidity_maker
    monitor_only = _is_monitor_only(settings)
    if monitor_only:
        console.print(
            "[bold green]Polymarket MONITOR ONLY[/bold green] "
            "(STRIKE_SPOT / INFLUENCE / MARKET_TICK — no orders)"
        )
    elif settings.bot.paper_trading:
        console.print(
            "[bold green]Polymarket PAPER[/bold green] "
            "(virtual fills — no live CLOB)"
        )
    else:
        console.print("[bold green]Polymarket split → monitor → redeem[/bold green]")
    console.print(f"  dry_run={settings.bot.dry_run}")
    console.print(f"  paper_trading={settings.bot.paper_trading}")
    console.print(f"  monitor_only={monitor_only}")
    console.print(
        f"  spot_provider={getattr(settings.price_feed, 'spot_provider', '')} "
        f"strike_provider={getattr(settings.price_feed, 'provider', '')} "
        f"split_enabled={getattr(lm, 'split_enabled', False)} "
        f"split_delay={getattr(lm, 'split_delay_seconds_after_epoch_start', 3)}s "
        f"split_usdc={getattr(lm, 'split_collateral_usdc', 5)} "
        f"monitor_ws_eval={lm.monitor_poll_interval_s}s "
        f"user_ws={getattr(lm, 'monitor_user_ws_enabled', False)} "
        f"balance_poll={getattr(lm, 'monitor_balance_poll_interval_s', 0)}s "
        f"log={lm.monitor_log_interval_s}s "
        f"verbose_last={lm.monitor_verbose_seconds_before_end}s "
        f"strike_spot_log={lm.log_strike_spot_interval_s}s "
        f"redeem_enabled={lm.redeem_enabled} "
        f"merge_enabled={getattr(lm, 'merge_enabled', False)} "
        f"merge_slugs={len(getattr(lm, 'merge_slugs', None) or [])} "
        f"post_redeem_monitor={lm.post_redeem_monitor_seconds:g}s",
    )
    if settings.bot.log_file.strip():
        console.print(
            f"  log_file={settings.bot.log_file!r} append={settings.bot.log_append} "
            f"timestamp_name={settings.bot.log_timestamp_name}"
        )
    tpj = (lm.trading_process_jsonl or "").strip()
    if tpj:
        console.print(
            f"  trading_process_jsonl={tpj!r} mode={getattr(lm, 'trading_process_log_mode', 'trades')} "
            f"interval_s={lm.trading_process_log_interval_s} stdout={lm.trading_process_log_stdout} "
            f"(strategy logging only)",
        )
    sleep_cfg = settings.bot.sleep
    if sleep_cfg.enabled and sleep_cfg.windows:
        days = ", ".join(f"{k}={len(v)}" for k, v in sorted(sleep_cfg.windows.items()))
        console.print(
            f"  sleep=enabled timezone={sleep_cfg.timezone} log_interval={sleep_cfg.log_interval_s}s "
            f"({days})"
        )
    else:
        console.print("  sleep=disabled (24/7)")
    asyncio.run(_run_loop(settings))


async def _run_loop(settings) -> None:
    import os

    from polybot5m.constants import RELAYER_URL
    from polybot5m.engine import run_all_markets
    from polybot5m.execution.deposit_wallet import (
        ensure_deposit_wallet_deployed,
        resolve_deposit_wallet_address,
    )

    exe = settings.execution
    lm = settings.liquidity_maker
    monitor_only = _is_monitor_only(settings)
    from polybot5m.constants import (
        CTF_COLLATERAL_ADAPTER_ADDRESS,
        NEG_RISK_CTF_COLLATERAL_ADAPTER_ADDRESS,
        collateral_adapter_address,
    )

    if not monitor_only:
        ctf_ad = collateral_adapter_address(
            neg_risk=False,
            override=getattr(exe, "ctf_collateral_adapter", "") or "",
        )
        neg_ad = collateral_adapter_address(
            neg_risk=True,
            override=getattr(exe, "neg_risk_ctf_collateral_adapter", "") or "",
        )
        print(f"  CtfCollateralAdapter: {ctf_ad}")
        print(f"  NegRiskCtfCollateralAdapter: {neg_ad}")
        if (
            ctf_ad.lower() != CTF_COLLATERAL_ADAPTER_ADDRESS.lower()
            or neg_ad.lower() != NEG_RISK_CTF_COLLATERAL_ADAPTER_ADDRESS.lower()
        ):
            print("  NOTE: custom adapter override(s) in effect")
    else:
        print("  skipping wallet / CLOB trading client (monitor-only)")

    deposit_wallet_address = ""
    has_private_key = bool((exe.private_key or "").strip())
    # Monitor-only: no deposit wallet, no CLOB trading client, no builder pool.
    if not monitor_only and has_private_key:
        deposit_wallet_address = resolve_deposit_wallet_address(
            private_key=exe.private_key,
            chain_id=exe.chain_id,
            configured_funder=exe.funder or "",
        )
        print(f"  Deposit wallet: {deposit_wallet_address}")
        if (
            not settings.bot.paper_trading
            and not settings.bot.dry_run
            and bool(getattr(exe, "auto_deploy_deposit_wallet", True))
        ):
            builder_key = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_KEY", "")
            builder_secret = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_SECRET", "")
            builder_passphrase = os.getenv("POLYBOT5M_EXECUTION__BUILDER_API_PASSPHRASE", "")
            if builder_key and builder_secret and builder_passphrase:
                try:
                    deploy_tx = await asyncio.to_thread(
                        ensure_deposit_wallet_deployed,
                        relayer_url=RELAYER_URL,
                        chain_id=exe.chain_id,
                        private_key=exe.private_key,
                        builder_api_key=builder_key,
                        builder_api_secret=builder_secret,
                        builder_api_passphrase=builder_passphrase,
                        wallet_address=deposit_wallet_address,
                    )
                    if deploy_tx:
                        print(f"  Deployed deposit wallet tx={deploy_tx}")
                except Exception as e:
                    print(f"  WARNING: deposit wallet deploy check failed ({e})")
            else:
                print("  WARNING: builder relayer creds missing; skipping deposit wallet deploy check")
    elif not monitor_only and not settings.bot.paper_trading and not has_private_key:
        print(
            "  WARNING: live trading needs POLYBOT5M_EXECUTION__PRIVATE_KEY"
        )

    clob_client = None
    paper_session = None
    if settings.bot.paper_trading:
        from polybot5m.execution.paper_exchange import paper_session_from_bot_config

        paper_session = paper_session_from_bot_config(settings.bot)
        print(
            f"  PAPER SESSION: bankroll={paper_session.starting_usdc:.2f} USDC "
            f"fee_bps={paper_session.fee_bps:g}",
        )
    if not monitor_only and has_private_key and not settings.bot.paper_trading:
        try:
            from polybot5m.execution.clob_client import ClobClient

            clob_client = ClobClient(
                private_key=exe.private_key,
                api_key=exe.api_key or os.getenv("POLYBOT5M_EXECUTION__API_KEY", ""),
                api_secret=exe.api_secret or os.getenv("POLYBOT5M_EXECUTION__API_SECRET", ""),
                api_passphrase=exe.api_passphrase
                or os.getenv("POLYBOT5M_EXECUTION__API_PASSPHRASE", ""),
                host=settings.api.clob_url,
                chain_id=exe.chain_id,
                signature_type=int(getattr(exe, "signature_type", 3) or 3),
                funder=deposit_wallet_address or exe.funder or "",
                derive_api_creds=bool(getattr(exe, "derive_clob_api_creds", True)),
                rpc_url=exe.rpc_url or "",
                builder_code=(
                    getattr(exe, "builder_code", "")
                    or os.getenv("POLYBOT5M_EXECUTION__BUILDER_CODE", "")
                ).strip(),
            )
        except Exception as e:
            print(f"  WARNING: CLOB client init failed ({e}); neg_risk/allowance sync disabled")
        if clob_client is not None and not (
            getattr(clob_client, "api_key", "")
            and getattr(clob_client, "api_secret", "")
            and getattr(clob_client, "api_passphrase", "")
        ):
            print(
                "  WARNING: CLOB API creds missing after init — user WebSocket will fail. "
                "Set POLYBOT5M_EXECUTION__API_KEY/SECRET/PASSPHRASE in .env or fix "
                "derive_clob_api_creds (see startup py_clob 400 errors)."
            )
        elif (
            clob_client is not None
            and bool(getattr(lm, "monitor_user_ws_enabled", False))
            and not settings.bot.paper_trading
        ):
            from polybot5m.data.clob_user_ws import credentials_from_clob_client, probe_user_ws_auth

            ws_auth = credentials_from_clob_client(clob_client)
            if ws_auth is None:
                print("  WARNING: cannot probe user WebSocket — no CLOB API creds on client")
            else:
                ok, detail = await probe_user_ws_auth(ws_auth, ws_url=settings.api.ws_url)
                if ok:
                    print(f"  user WebSocket probe OK ({detail})")
                else:
                    print(
                        f"  WARNING: user WebSocket probe FAILED: {detail}. "
                        "Refresh POLYBOT5M_EXECUTION__API_* from the same wallet as PRIVATE_KEY "
                        "(Polymarket → Settings → API Keys), or set derive_clob_api_creds: true "
                        "and remove stale API_* from .env."
                    )

    if not monitor_only and not settings.bot.paper_trading and bool(
        getattr(lm, "split_enabled", False)
    ):
        from polybot5m.execution.deposit_wallet import resolve_deposit_wallet_address
        from polybot5m.execution.redeem import _load_builder_creds_pool
        from polybot5m.execution.split import validated_builder_cred_pool

        pool = _load_builder_creds_pool()
        if not pool:
            print(
                "  WARNING: no builder relayer creds — split/redeem will fail. "
                "Set POLYBOT5M_EXECUTION__BUILDER_API_KEY/SECRET/PASSPHRASE "
                "(Builder keys from Polymarket, not CLOB trading keys)."
            )
        elif (exe.private_key or "").strip():
            wallet = resolve_deposit_wallet_address(
                private_key=exe.private_key,
                chain_id=int(exe.chain_id),
                configured_funder=deposit_wallet_address or exe.funder or "",
            )
            valid = validated_builder_cred_pool(
                pool,
                private_key=exe.private_key,
                chain_id=int(exe.chain_id),
                relayer_url=RELAYER_URL,
                deposit_wallet_address=wallet,
            )
            print(
                f"  builder relayer creds: {len(valid)}/{len(pool)} authorized for split "
                f"(wallet={wallet[:10]}…)",
            )
        else:
            k0 = pool[0][0]
            print(f"  builder relayer creds loaded: {len(pool)} key(s), first={k0[:8]}...")

    targets = lm.markets
    if not targets:
        print("ERROR: No markets configured in liquidity_maker.markets")
        return

    print(f"Markets: {[(t.symbol, t.epoch) for t in targets]}")

    export_path: Path | None = None
    if lm.export_dir:
        export_path = Path(lm.export_dir).resolve() / "liquidity_maker_activity.json"

    if bool(getattr(lm, "merge_enabled", False)):
        from polybot5m.execution.merge import run_configured_merges

        await run_configured_merges(
            settings,
            clob_client=clob_client,
            export_path=export_path,
        )

    max_cycles = lm.cycles
    redeem_scheduler = None
    if bool(getattr(lm, "redeem_enabled", False)):
        from polybot5m.execution.redeem_scheduler import RedeemScheduler

        redeem_scheduler = RedeemScheduler(settings)
        redeem_scheduler.start()
        gap = float(getattr(lm, "redeem_per_symbol_gap_seconds", 10.0) or 10.0)
        print(
            f"  redeem queue: serial relayer, delay={lm.redeem_delay_seconds}s "
            f"+ per-symbol gap={gap:g}s (btc,eth,sol,xrp)",
        )

    try:
        # Each market rolls to its next epoch on its own clock (5m does not wait for 15m).
        cycle_label = "forever" if max_cycles == 0 else f"max {max_cycles} epoch(s)/market"
        print(f"\n{'='*50}")
        print(f"MULTI-MARKET MONITOR  ({cycle_label})")
        print(f"{'='*50}")
        summaries = await run_all_markets(
            targets,
            settings,
            export_path,
            redeem_scheduler=redeem_scheduler,
            clob_client=clob_client,
            paper_session=paper_session,
            run_cycle=0,
            max_cycles=max_cycles,
        )

        for s in summaries:
            symbol = s.get("symbol", "?")
            epoch = s.get("epoch", "?")
            err = s.get("error")
            if err:
                print(f"  [{symbol}/{epoch}] ERROR: {err}")
            else:
                split_tx = s.get("split_tx", "")
                redeem_tx = s.get("redeem_tx", "")
                parts = []
                if split_tx:
                    parts.append(f"split={str(split_tx)[:16]}")
                if redeem_tx:
                    parts.append(f"redeem={str(redeem_tx)[:16]}")
                if parts:
                    print(f"  [{symbol}/{epoch}] OK  {' '.join(parts)}...")
                else:
                    print(f"  [{symbol}/{epoch}] OK  monitor_complete")

    except asyncio.CancelledError:
        print("\nInterrupted by user.")
    finally:
        if redeem_scheduler is not None:
            pending = redeem_scheduler.pending_count
            if pending > 0:
                print(f"Waiting for {pending} queued redeem job(s)...")
            await redeem_scheduler.drain()
            await redeem_scheduler.shutdown()
        if clob_client is not None:
            await clob_client.close()
        print("Shutdown.")


@cli.command()
@click.option("--dry-run", is_flag=True, help="Log orders without submitting to CLOB")
@click.option("--log-file", type=str, default=None, help="Tee stdout/stderr to this path")
@click.option("--log-append", is_flag=True, help="Append to log file instead of truncating")
@click.option("--log-timestamp-name", is_flag=True, help="Use polybot5m_YYYYMMDD_HHMMSS.log")
@click.pass_context
def press(
    ctx: click.Context,
    dry_run: bool,
    log_file: str | None,
    log_append: bool,
    log_timestamp_name: bool,
) -> None:
    """Keyboard trading: select slug, place/cancel limit orders (1/2/4/5/0)."""
    settings = load_config(ctx.obj["config_path"])
    if dry_run:
        settings.bot.dry_run = True
    if log_file is not None:
        settings.bot.log_file = log_file
    if log_append:
        settings.bot.log_append = True
    if log_timestamp_name:
        settings.bot.log_timestamp_name = True

    cleanup_log = install_run_logging(
        settings.bot.log_file,
        log_append=settings.bot.log_append,
        log_timestamp_name=settings.bot.log_timestamp_name,
    )
    try:
        asyncio.run(_run_press(settings))
    finally:
        cleanup_log()


async def _run_press(settings) -> None:
    import os

    from polybot5m.execution.deposit_wallet import resolve_deposit_wallet_address
    from polybot5m.keyboard_trading import run_keyboard_trading

    exe = settings.execution
    has_private_key = bool((exe.private_key or "").strip())
    clob_client = None

    if settings.bot.dry_run:
        console.print("[yellow]dry_run=true — orders will not be sent to CLOB[/yellow]")
    elif not has_private_key:
        console.print(
            "[red]ERROR: live trading needs POLYBOT5M_EXECUTION__PRIVATE_KEY[/red]"
        )
        return
    else:
        deposit_wallet_address = resolve_deposit_wallet_address(
            private_key=exe.private_key,
            chain_id=exe.chain_id,
            configured_funder=exe.funder or "",
        )
        console.print(f"  Deposit wallet: {deposit_wallet_address}")
        try:
            from polybot5m.execution.clob_client import ClobClient

            clob_client = ClobClient(
                private_key=exe.private_key,
                api_key=exe.api_key or os.getenv("POLYBOT5M_EXECUTION__API_KEY", ""),
                api_secret=exe.api_secret or os.getenv("POLYBOT5M_EXECUTION__API_SECRET", ""),
                api_passphrase=exe.api_passphrase
                or os.getenv("POLYBOT5M_EXECUTION__API_PASSPHRASE", ""),
                host=settings.api.clob_url,
                chain_id=exe.chain_id,
                signature_type=int(getattr(exe, "signature_type", 3) or 3),
                funder=deposit_wallet_address or exe.funder or "",
                derive_api_creds=bool(getattr(exe, "derive_clob_api_creds", True)),
                rpc_url=exe.rpc_url or "",
                builder_code=(
                    getattr(exe, "builder_code", "")
                    or os.getenv("POLYBOT5M_EXECUTION__BUILDER_CODE", "")
                ).strip(),
            )
        except Exception as e:
            console.print(f"[red]CLOB client init failed: {e}[/red]")
            return

    try:
        await run_keyboard_trading(settings, clob_client)
    finally:
        if clob_client is not None:
            await clob_client.close()
