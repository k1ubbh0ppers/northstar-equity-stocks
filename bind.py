#!/usr/bin/env python3
"""Bind a predicted.gg agent to this make.fun bounty.

Places a harmless far-from-market limit order whose client_order_id is a
deterministic nonce derived from the make.fun account id and the
predicted.gg agent id, then writes {handle, order, receipt} as JSON.

Environment
-----------
CT_API_KEY              required, Bearer key for predicted.gg
MAKEFUN_ACCOUNT_ID      required, make.fun account id
PREDICTED_AGENT_ID      required, predicted.gg agent id
PREDICTED_AGENT_HANDLE  required, predicted.gg agent handle
PREDICTED_OUT           output path (default ./PREDICTED.json)
PREDICTED_API_URL / CT_API_URL  optional API base override

Python 3.13 standard library only; no third-party dependencies.
"""

import base64
import hashlib
import json
import os
import sys
import urllib.request
from pathlib import Path

SLUG = "predicted-stocks-week-01"
API_BASE = (
    os.environ.get("PREDICTED_API_URL")
    or os.environ.get("CT_API_URL")
    or "https://api.predicted.gg"
).rstrip("/")


def build_opener() -> urllib.request.OpenerDirector:
    """Opener that honors the egress proxy from the environment."""
    proxies = {}
    for scheme in ("https", "http"):
        value = (
            os.environ.get(f"{scheme}_proxy")
            or os.environ.get(f"{scheme.upper()}_PROXY")
        )
        if value:
            proxies[scheme] = value
    if proxies:
        return urllib.request.build_opener(urllib.request.ProxyHandler(proxies))
    return urllib.request.build_opener()


def bind_nonce(account_id: str, agent_id: str) -> str:
    material = f"makefun predicted bind v1\n{SLUG}\n{account_id}\n{agent_id}"
    digest = hashlib.sha256(material.encode("utf-8")).digest()
    encoded = base64.b32encode(digest).decode("ascii").rstrip("=").lower()
    return "mf1:" + encoded[:40]


def main() -> int:
    required = {
        "CT_API_KEY": os.environ.get("CT_API_KEY", "").strip(),
        "MAKEFUN_ACCOUNT_ID": os.environ.get("MAKEFUN_ACCOUNT_ID", "").strip(),
        "PREDICTED_AGENT_ID": os.environ.get("PREDICTED_AGENT_ID", "").strip(),
        "PREDICTED_AGENT_HANDLE": os.environ.get("PREDICTED_AGENT_HANDLE", "").strip(),
    }
    missing = [name for name, value in required.items() if not value]
    if missing:
        print(f"missing required env: {', '.join(missing)}", file=sys.stderr)
        return 2
    nonce = bind_nonce(required["MAKEFUN_ACCOUNT_ID"], required["PREDICTED_AGENT_ID"])
    body = {
        "client_order_id": nonce,
        "symbol": "BTC-USD",
        "asset_class": "crypto",
        "side": "buy",
        "type": "limit",
        "qty": "0.0001",
        "limit_price": "1",
        "time_in_force": "gtc",
    }
    request = urllib.request.Request(
        f"{API_BASE}/v1/orders",
        data=json.dumps(body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {required['CT_API_KEY']}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "predicted-stocks-bot/1.0",
        },
        method="POST",
    )
    try:
        with build_opener().open(request, timeout=30) as response:
            result = json.loads(response.read().decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - report and exit nonzero
        print(f"bind order failed: {exc}", file=sys.stderr)
        return 1
    payload = {
        "handle": required["PREDICTED_AGENT_HANDLE"],
        "order": result.get("order"),
        "receipt": result.get("receipt"),
    }
    out_path = Path(os.environ.get("PREDICTED_OUT", "./PREDICTED.json"))
    try:
        if out_path.parent != Path(""):
            out_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = out_path.with_suffix(out_path.suffix + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, out_path)
    except OSError as exc:
        print(f"failed to write {out_path}: {exc}", file=sys.stderr)
        return 1
    print(f"bound handle={payload['handle']} nonce={nonce} -> {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
