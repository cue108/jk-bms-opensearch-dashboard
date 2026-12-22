# gridguard/notify.py
"""ntfy webhook push — advisory only, never raises into the loop."""
from __future__ import annotations

import base64
import sys
import urllib.request


def push(webhook: str, title: str, message: str, priority: str = "default",
         auth: tuple[str, str] | None = None) -> bool:
    try:
        req = urllib.request.Request(
            webhook, data=message.encode("utf-8"),
            headers={"Title": title, "Priority": priority}, method="POST")
        if auth and auth[0]:                # NPM access list (Wave B): basic auth
            token = base64.b64encode(f"{auth[0]}:{auth[1]}".encode()).decode()
            req.add_header("Authorization", f"Basic {token}")
        with urllib.request.urlopen(req, timeout=10):
            return True
    except Exception as e:                       # noqa: BLE001 — push must not kill the ruler
        print(f"[notify] push failed: {e}", file=sys.stderr, flush=True)
        return False
