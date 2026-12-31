"""One place for certificates and redirects; every HTTPS and WSS client here goes through it."""
from __future__ import annotations

import os
import ssl
import urllib.request
from functools import lru_cache
from pathlib import Path

BAR_URL = "https://withkeya.com/coffee"
CA_FILE = Path("/etc/ssl/certs/ca-certificates.crt")


def bar_url(path: str = "") -> str:
    """Resolve the bar server base URL from SHARED_POUR_URL, falling back to BAR_URL."""
    base = (os.environ.get("SHARED_POUR_URL") or "").strip().rstrip("/") or BAR_URL
    return f"{base}/{path.lstrip('/')}" if path else base


@lru_cache(1)  # reading 140 certificates is slow on the board
def tls_context() -> ssl.SSLContext:
    """MaixPy's OpenSSL looks for certificates in a folder the board does not have, so name Ubuntu's bundle."""
    return ssl.create_default_context(cafile=str(CA_FILE) if CA_FILE.exists() else None)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args) -> None:
        return None  # following one would hand the key or the write to another host


def opener(*handlers) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls_context()), *handlers)
