#!/usr/bin/env python3
"""Probe Chainlink Data Streams for TWAP feeds (reads creds from env / .env)."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
env_path = ROOT / ".env"
if env_path.is_file():
    for line in env_path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))

API_KEY = (
    os.getenv("CHAINLINK_CLIENT_ID")
    or os.getenv("POLYBOT5M_PRICE_FEED__CHAINLINK__STREAMS_USER_ID")
    or ""
).strip()
API_SECRET = (
    os.getenv("CHAINLINK_CLIENT_SECRET")
    or os.getenv("POLYBOT5M_PRICE_FEED__CHAINLINK__STREAMS_SECRET")
    or ""
).strip()
BASE = os.getenv("CHAINLINK_REST_URL", "https://api.dataengine.chain.link").rstrip("/")


def auth_headers(method: str, path: str, body: bytes = b"") -> dict[str, str]:
    ts = str(int(time.time() * 1000))
    body_hash = hashlib.sha256(body).hexdigest()
    sig = hmac.new(
        API_SECRET.encode(),
        f"{method} {path} {body_hash} {API_KEY} {ts}".encode(),
        hashlib.sha256,
    ).hexdigest()
    return {
        "Authorization": API_KEY,
        "X-Authorization-Timestamp": ts,
        "X-Authorization-Signature-SHA256": sig,
        "Content-Type": "application/json",
    }


def get(path: str) -> tuple[int, bytes]:
    req = urllib.request.Request(
        BASE + path,
        headers=auth_headers("GET", path),
        method="GET",
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def main() -> int:
    if not API_KEY or not API_SECRET:
        print("Missing CHAINLINK_CLIENT_ID / CHAINLINK_CLIENT_SECRET")
        return 1
    print(f"client_id={API_KEY[:8]}… endpoint={BASE}")
    for path in (
        "/api/v1/feeds",
        "/api/v1/streams",
        "/api/v1/meta",
    ):
        status, body = get(path)
        text = body.decode("utf-8", errors="replace")
        print(f"\n=== GET {path} -> {status} ===")
        print(text[:2000])
        if status == 200:
            try:
                data = json.loads(text)
                # Heuristic: print entries mentioning TWAP
                blob = json.dumps(data).lower()
                if "twap" in blob:
                    print("Contains TWAP references")
            except Exception:
                pass

    # Known mid-price feeds (sanity check auth works)
    mid = {
        "btc": "0x00039d9e45394f473ab1f050a1b963e6b05351e52d71e507509ada0c95ed75b8",
        "eth": "0x000362205e10b3a147d02792eccee483dca6c7b44ecce7012cb8c6e0b68b3ae9",
    }
    for sym, fid in mid.items():
        path = f"/api/v1/reports/latest?feedID={fid}"
        status, body = get(path)
        print(f"\n=== latest mid {sym} -> {status} ===")
        print(body.decode("utf-8", errors="replace")[:400])
    return 0


if __name__ == "__main__":
    sys.exit(main())
