"""Chainstack Labs' builder code is on by default; POLY_BUILDER_CODE replaces or disables it."""

import pytest
from polymarket._internal.validation import validate_builder_code

import lib.trading as trading
from lib.trading import CHAINSTACK_LABS_BUILDER_CODE, builder_code, builder_taker_rate

OTHER = "0x" + "ab" * 32


def test_default_code_is_a_valid_bytes32():
    assert validate_builder_code(CHAINSTACK_LABS_BUILDER_CODE)


def test_unset_uses_chainstack_labs_code(monkeypatch):
    monkeypatch.delenv("POLY_BUILDER_CODE", raising=False)
    assert builder_code() == CHAINSTACK_LABS_BUILDER_CODE


@pytest.mark.parametrize("value", ["", "  ", "0x" + "0" * 64, "0X" + "0" * 64])
def test_empty_or_zero_disables_it(monkeypatch, value):
    monkeypatch.setenv("POLY_BUILDER_CODE", value)
    assert builder_code() is None
    assert builder_taker_rate() == 0.0


def test_own_code_replaces_it(monkeypatch):
    monkeypatch.setenv("POLY_BUILDER_CODE", f" {OTHER} ")
    assert builder_code() == OTHER


def test_chainstack_labs_code_is_zero_fee_without_a_lookup(monkeypatch):
    monkeypatch.delenv("POLY_BUILDER_CODE", raising=False)
    monkeypatch.setattr(trading, "CLOB_API_BASE", "http://unreachable.invalid")
    assert builder_taker_rate() == 0.0
