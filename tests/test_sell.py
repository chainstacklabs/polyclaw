"""Sell rules (preview/guardrails) and the merge + sell flow on the deposit wallet."""

from unittest.mock import MagicMock, create_autospec

import pytest
from polymarket import SecureClient

from lib.contracts import CONTRACTS
from lib.gamma_client import Market
from lib.position_storage import PositionEntry, PositionStorage
from lib.trading import CHAINSTACK_LABS_BUILDER_CODE
from lib.wallet_manager import WalletManager
from sell import InsufficientLiquidity, execute_sell, plan_sell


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


def _position(**overrides) -> dict:
    base = dict(
        position_id="abcd1234-0000",
        market_id="559651",
        question="Xi Jinping out before 2027?",
        position="YES",
        token_id="111",
        unwanted_token_id="222",
        status="open",
        holder="deposit",
        protocol="v1",
    )
    base.update(overrides)
    return base


def _estimate(price: float = 0.5):
    calls = []

    def estimate(token_id, shares):
        calls.append((token_id, shares))
        return price

    estimate.calls = calls
    return estimate


class TestPlan:
    def test_full_exit_sells_everything(self):
        est = _estimate(0.5)
        plan = plan_sell(_position(), _market(), 10, 0, est)
        assert (plan.merge_shares, plan.sell_shares) == (0, 10)
        assert est.calls == [("111", 10)]
        assert plan.sell_floor == 0.47  # 5% under 0.50, on the 0.01 grid
        assert plan.est_proceeds == 4.7
        assert plan.full_exit

    def test_full_exit_merges_leftover_pairs_first(self):
        plan = plan_sell(_position(), _market(), 10, 3, _estimate(0.5))
        assert (plan.merge_shares, plan.sell_shares) == (3, 7)
        assert plan.est_proceeds == round(3 + 7 * 0.47, 4)

    def test_merge_only_when_remainder_is_below_minimum(self):
        est = _estimate()
        plan = plan_sell(_position(), _market(), 6, 3, est)
        assert (plan.merge_shares, plan.sell_shares) == (3, 0)
        assert est.calls == []  # no book lookup without a sell

    def test_sell_amount_rounds_down_to_cents(self):
        plan = plan_sell(_position(), _market(), 10.456789, 0, _estimate())
        assert plan.sell_shares == 10.45

    def test_floor_shares_preserves_exact_cents_without_overselling_sub_cent_shortfall(self):
        # 5.1 * 100 == 509.99999999999994 and 8.2 - 3.2 == 4.999999999999999 in IEEE-754 float:
        # exact cent balances must not lose 0.01 shares or drop a valid 5.00-share remainder below minimum.
        plan_exact = plan_sell(_position(), _market(), 5.1, 0, _estimate())
        assert plan_exact.sell_shares == 5.1
        plan_after_merge = plan_sell(_position(), _market(), 8.2, 3.2, _estimate())
        assert (plan_after_merge.merge_shares, plan_after_merge.sell_shares) == (3.2, 5.0)
        # 1 base unit short (5.099999 shares = 5,099,999 raw units) must still floor down to 5.09.
        plan_short = plan_sell(_position(), _market(), 5.099999, 0, _estimate())
        assert plan_short.sell_shares == 5.09

    def test_partial_sell_checks_minimum_after_cent_flooring(self):
        with pytest.raises(ValueError, match="minimum"):
            plan_sell(_position(), _market(order_min_size=5.005), 10, 0, _estimate(), shares=5.006)

    def test_partial_sell_skips_merge(self):
        plan = plan_sell(_position(), _market(), 10, 3, _estimate(), shares=6)
        assert (plan.merge_shares, plan.sell_shares) == (0, 6)
        assert not plan.full_exit

    def test_slippage_widens_the_floor(self):
        plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5), slippage_pct=20)
        assert plan.sell_floor == 0.4

    @pytest.mark.parametrize(
        ("position", "market", "match"),
        [
            (_position(status="closed"), _market(), "not open"),
            (_position(holder="eoa"), _market(), "recover scan"),
            (_position(), _market(closed=True), "redeem list"),
            (_position(), _market(resolved=True), "redeem list"),
            (_position(), _market(accepting_orders=False), "not accepting orders"),
            (_position(), _market(version=None), "unknown protocol"),
        ],
    )
    def test_refuses_when_position_or_market_cant_sell(self, position, market, match):
        with pytest.raises(ValueError, match=match):
            plan_sell(position, market, 10, 0, _estimate())

    def test_refuses_empty_balance(self):
        with pytest.raises(ValueError, match="holds no YES shares"):
            plan_sell(_position(), _market(), 0, 0, _estimate())

    def test_refuses_balance_below_minimum(self):
        with pytest.raises(ValueError, match="5-share minimum"):
            plan_sell(_position(), _market(), 3, 0, _estimate())

    def test_refuses_bad_share_amounts(self):
        with pytest.raises(ValueError, match="more than the 10 held"):
            plan_sell(_position(), _market(), 10, 0, _estimate(), shares=11)
        with pytest.raises(ValueError, match="5-share minimum"):
            plan_sell(_position(), _market(), 10, 0, _estimate(), shares=2)
        with pytest.raises(ValueError, match="greater than 0"):
            plan_sell(_position(), _market(), 10, 0, _estimate(), shares=0)

    def test_refuses_when_book_is_too_thin(self):
        def no_liquidity(token_id, shares):
            raise InsufficientLiquidity("only 4 shares bid")

        with pytest.raises(ValueError, match="can't absorb 10 shares"):
            plan_sell(_position(), _market(), 10, 0, no_liquidity)

    def test_allows_sell_under_one_dollar(self):
        # 10 shares at ~0.05 = $0.50: Polymarket's minimum is in shares, and a
        # $0.98 sale filled live (2026-11-23), so no dollar floor on sells.
        plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.05))
        assert plan.sell_shares == 10


def _client(sold: float = 7.0, proceeds: float = 3.5, ok: bool = True) -> MagicMock:
    client = create_autospec(SecureClient, instance=True)
    client.merge_positions.return_value.wait.return_value.transaction_hash = "0xmerge"
    client.place_market_order.return_value = MagicMock(
        ok=ok, order_id="0xorder", making_amount=sold, taking_amount=proceeds, message="no fill"
    )
    return client


def _storage(tmp_path) -> PositionStorage:
    storage = PositionStorage(tmp_path / "positions.json")
    storage.add(
        PositionEntry(
            position_id="abcd1234-0000",
            market_id="559651",
            question="q",
            position="YES",
            token_id="111",
            entry_time="2026-11-20T00:00:00+00:00",
            entry_amount=10,
            entry_price=0.3,
            split_tx="0xsplit",
            condition_id="0xcond",
            holder="deposit",
            unwanted_token_id="222",
        )
    )
    return storage


class TestExecute:
    def test_proceeds_are_net_of_taker_fee(self, tmp_path):
        market = _market(fee_schedule={"exponent": 1, "rate": 0.05})
        plan = plan_sell(_position(), market, 7, 0, _estimate(0.5))
        result = execute_sell(_client(sold=7.0, proceeds=3.5), plan, _storage(tmp_path))
        assert result.proceeds == pytest.approx(3.5 - 7 * 0.05 * 0.5 * 0.5)

    def test_merges_then_sells_and_closes(self, tmp_path):
        storage = _storage(tmp_path)
        client = _client(sold=7.0, proceeds=3.5)
        plan = plan_sell(_position(), _market(), 10, 3, _estimate(0.5))
        result = execute_sell(client, plan, storage)

        assert client.merge_positions.call_args.kwargs == {
            "condition_id": "0xcond",
            "amount": 3_000_000,
        }
        sell = client.place_market_order.call_args.kwargs
        assert sell["asset_id"] == "111"
        assert sell["side"] == "SELL"
        assert sell["shares"] == 7
        assert sell["min_price"] == 0.47
        assert sell["order_type"] == "FAK"
        assert sell["builder_code"] == CHAINSTACK_LABS_BUILDER_CODE

        assert result.error is None
        assert (result.merge_tx, result.sold_shares, result.proceeds) == ("0xmerge", 7, 3.5)
        saved = storage.load_all()[0]
        assert saved["status"] == "closed"
        assert saved["exits"][0]["merged_shares"] == 3
        assert saved["exits"][0]["proceeds"] == 3.5

    def test_leftover_other_side_keeps_position_open(self, tmp_path):
        # 10 YES + 12 NO: merge 10 pairs, 2 NO stay in the wallet
        storage = _storage(tmp_path)
        plan = plan_sell(_position(), _market(), 10, 12, _estimate(0.5))
        assert (plan.merge_shares, plan.sell_shares) == (10, 0)
        execute_sell(_client(), plan, storage)
        assert storage.load_all()[0]["status"] == "open"

    def test_partial_fill_keeps_position_open(self, tmp_path):
        storage = _storage(tmp_path)
        plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5))
        result = execute_sell(_client(sold=4.0, proceeds=2.0), plan, storage)
        assert "Partial fill" in result.error
        saved = storage.load_all()[0]
        assert saved["status"] == "open"
        assert saved["exits"][0]["sold_shares"] == 4.0

    def test_partial_sell_keeps_position_open(self, tmp_path):
        storage = _storage(tmp_path)
        plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5), shares=5)
        result = execute_sell(_client(sold=5.0, proceeds=2.5), plan, storage)
        assert result.error is None
        assert storage.load_all()[0]["status"] == "open"

    def test_sale_for_a_deleted_position_is_reported_unrecorded(self, tmp_path):
        storage = _storage(tmp_path)
        plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5))
        storage.delete(plan.position_id)  # gone between planning and recording
        result = execute_sell(_client(sold=10.0, proceeds=5.0), plan, storage)
        assert "no longer in positions.json" in result.record_error
        assert "Unrecorded exit" in result.record_error

    def test_rejected_order_records_nothing(self, tmp_path):
        storage = _storage(tmp_path)
        plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5))
        result = execute_sell(_client(ok=False), plan, storage)
        assert result.error == "no fill"
        saved = storage.load_all()[0]
        assert saved["status"] == "open"
        assert saved["exits"] == []

    def test_sell_error_after_merge_is_reported_not_raised(self, tmp_path):
        storage = _storage(tmp_path)
        client = _client()
        client.place_market_order.side_effect = RuntimeError("timeout")
        plan = plan_sell(_position(), _market(), 10, 3, _estimate(0.5))
        result = execute_sell(client, plan, storage)
        assert result.error == "timeout"
        assert storage.load_all()[0]["exits"][0]["merge_tx"] == "0xmerge"

    def test_sell_error_without_merge_raises(self, tmp_path):
        client = _client()
        client.place_market_order.side_effect = RuntimeError("timeout")
        plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5))
        with pytest.raises(RuntimeError):
            execute_sell(client, plan, _storage(tmp_path))


class TestBalances:
    @pytest.mark.parametrize(
        ("protocol", "ledger"), [("v1", CONTRACTS["CTF"]), ("v2", CONTRACTS["POSITION_MANAGER"])]
    )
    def test_reads_the_ledger_for_the_protocol(self, monkeypatch, protocol, ledger):
        w3 = MagicMock()
        w3.eth.contract.return_value.functions.balanceOf.return_value.call.return_value = 7_500_000
        monkeypatch.setattr(WalletManager, "web3", lambda self: w3)
        owner = "0x" + "11" * 20
        balance = WalletManager().token_balance(owner, "111", protocol)
        assert balance == 7.5
        assert w3.eth.contract.call_args.kwargs["address"].lower() == ledger.lower()


# ── confirmed floor and fees in the plan ─────────────────────────────────


class TestConfirmedFloor:
    def test_refuses_when_the_floor_dropped(self):
        with pytest.raises(ValueError, match="price moved.*0.42.*0.47"):
            plan_sell(_position(), _market(), 10, 0, _estimate(0.45), min_price=0.47)

    def test_same_floor_goes_ahead(self):
        assert plan_sell(_position(), _market(), 10, 0, _estimate(0.5), min_price=0.47).sell_floor == 0.47

    def test_merge_only_ignores_it(self):
        plan = plan_sell(_position(), _market(), 6, 3, _estimate(), min_price=0.99)
        assert plan.sell_shares == 0


def test_estimate_subtracts_taker_and_builder_fees():
    market = _market(fee_schedule={"exponent": 1, "rate": 0.05})
    plan = plan_sell(_position(), market, 10, 3, _estimate(0.5), builder_rate=0.01)
    gross = 7 * 0.47
    assert plan.est_proceeds == round(3 + gross - 7 * 0.05 * 0.47 * 0.53 - gross * 0.01, 4)


def test_confirm_command_pins_the_floor():
    from argparse import Namespace

    from sell import confirm_command

    plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5), shares=6)
    args = Namespace(shares=6.0, slippage=5.0)
    assert confirm_command(plan, args) == (
        "uv run python scripts/polyclaw.py sell abcd1234-0000 --yes --shares 6 --min-price 0.47"
    )


# ── shared balances: a sell takes only its own position's part ───────────


def test_full_exit_sells_only_this_positions_share_of_the_wallet():
    from lib.pnl import shared_holdings

    a = _position(position_id="a", entry_amount=10, sold_shares=10)
    b = _position(position_id="b", entry_amount=10, sold_shares=10)
    held, other = shared_holdings(a, [a, b], lambda t: {"111": 20.0}.get(t, 0.0))
    plan = plan_sell(a, _market(), held, other, _estimate(0.5))
    assert (plan.sell_shares, plan.merge_shares) == (10, 0)  # not the wallet's 20


def test_yes_exit_doesnt_merge_another_positions_no():
    from lib.pnl import shared_holdings

    a = _position(position_id="a", entry_amount=10, sold_shares=10)
    b = _position(position_id="b", position="NO", token_id="222", unwanted_token_id="111",
                  entry_amount=10, sold_shares=10)
    held, other = shared_holdings(a, [a, b], lambda t: 10.0)
    plan = plan_sell(a, _market(), held, other, _estimate(0.5))
    assert plan.merge_shares == 0


# ── execution: emptying --shares sell, delayed orders, unconfirmed merge ─


def test_shares_sell_that_empties_the_position_closes_it(tmp_path):
    storage = _storage(tmp_path)
    plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5), shares=10)
    execute_sell(_client(sold=10.0, proceeds=5.0), plan, storage)
    assert storage.load_all()[0]["status"] == "closed"


def test_delayed_sale_still_unknown_is_recorded_as_pending(tmp_path, monkeypatch):
    import sell
    from lib.trading import Fill

    monkeypatch.setattr(sell, "order_fill", lambda c, r: Fill(0.0, 0.0, pending=True))
    storage = _storage(tmp_path)
    plan = plan_sell(_position(), _market(), 10, 0, _estimate(0.5))
    result = execute_sell(_client(sold=0.0), plan, storage)
    assert result.sale_pending
    saved = storage.load_all()[0]
    assert saved["status"] == "open"
    assert saved["exits"][0]["pending"] is True
    assert saved["exits"][0]["requested_shares"] == 10
    assert saved["exits"][0]["order_id"] == "0xorder"


def test_unconfirmed_merge_stops_before_selling(tmp_path):
    from polymarket.errors import TimeoutError as SDKTimeoutError

    storage = _storage(tmp_path)
    client = _client()
    client.merge_positions.return_value.transaction_id = "relayer-9"
    client.merge_positions.return_value.wait.side_effect = SDKTimeoutError("timed out")
    plan = plan_sell(_position(), _market(), 10, 3, _estimate(0.5))
    result = execute_sell(client, plan, storage)
    assert result.merge_relayer_id == "relayer-9"
    client.place_market_order.assert_not_called()
    saved = storage.load_all()[0]
    assert saved["status"] == "open"
    [record] = saved["exits"]
    assert record["merged_shares"] == 0  # not confirmed, so not counted as merged
    assert record["merge_pending_shares"] == 3
    assert record["merge_relayer_id"] == "relayer-9"


def test_failed_merge_raises_nothing_changed(tmp_path):
    from polymarket.errors import TransactionFailedError

    client = _client()
    client.merge_positions.return_value.wait.side_effect = TransactionFailedError("reverted")
    plan = plan_sell(_position(), _market(), 10, 3, _estimate(0.5))
    with pytest.raises(TransactionFailedError):
        execute_sell(client, plan, _storage(tmp_path))


def test_cmd_sell_reads_only_its_share_and_exits_4_on_pending(tmp_path, monkeypatch, capsys):
    from argparse import Namespace

    import sell
    from lib.trading import Fill

    storage = _storage(tmp_path)  # abcd1234: 10 YES + 10 NO recorded (no sale)
    storage.add(PositionEntry(
        position_id="ffff0000", market_id="559651", question="q", position="YES",
        token_id="111", entry_time="t", entry_amount=10, entry_price=0.3, split_tx="0xs",
        condition_id="0xcond", holder="deposit", unwanted_token_id="222", sold_shares=10,
    ))

    class _Manager:
        deposit_wallet = "0xdeposit"

        def web3(self):
            return _CHAIN

        def token_balance(self, owner, token, protocol, block="latest"):
            return {"111": 20.0, "222": 10.0}[token]

    class _Gamma:
        async def get_market(self, market_id):
            return _market()

    client = _client(sold=0.0)
    monkeypatch.setattr(sell, "PositionStorage", lambda: storage)
    monkeypatch.setattr(sell, "WalletManager", _Manager)
    monkeypatch.setattr(sell, "GammaClient", _Gamma)
    monkeypatch.setattr(sell, "sdk_estimator", lambda: _estimate(0.5))
    monkeypatch.setattr(sell, "builder_taker_rate", lambda: 0.0)
    monkeypatch.setattr(sell, "create_client", lambda: client)
    monkeypatch.setattr(sell, "order_fill", lambda c, r: Fill(0.0, 0.0, pending=True))
    args = Namespace(position_id="ffff", shares=None, slippage=5.0, min_price=0.01,
                     yes=True, json=False)
    assert sell.cmd_sell(args) == 4
    # ffff's share: 10 of the wallet's 20 YES and none of abcd's 10 NO
    sold = client.place_market_order.call_args.kwargs
    assert sold["shares"] == 10
    client.merge_positions.assert_not_called()
    assert "Don't retry" in capsys.readouterr().out


def test_cmd_sell_pending_sale_that_cant_be_recorded_still_exits_4(tmp_path, monkeypatch, capsys):
    from argparse import Namespace

    import sell
    from lib.trading import Fill

    storage = _storage(tmp_path)

    def broken_record(*a, **kw):
        raise OSError("disk full")

    monkeypatch.setattr(storage, "record_exit", broken_record)

    class _Manager:
        deposit_wallet = "0xdeposit"

        def web3(self):
            return _CHAIN

        def token_balance(self, owner, token, protocol, block="latest"):
            return {"111": 10.0, "222": 0.0}[token]

    class _Gamma:
        async def get_market(self, market_id):
            return _market()

    monkeypatch.setattr(sell, "PositionStorage", lambda: storage)
    monkeypatch.setattr(sell, "WalletManager", _Manager)
    monkeypatch.setattr(sell, "GammaClient", _Gamma)
    monkeypatch.setattr(sell, "sdk_estimator", lambda: _estimate(0.5))
    monkeypatch.setattr(sell, "builder_taker_rate", lambda: 0.0)
    monkeypatch.setattr(sell, "create_client", lambda: _client(sold=0.0))
    monkeypatch.setattr(sell, "order_fill", lambda c, r: Fill(0.0, 0.0, pending=True))
    args = Namespace(position_id="abcd", shares=None, slippage=5.0, min_price=0.01,
                     yes=True, json=False)
    assert sell.cmd_sell(args) == 4
    out = capsys.readouterr()
    assert "0xorder" in out.out and "Don't retry" in out.out
    assert "disk full" in out.err and '"order_id": "0xorder"' in out.err


_CHAIN = MagicMock()  # web3 stand-in: only eth.block_number is read


def _cmd_sell_env(tmp_path, monkeypatch, balances):
    import sell

    storage = _storage(tmp_path)

    class _Manager:
        deposit_wallet = "0xdeposit"

        def web3(self):
            return _CHAIN

        def token_balance(self, owner, token, protocol, block="latest"):
            return balances[token]

    class _Gamma:
        async def get_market(self, market_id):
            return _market()

    client = _client(sold=10.0)
    monkeypatch.setattr(sell, "PositionStorage", lambda: storage)
    monkeypatch.setattr(sell, "WalletManager", _Manager)
    monkeypatch.setattr(sell, "GammaClient", _Gamma)
    monkeypatch.setattr(sell, "sdk_estimator", lambda: _estimate(0.5))
    monkeypatch.setattr(sell, "builder_taker_rate", lambda: 0.0)
    monkeypatch.setattr(sell, "create_client", lambda: client)
    return sell, client


def test_cmd_sell_yes_without_min_price_refuses_a_sell_order(tmp_path, monkeypatch, capsys):
    import json
    from argparse import Namespace

    sell, client = _cmd_sell_env(tmp_path, monkeypatch, {"111": 10.0, "222": 0.0})
    args = Namespace(position_id="abcd", shares=None, slippage=5.0, min_price=None, yes=True, json=True)
    assert sell.cmd_sell(args) == 1
    client.place_market_order.assert_not_called()
    out = json.loads(capsys.readouterr().out)
    assert out["executed"] is False and "--min-price" in out["confirm_command"]


def test_cmd_sell_merge_only_needs_no_min_price(tmp_path, monkeypatch):
    from argparse import Namespace

    sell, client = _cmd_sell_env(tmp_path, monkeypatch, {"111": 10.0, "222": 10.0})
    args = Namespace(position_id="abcd", shares=None, slippage=5.0, min_price=None, yes=True, json=False)
    sell.cmd_sell(args)
    client.merge_positions.assert_called_once()
    client.place_market_order.assert_not_called()


def test_cmd_sell_refuses_when_unconfirmed_claims_overlap(tmp_path, monkeypatch, capsys):
    from argparse import Namespace

    # abcd and ffff each sold 10 YES with a delayed order; one filled. The
    # wallet's 10 YES are one of theirs: neither may sell them.
    sell, client = _cmd_sell_env(tmp_path, monkeypatch, {"111": 10.0, "222": 0.0})
    storage = sell.PositionStorage()
    storage.add(PositionEntry(
        position_id="ffff0000", market_id="559651", question="q", position="YES",
        token_id="111", entry_time="t", entry_amount=10, entry_price=0.3, split_tx="0xs",
        condition_id="0xcond", holder="deposit", unwanted_token_id="222", sold_shares=10,
    ))
    pending = {"sold_shares": 0.0, "merged_shares": 0.0, "proceeds": 0.0, "pending": True,
               "requested_shares": 10.0, "order_id": "0xo"}
    storage.record_exit("abcd1234-0000", dict(pending), close=False)
    storage.record_exit("ffff0000", dict(pending), close=False)
    args = Namespace(position_id="ffff", shares=None, slippage=5.0, min_price=0.01,
                     yes=True, json=False)
    assert sell.cmd_sell(args) == 1
    client.place_market_order.assert_not_called()
    client.merge_positions.assert_not_called()
    assert "positions close" in capsys.readouterr().err


def test_cmd_sell_reads_both_sides_at_one_block(tmp_path, monkeypatch):
    from argparse import Namespace
    from types import SimpleNamespace as NS

    # abcd's merge of its 10 pairs is unconfirmed; ffff holds 10 settled YES.
    # The merge lands between the YES and the NO read: mixing the two states
    # would give abcd 10 YES (ffff's) and 0 NO, and sell them.
    sell, client = _cmd_sell_env(tmp_path, monkeypatch, {})
    storage = sell.PositionStorage()
    storage.add(PositionEntry(
        position_id="ffff0000", market_id="559651", question="q", position="YES",
        token_id="111", entry_time="t", entry_amount=10, entry_price=0.3, split_tx="0xs",
        condition_id="0xcond", holder="deposit", unwanted_token_id="222", sold_shares=10,
    ))
    storage.record_exit("abcd1234-0000", {
        "merged_shares": 0.0, "merge_pending_shares": 10.0, "merge_relayer_id": "r1",
        "sold_shares": 0.0, "proceeds": 0.0,
    }, close=False)
    before, after = {"111": 20.0, "222": 10.0}, {"111": 10.0, "222": 0.0}

    class _Manager:
        deposit_wallet = "0xdeposit"
        reads = 0

        def web3(self):
            return NS(eth=NS(block_number=100))  # before the merge landed

        def token_balance(self, owner, token, protocol, block="latest"):
            if block == 100:
                return before[token]
            _Manager.reads += 1
            return (before if _Manager.reads == 1 else after)[token]

    monkeypatch.setattr(sell, "WalletManager", _Manager)
    args = Namespace(position_id="abcd", shares=None, slippage=5.0, min_price=0.01,
                     yes=True, json=False)
    sell.cmd_sell(args)
    client.place_market_order.assert_not_called()  # never sells ffff's YES
    assert client.merge_positions.call_args.kwargs["amount"] == 10_000_000


def test_merge_only_exit_skips_the_builder_fee_lookup(tmp_path, monkeypatch):
    from argparse import Namespace

    from lib.trading import ConfigError

    sell, client = _cmd_sell_env(tmp_path, monkeypatch, {"111": 10.0, "222": 10.0})

    def lookup_down():
        raise ConfigError("Could not read the builder fee")

    monkeypatch.setattr(sell, "builder_taker_rate", lookup_down)
    args = Namespace(position_id="abcd", shares=None, slippage=5.0, min_price=None,
                     yes=True, json=False)
    assert sell.cmd_sell(args) == 0
    client.merge_positions.assert_called_once()
    # A plan that sells still needs it
    sell, client = _cmd_sell_env(tmp_path / "b", monkeypatch, {"111": 10.0, "222": 0.0})
    monkeypatch.setattr(sell, "builder_taker_rate", lookup_down)
    args.min_price = 0.01
    assert sell.cmd_sell(args) == 1
    client.place_market_order.assert_not_called()


def test_cmd_sell_refuses_to_sell_shares_a_pending_merge_may_spend(tmp_path, monkeypatch, capsys):
    from argparse import Namespace

    # abcd's merge of its 10 pairs is unconfirmed; ffff holds 10 settled YES.
    # Selling abcd's 10 YES now would sell ffff's if the merge lands first.
    sell, client = _cmd_sell_env(tmp_path, monkeypatch, {"111": 20.0, "222": 10.0})
    storage = sell.PositionStorage()
    storage.add(PositionEntry(
        position_id="ffff0000", market_id="559651", question="q", position="YES",
        token_id="111", entry_time="t", entry_amount=10, entry_price=0.3, split_tx="0xs",
        condition_id="0xcond", holder="deposit", unwanted_token_id="222", sold_shares=10,
    ))
    storage.record_exit("abcd1234-0000", {
        "merged_shares": 0.0, "merge_pending_shares": 10.0, "merge_relayer_id": "r1",
        "sold_shares": 0.0, "proceeds": 0.0,
    }, close=False)
    args = Namespace(position_id="abcd", shares=10.0, slippage=5.0, min_price=0.01,
                     yes=True, json=False)
    assert sell.cmd_sell(args) == sell.EXIT_REFUSED
    client.place_market_order.assert_not_called()
    assert "ffff0000 holds the same token" in capsys.readouterr().err
