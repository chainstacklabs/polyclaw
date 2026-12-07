"""The RPC URL's access key never reaches printed output."""

import io
import subprocess
import sys
from pathlib import Path

import pytest

from lib.redact import _RedactingStream, redact

KEY = "0123456789abcdef0123456789abcdef"
NODE = f"https://nd-123-456-789.p2pify.com/{KEY}"


@pytest.fixture
def node(monkeypatch):
    monkeypatch.setenv("CHAINSTACK_NODE", NODE)


def test_requests_error_text_is_redacted(node):
    err = f"401 Client Error: Unauthorized for url: {NODE}"
    out = redact(err)
    assert KEY not in out
    assert out == "401 Client Error: Unauthorized for url: https://nd-123-456-789.p2pify.com/<redacted>"


def test_key_quoted_on_its_own_or_with_trailing_slash(node):
    assert KEY not in redact(f"path /{KEY} failed")
    assert KEY not in redact(f"{NODE}/")


def test_query_and_userinfo_secrets(monkeypatch):
    monkeypatch.setenv("CHAINSTACK_NODE", "https://user:s3cretpass@rpc.example.com/v2?apikey=abcdef123")
    out = redact("POST https://user:s3cretpass@rpc.example.com/v2?apikey=abcdef123 failed")
    assert "s3cretpass" not in out and "abcdef123" not in out
    assert "rpc.example.com" in out


def test_other_urls_and_unset_node_are_untouched(node, monkeypatch):
    link = "https://polymarket.com/event/will-it-rain"
    assert redact(link) == link
    monkeypatch.delenv("CHAINSTACK_NODE")
    assert redact(f"x {NODE}") == f"x {NODE}"


def test_stream_redacts_writes(node):
    buf = io.StringIO()
    _RedactingStream(buf).write(f"Error: {NODE}\n")
    assert KEY not in buf.getvalue()


def test_wallet_status_output_hides_the_key(tmp_path):
    # An unreachable node with a key in its path: the balance error must not quote it.
    script = Path(__file__).parent.parent / "scripts" / "wallet.py"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path),
           "CHAINSTACK_NODE": f"http://127.0.0.1:9/{KEY}",
           "POLYCLAW_PRIVATE_KEY": "0x" + "11" * 32}
    out = subprocess.run([sys.executable, str(script), "status"], env=env,
                         capture_output=True, text=True, timeout=60)
    text = out.stdout + out.stderr
    assert "Connection refused" in text and "/<redacted>" in text  # the error was printed...
    assert KEY not in text  # ...without the key
