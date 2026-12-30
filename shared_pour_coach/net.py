"""One place for certificates and redirects; every HTTPS and WSS client here goes through it."""
from __future__ import annotations

import ssl
import urllib.request
from functools import lru_cache
from pathlib import Path

CA_FILE = Path("/etc/ssl/certs/ca-certificates.crt")


@lru_cache(1)  # reading 140 certificates is slow on the board
def tls_context() -> ssl.SSLContext:
    """MaixPy's OpenSSL looks for certificates in a folder the board does not have, so name Ubuntu's bundle."""
    return ssl.create_default_context(cafile=str(CA_FILE) if CA_FILE.exists() else None)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args) -> None:
        return None  # following one would hand the key or the write to another host


def opener(*handlers) -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(urllib.request.HTTPSHandler(context=tls_context()), *handlers)
