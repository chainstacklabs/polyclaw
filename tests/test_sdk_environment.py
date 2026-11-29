"""The SDK client reads chain state over CHAINSTACK_NODE, not the SDK's default RPC."""

from polymarket import PRODUCTION

from lib.trading import sdk_environment


def test_uses_chainstack_node(monkeypatch):
    monkeypatch.setenv("CHAINSTACK_NODE", "https://node.example/abc")
    env = sdk_environment()
    assert env._config.rpc_url == "https://node.example/abc"
    assert env.name == PRODUCTION.name
    # Everything else stays production.
    assert env._config.chain_id == PRODUCTION._config.chain_id
    assert env._config.collateral_token == PRODUCTION._config.collateral_token


def test_default_without_node(monkeypatch):
    monkeypatch.delenv("CHAINSTACK_NODE", raising=False)
    assert sdk_environment() is PRODUCTION
