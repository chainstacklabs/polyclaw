"""Buy rules (preview/guardrails) and the split + sell flow on the deposit wallet."""

from unittest.mock import MagicMock, create_autospec

import pytest
from polymarket import SecureClient

from lib.gamma_client import Market
from lib.position_storage import PositionStorage
from lib.trading import CHAINSTACK_LABS_BUILDER_CODE, InsufficientLiquidity
from trade import execute_buy, plan_buy


def _market(**overrides) -> Market:
    base = dict(
        id="559651",
        question="Xi Jinping out before 2027?",
        slug="xi",
        condition_id="0xcond",
        yes_token_id="111",
        no_token_id="222",
        yes_price=0.3,
        no_price=0.7,
        volume=0.0,
        volume_24h=0.0,
        liquidity=0.0,
        end_date="",
        active=True,
        closed=False,
        resolved=False,
        outcome=None,
        version="v1",
        order_min_size=5.0,
        accepting_orders=True,
    )
    base.update(overrides)
    return Market(**base)


class TestPlan:
    def test_yes_plan_sells_no_side_with_floor(self):
        plan = plan_buy(_market(), "yes", 10, max_usd=50)
        assert plan.side == "YES"
        assert plan.wanted_token_id == "111"
        assert plan.unwanted_token_id == "222"
        assert plan.sell_floor == 0.63  # 10% under 0.70
        assert plan.est_recovered == 6.3
        assert plan.est_cost == 3.7

    def test_refuses_above_cap(self):
        with pytest.raises(ValueError, match="above the \\$50.00 limit"):
            plan_buy(_market(), "YES", 60, max_usd=50)

    def test_accepts_protocol_v2_market(self):
        plan = plan_buy(_market(version="v2"), "YES", 10, max_usd=50)
        assert plan.protocol == "v2"

    def test_refuses_unknown_protocol(self):
        with pytest.raises(ValueError, match="unknown protocol"):
            plan_buy(_market(version=None), "YES", 10, max_usd=50)

    def test_refuses_closed_market(self):
        with pytest.raises(ValueError, match="not open"):
            plan_buy(_market(accepting_orders=False), "YES", 10, max_usd=50)

    def test_refuses_below_share_minimum(self):
        with pytest.raises(ValueError, match="5-share minimum"):
            plan_buy(_market(), "YES", 3, max_usd=50)

    def test_allows_sell_under_one_dollar(self):
        # 6 shares of NO at a 0.09 floor = $0.54: the minimum is in shares.
        plan = plan_buy(_market(yes_price=0.9, no_price=0.1), "YES", 6, max_usd=50)
        assert plan.sell_unwanted

    def test_floor_comes_from_the_order_book(self):
        # Mid says 0.70, but the book only bids 0.50 for 10 NO: the floor must
        # sit under the bid, or the FAK sell finds nothing to match.
        seen = []

        def book(token_id, shares):
            seen.append((token_id, shares))
            return 0.5

        plan = plan_buy(_market(), "YES", 10, max_usd=50, estimate=book)
        assert seen == [("222", 10)]
        assert plan.sell_floor == 0.45
        assert plan.est_recovered == 4.5

    def test_refuses_when_book_is_empty(self):
        def no_bids(token_id, shares):
            raise InsufficientLiquidity("no bids")

        with pytest.raises(ValueError, match="order book"):
            plan_buy(_market(), "YES", 10, max_usd=50, estimate=no_bids)

    def test_skip_sell_does_not_read_the_book(self):
        def boom(token_id, shares):
            raise AssertionError("book read on --skip-sell")

        plan_buy(_market(), "YES", 3, max_usd=50, skip_sell=True, estimate=boom)

    def test_skip_sell_allows_small_amounts(self):
        plan = plan_buy(_market(), "YES", 3, max_usd=50, skip_sell=True)
        assert not plan.sell_unwanted
        assert plan.est_cost == 3

    def test_refuses_bad_side_and_amount(self):
        with pytest.raises(ValueError):
            plan_buy(_market(), "MAYBE", 10, max_usd=50)
        with pytest.raises(ValueError):
            plan_buy(_market(), "YES", 0, max_usd=50)


def _client(sold: float = 10.0, ok: bool = True) -> MagicMock:
    client = create_autospec(SecureClient, instance=True)
    client.split_position.return_value.transaction_id = "relayer-1"
    client.split_position.return_value.wait.return_value.transaction_hash = "0xsplit"
    resp = MagicMock(
        ok=ok, order_id="0xorder", making_amount=sold, taking_amount=sold * 0.65, message="no fill"
    )
    client.place_market_order.return_value = resp
    return client


class TestExecute:
    def test_splits_then_sells_and_records(self, tmp_path):
        storage = PositionStorage(tmp_path / "positions.json")
        client = _client(sold=10.0)
        result = execute_buy(client, plan_buy(_market(), "YES", 10, max_usd=50), storage)

        split = client.split_position.call_args.kwargs
        assert split == {"condition_id": "0xcond", "amount": 10_000_000}
        sell = client.place_market_order.call_args.kwargs
        assert sell["asset_id"] == "222"
        assert sell["side"] == "SELL"
        assert sell["shares"] == 10
        assert sell["min_price"] == 0.63
        assert sell["order_type"] == "FAK"
        assert sell["builder_code"] == CHAINSTACK_LABS_BUILDER_CODE

        assert result.split_tx == "0xsplit"
        assert result.sold_shares == 10.0
        assert result.sell_error is None
        saved = storage.load_all()[0]
        assert saved["holder"] == "deposit"
        assert saved["token_id"] == "111"
        assert saved["unwanted_token_id"] == "222"
        assert saved["sell_proceeds"] == 6.5

    def test_partial_fill_is_reported(self, tmp_path):
        client = _client(sold=4.0)
        result = execute_buy(
            client, plan_buy(_market(), "YES", 10, max_usd=50), PositionStorage(tmp_path / "p.json")
        )
        assert "Partial fill" in result.sell_error

    def test_rejected_sell_is_reported_and_position_kept(self, tmp_path):
        storage = PositionStorage(tmp_path / "p.json")
        result = execute_buy(
            _client(ok=False), plan_buy(_market(), "NO", 10, max_usd=50), storage
        )
        assert result.sell_error == "no fill"
        assert storage.load_all()[0]["clob_filled"] is False

    def test_skip_sell_places_no_order(self, tmp_path):
        client = _client()
        execute_buy(
            client,
            plan_buy(_market(), "YES", 3, max_usd=50, skip_sell=True),
            PositionStorage(tmp_path / "p.json"),
        )
        client.place_market_order.assert_not_called()


def test_recorded_sale_is_net_of_taker_fee(tmp_path):
    market = _market(fee_schedule={"exponent": 1, "rate": 0.05})
    plan = plan_buy(market, "YES", 10, max_usd=50)
    client = _client(sold=10.0)  # taking_amount 6.5 for 10 NO (avg 0.65)
    result = execute_buy(client, plan, PositionStorage(tmp_path / "p.json"))
    assert result.sell_proceeds == pytest.approx(6.5 - 10 * 0.05 * 0.65 * 0.35)


# ── confirmed floor, fees and outcome names in the plan ──────────────────


class TestConfirmedFloor:
    def test_refuses_when_the_floor_dropped_below_the_confirmed_one(self):
        # Previewed at 0.63 (book 0.70); the book now pays 0.60 -> floor 0.54
        with pytest.raises(ValueError, match="price moved.*0.54.*0.63"):
            plan_buy(_market(), "YES", 10, max_usd=50, estimate=lambda t, s: 0.6, min_price=0.63)

    def test_same_or_higher_floor_goes_ahead(self):
        plan = plan_buy(_market(), "YES", 10, max_usd=50, min_price=0.63)
        assert plan.sell_floor == 0.63
        plan = plan_buy(_market(), "YES", 10, max_usd=50, estimate=lambda t, s: 0.8, min_price=0.63)
        assert plan.sell_floor == 0.72

    def test_ignored_with_skip_sell(self):
        plan = plan_buy(_market(), "YES", 3, max_usd=50, skip_sell=True, min_price=0.99)
        assert not plan.sell_unwanted


def test_estimate_subtracts_taker_and_builder_fees():
    market = _market(fee_schedule={"exponent": 1, "rate": 0.05})
    plan = plan_buy(market, "YES", 10, max_usd=50, builder_rate=0.01)
    fee = 10 * 0.05 * 0.63 * 0.37 + 6.3 * 0.01
    assert plan.est_recovered == round(6.3 - fee, 4)
    assert plan.est_cost == round(10 - plan.est_recovered, 4)


def test_plan_carries_outcome_names():
    plan = plan_buy(_market(outcomes=["Over", "Under"]), "NO", 10, max_usd=50)
    assert (plan.wanted_outcome, plan.unwanted_outcome) == ("Under", "Over")


def test_preview_shows_outcome_names_and_sub_cent_floor(capsys):
    from trade import _print_plan

    market = _market(outcomes=["Over", "Under"], yes_price=0.995, no_price=0.005)
    _print_plan(plan_buy(market, "YES", 10, max_usd=50))
    out = capsys.readouterr().out
    assert 'YES ("Over")' in out
    assert 'NO ("Under") at >= 0.004' in out


# ── after the split: never "nothing was bought" ──────────────────────────


from polymarket.errors import TimeoutError as SDKTimeoutError  # noqa: E402
from polymarket.errors import TransactionFailedError  # noqa: E402


def test_unconfirmed_split_is_recorded_as_pending_and_not_sold(tmp_path):
    storage = PositionStorage(tmp_path / "p.json")
    client = _client()
    client.split_position.return_value.wait.side_effect = SDKTimeoutError("timed out")
    result = execute_buy(client, plan_buy(_market(), "YES", 10, max_usd=50), storage)
    assert result.split_tx is None
    assert "not confirmed" in result.split_error
    assert result.split_relayer_id == "relayer-1"
    client.place_market_order.assert_not_called()
    saved = storage.load_all()[0]
    assert (saved["pending"], saved["split_relayer_id"], saved["status"]) == (
        "split", "relayer-1", "open"
    )


def test_failed_split_raises_nothing_spent(tmp_path):
    client = _client()
    client.split_position.return_value.wait.side_effect = TransactionFailedError("reverted")
    with pytest.raises(TransactionFailedError):
        execute_buy(client, plan_buy(_market(), "YES", 10, max_usd=50),
                    PositionStorage(tmp_path / "p.json"))


def test_storage_failure_after_the_sale_is_reported_not_raised(tmp_path):
    storage = PositionStorage(tmp_path / "p.json")
    storage.add = MagicMock(side_effect=OSError("disk full"))
    result = execute_buy(_client(), plan_buy(_market(), "YES", 10, max_usd=50), storage)
    assert result.split_tx == "0xsplit" and result.sold_shares == 10
    assert result.position_id is None
    assert "disk full" in result.record_error
    assert '"split_tx": "0xsplit"' in result.record_error  # enough to re-add it


def test_two_decimal_floor_is_not_a_partial_fill(tmp_path):
    # SDK floors 12.345 to 12.34 shares: 0.005 left is dust, not exit 3
    result = execute_buy(_client(sold=12.34), plan_buy(_market(), "YES", 12.345, max_usd=50),
                         PositionStorage(tmp_path / "p.json"))
    assert result.sell_error is None


def test_delayed_sale_still_unknown_is_pending(tmp_path, monkeypatch):
    import trade
    from lib.trading import Fill

    monkeypatch.setattr(trade, "order_fill", lambda client, resp: Fill(0.0, 0.0, pending=True))
    storage = PositionStorage(tmp_path / "p.json")
    result = execute_buy(_client(sold=0.0), plan_buy(_market(), "YES", 10, max_usd=50), storage)
    assert result.sale_pending
    saved = storage.load_all()[0]
    assert saved["pending"] == "sale"
    assert saved["sell_proceeds"] is None  # P&L falls back to the preview estimate
    assert saved["clob_order_id"] == "0xorder"


def test_delayed_sale_that_matched_records_its_proceeds(tmp_path, monkeypatch):
    import trade
    from lib.trading import Fill

    monkeypatch.setattr(trade, "order_fill", lambda c, r: Fill(10.0, 6.3, estimated=True))
    storage = PositionStorage(tmp_path / "p.json")
    result = execute_buy(_client(sold=0.0), plan_buy(_market(), "YES", 10, max_usd=50), storage)
    assert (result.sale_pending, result.sell_error, result.proceeds_estimated) == (
        False, None, True
    )
    assert storage.load_all()[0]["sell_proceeds"] == 6.3


# ── cmd_buy: exit codes and the confirm command ──────────────────────────


@pytest.fixture
def cli(monkeypatch, tmp_path):
    import trade

    class _Gamma:
        async def get_market(self, market_id):
            return _market()

    client = _client()
    monkeypatch.setattr(trade, "GammaClient", _Gamma)
    monkeypatch.setattr(trade, "sdk_estimator", lambda: (lambda t, s: 0.7))
    monkeypatch.setattr(trade, "builder_taker_rate", lambda: 0.0)
    monkeypatch.setattr(trade, "create_client", lambda: client)
    monkeypatch.setattr(trade, "PositionStorage", lambda: PositionStorage(tmp_path / "p.json"))
    return client


def _args(**overrides):
    from argparse import Namespace

    base = dict(market_id="559651", position="YES", amount=10.0, yes=False, skip_sell=False,
                slippage=10.0, min_price=None, json=False)
    base.update(overrides)
    return Namespace(**base)


def _run(args) -> int:
    import asyncio

    import trade

    return asyncio.run(trade.cmd_buy(args))


def test_preview_prints_the_confirm_command(cli, capsys):
    assert _run(_args(amount=12.5)) == 0
    out = capsys.readouterr().out
    assert "buy 559651 YES 12.5 --yes --min-price 0.63" in out
    cli.split_position.assert_not_called()


def test_confirm_refuses_if_the_price_moved(cli, capsys):
    assert _run(_args(yes=True, min_price=0.65)) == 1
    assert "price moved" in capsys.readouterr().err
    cli.split_position.assert_not_called()


def test_exit_4_when_the_split_is_unconfirmed(cli, capsys):
    cli.split_position.return_value.wait.side_effect = SDKTimeoutError("timed out")
    assert _run(_args(yes=True, min_price=0.63)) == 4
    out = capsys.readouterr().out
    assert "relayer-1" in out and "Don't retry" in out


def test_exit_1_when_the_relayer_reports_the_split_failed(cli, capsys):
    cli.split_position.return_value.wait.side_effect = TransactionFailedError("reverted")
    assert _run(_args(yes=True, min_price=0.63)) == 1
    assert "nothing was bought" in capsys.readouterr().err


def test_corrupt_positions_file_refuses_before_the_split(cli, tmp_path, capsys):
    (tmp_path / "p.json").write_text("[{")
    assert _run(_args(yes=True)) == 1
    assert "not valid JSON" in capsys.readouterr().err
    cli.split_position.assert_not_called()


def test_yes_without_min_price_refuses_before_spending(cli, capsys):
    """--yes on a buy that sells the other side needs the confirmed floor."""
    assert _run(_args(yes=True)) == 1
    cli.split_position.assert_not_called()
    err = capsys.readouterr().err
    assert "--min-price" in err and "--yes --min-price" in err


def test_skip_sell_needs_no_min_price(cli):
    """No sell order is placed, so there's no floor to confirm."""
    _run(_args(yes=True, skip_sell=True))
    cli.split_position.assert_called_once()
