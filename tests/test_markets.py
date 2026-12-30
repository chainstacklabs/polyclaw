"""Gamma market parsing (resolution, outcome names) and `markets` flags."""

import argparse
import asyncio
import json

import pytest

import markets
from lib.gamma_client import GammaClient


def _raw(**overrides) -> dict:
    base = {
        "id": "1", "question": "Q?", "conditionId": "0xc", "version": "v1",
        "clobTokenIds": '["11", "22"]', "outcomes": '["Yes", "No"]',
        "outcomePrices": '["0.7", "0.3"]', "closed": False, "active": True,
    }
    base.update(overrides)
    return base


def _parse(**overrides):
    return GammaClient()._parse_market(_raw(**overrides))


class TestResolution:
    def test_open_market_is_unresolved(self):
        m = _parse()
        assert (m.resolved, m.outcome) == (False, None)

    def test_v1_resolved_by_uma(self):
        # Live shape 2026-11-29: no `resolved`/`outcome` fields at all
        m = _parse(closed=True, umaResolutionStatus="resolved",
                   outcomes='["Over", "Under"]', outcomePrices='["0", "1"]')
        assert (m.resolved, m.outcome) == (True, "Under")

    def test_v2_resolved_by_resolution_status(self):
        m = _parse(closed=True, version="v2", positionIds=["11", "22"],
                   resolutionStatus="resolved", outcomes='["Up", "Down"]',
                   outcomePrices='["1", "0"]')
        assert (m.resolved, m.outcome) == (True, "Up")

    def test_closed_but_not_yet_resolved(self):
        m = _parse(closed=True, umaResolutionStatus="proposed", outcomePrices='["1", "0"]')
        assert not m.resolved

    def test_split_payout(self):
        m = _parse(closed=True, umaResolutionStatus="resolved", outcomePrices='["0.5", "0.5"]')
        assert m.outcome == "50-50"


class TestOutcomeNames:
    def test_named_outcomes_map_to_yes_and_no(self):
        m = _parse(outcomes='["Team Liquid", "Team Yandex"]')
        assert (m.outcome_name("YES"), m.outcome_name("no")) == ("Team Liquid", "Team Yandex")
        assert m.named_outcomes

    def test_yes_no_market(self):
        m = _parse()
        assert m.outcome_name("YES") == "Yes"
        assert not m.named_outcomes

    def test_missing_outcomes_default_to_yes_no(self):
        assert _parse(outcomes=None).outcomes == ["Yes", "No"]

    def test_rows_and_table_show_names(self):
        m = _parse(outcomes='["Over", "Under"]')
        assert markets.format_market_row(m)["outcomes"] == {"YES": "Over", "NO": "Under"}
        assert markets.table_question(m, full=True).endswith("[YES=Over, NO=Under]")
        assert markets.table_question(_parse(), full=True) == "Q?"


class TestFlags:
    @pytest.mark.parametrize(
        "argv", [["trending", "--json"], ["--json", "trending"], ["search", "x", "--json"]]
    )
    def test_json_before_or_after_the_subcommand(self, argv):
        assert markets.build_parser().parse_args(argv).json is True

    def test_json_defaults_off(self):
        assert markets.build_parser().parse_args(["trending"]).json is False


def test_outcome_prices_missing_does_not_crash():
    m = GammaClient()._parse_market({**_raw(), "outcomePrices": None})
    assert (m.yes_price, m.no_price) == (0.5, 0.5)
    json.dumps(markets.format_market_row(m))


@pytest.mark.parametrize(
    "arg, method, value",
    [
        ("559651", "get_market", "559651"),
        ("short-slug", "get_market_by_slug", "short-slug"),
        # Most slugs are 20+ characters; they used to be sent as an ID (422).
        ("xi-jinping-out-before-2027", "get_market_by_slug", "xi-jinping-out-before-2027"),
        (
            "https://polymarket.com/event/xi-jinping-out-before-2027?tid=1",
            "get_market_by_slug",
            "xi-jinping-out-before-2027",
        ),
    ],
)
def test_market_details_accepts_id_slug_or_url(monkeypatch, arg, method, value):
    calls = []

    async def record(name, given):
        calls.append((name, given))
        raise ValueError("stop")

    monkeypatch.setattr(
        markets.GammaClient, "get_market", lambda self, v: record("get_market", v)
    )
    monkeypatch.setattr(
        markets.GammaClient, "get_market_by_slug", lambda self, v: record("get_market_by_slug", v)
    )
    asyncio.run(markets.cmd_details(argparse.Namespace(market_id=arg)))
    assert calls == [(method, value)]
