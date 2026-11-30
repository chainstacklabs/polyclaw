"""Delayed fills are valued from the order's trades, not its floor price."""

from types import SimpleNamespace as NS

from lib.trading import matched_fills, net_sale_proceeds


def matched_gross(client, order):
    fills = matched_fills(client, order)
    return None if fills is None else sum(n * p for n, p in fills)


TOKEN = "111"


def _client(trades):
    return NS(list_account_trades=lambda id: [NS(items=[t for t in trades if t.id == id])])


def _order(trade_ids, matched=5.0):
    return NS(id="0xorder", asset_id=TOKEN, size_matched=matched, price=0.34, associate_trades=trade_ids)


def _maker(price, amount, asset=TOKEN):
    return NS(asset_id=asset, price=price, matched_amount=amount)


def test_single_maker_matches_live_trade():
    # Live 2026-11-29: floor 0.34, filled at 0.38 -> 1.90 gross (wallet got 1.90 - fee).
    trade = NS(id="t1", taker_order_id="0xorder", size=5, price=0.38, maker_orders=[_maker(0.38, 5)])
    assert abs(matched_gross(_client([trade]), _order(("t1",))) - 1.90) < 1e-9


def test_several_makers_and_other_token():
    trade = NS(id="t1", taker_order_id="0xorder", size=5, price=0.4, maker_orders=[
        _maker(0.40, 3),
        _maker(0.65, 2, asset="222"),  # resting NO sell at 0.65 -> YES at 0.35
    ])
    assert abs(matched_gross(_client([trade]), _order(("t1",))) - (1.2 + 0.7)) < 1e-9


def test_none_when_trades_dont_add_up_or_fail():
    trade = NS(id="t1", taker_order_id="0xorder", size=3, price=0.4, maker_orders=[_maker(0.4, 3)])
    assert matched_gross(_client([trade]), _order(("t1",))) is None  # 3 of 5 shares
    broken = NS(list_account_trades=lambda id: (_ for _ in ()).throw(RuntimeError("down")))
    assert matched_gross(broken, _order(("t1",))) is None


def test_empty_associate_trades_reads_the_tokens_account_trades():
    # SDK 0.20.1: associate_trades may be omitted (empty). Find the order's
    # trades among the account's trades on its token.
    calls = []
    ours = NS(id="t1", taker_order_id="0xorder", size=5, price=0.38, maker_orders=[_maker(0.38, 5)])
    other = NS(id="t0", taker_order_id="0xelse", size=9, price=0.5, maker_orders=[_maker(0.5, 9)])

    def list_account_trades(**kw):
        calls.append(kw)
        return [NS(items=[other, ours])]

    client = NS(list_account_trades=list_account_trades)
    assert abs(matched_gross(client, _order(())) - 1.90) < 1e-9
    assert calls == [{"asset_id": TOKEN}]


def test_fee_is_charged_per_fill():
    # 5 at 0.20 and 5 at 0.80, rate 0.05: fee 5*0.05*0.16 twice = 0.08, not
    # 10*0.05*0.25 = 0.125 at the 0.50 average price.
    schedule = {"rate": 0.05, "exponent": 1}
    assert abs(net_sale_proceeds(10, 5.0, schedule, fills=[(5, 0.2), (5, 0.8)]) - 4.92) < 1e-9
    assert abs(net_sale_proceeds(10, 5.0, schedule) - 4.875) < 1e-9
