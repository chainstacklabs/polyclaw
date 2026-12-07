"""Keep the RPC endpoint's access key out of what polyclaw prints.

Errors from web3 / requests quote the full RPC URL ("401 Client Error:
Unauthorized for url: https://<host>/<key>"), and node providers put the
access key in the URL path, query or user:password. `install()` routes
stdout and stderr through `redact`, which swaps those parts for
"<redacted>" and keeps the host so the endpoint is still recognizable.
"""

import os
import sys
from urllib.parse import urlsplit

SECRET_URL_VARS = ("CHAINSTACK_NODE",)
MASK = "<redacted>"


def _replacements() -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for var in SECRET_URL_VARS:
        url = os.environ.get(var, "").strip().rstrip("/")
        if not url:
            continue
        parts = urlsplit(url)
        if not parts.netloc:
            pairs.append((url, MASK))
            continue
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        secret = url.split(parts.netloc, 1)[1]  # path, query and fragment
        pairs.append((url, f"{parts.scheme}://{host}" + (f"/{MASK}" if secret else "")))
        if len(secret) >= 8:  # the key, quoted on its own or in a normalized URL
            pairs.append((secret, f"/{MASK}"))
        if parts.username or parts.password:
            pairs.append((parts.netloc, host))
    return pairs


def redact(text: str) -> str:
    """`text` with the configured RPC URL's secret parts masked."""
    for secret, masked in _replacements():
        text = text.replace(secret, masked)
    return text


class _RedactingStream:
    def __init__(self, stream):
        self._stream = stream

    def write(self, text):
        return self._stream.write(redact(text) if isinstance(text, str) else text)

    def __getattr__(self, name):
        return getattr(self._stream, name)


def install() -> None:
    """Redact everything written to stdout and stderr from now on."""
    if not isinstance(sys.stdout, _RedactingStream):
        sys.stdout = _RedactingStream(sys.stdout)
    if not isinstance(sys.stderr, _RedactingStream):
        sys.stderr = _RedactingStream(sys.stderr)
