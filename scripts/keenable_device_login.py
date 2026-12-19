"""Keenable device login (RFC 8628): request a code, print the approval link, poll, and write the
key into .env as ASOF_KEENABLE_API_KEY. The key is never printed."""

import json
import pathlib
import sys
import time

import httpx

ENV = pathlib.Path(sys.argv[1] if len(sys.argv) > 1 else ".env")
DONE = pathlib.Path(sys.argv[2]) if len(sys.argv) > 2 else None
CID = "asof-backend"
r = httpx.post(
    "https://api.keenable.ai/v1/auth/agent/code", json={"client_id": CID, "label": "asof backend"}, timeout=20
)
r.raise_for_status()
c = r.json()
print(
    json.dumps(
        {
            "verification_uri_complete": c["verification_uri_complete"],
            "user_code": c["user_code"],
            "expires_in": c["expires_in"],
        }
    ),
    flush=True,
)
interval, end = c.get("interval", 5), time.time() + c["expires_in"]
status = "expired"
while time.time() < end:
    time.sleep(interval)
    p = httpx.post(
        "https://api.keenable.ai/v1/auth/agent/token",
        timeout=20,
        data={
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
            "client_id": CID,
            "device_code": c["device_code"],
        },
    )
    if p.status_code == 200:
        key = p.json()["api_key"]
        lines = (
            [l for l in ENV.read_text().splitlines() if not l.startswith("ASOF_KEENABLE_API_KEY=")]
            if ENV.exists()
            else []
        )
        lines.append(f"ASOF_KEENABLE_API_KEY={key}")
        ENV.write_text("\n".join(lines) + "\n")
        status = "saved"
        break
    err = p.json().get("error")
    if err == "slow_down":
        interval = p.json().get("interval", interval + 5)
    elif err != "authorization_pending":
        status = f"failed: {err}"
        break
print(status, flush=True)
if DONE:
    DONE.write_text(status)
