"""Delayed orders: the exchange answers "delayed" with zero amounts.

Before, a buy read that as "nothing sold" (exit 3, no proceeds recorded)
and a later redeem could count the sold side as auto-redeem payout.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

from polymarket.errors import RequestRejectedError

from lib.trading import order_fill


class _Clock:
    def __init__(self):
        self.now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def _resp(status="matched", making=10.0, taking=6.5):
    return SimpleNamespace(
        ok=True, order_id="0xo", status=status, making_amount=making, taking_amount=taking
    )


def _order(status, matched, price=0.6):
    return SimpleNamespace(status=status, size_matched=matched, price=price)


def _fill(client, resp):
    clock = _Clock()
    return order_fill(client, resp, sleep=clock.sleep, clock=clock)


def test_matched_order_uses_the_response():
    client = MagicMock()
    fill = _fill(client, _resp())
    assert (fill.shares, fill.gross, fill.pending) == (10.0, 6.5, False)
    client.get_order.assert_not_called()


def test_delayed_order_is_polled_until_it_matches():
    client = MagicMock()
    client.get_order.side_effect = [
        RequestRejectedError("Order 0xo not found", status=404),  # not visible yet
        _order("DELAYED", 0),
        _order("MATCHED", 10, price=0.6),
    ]
    fill = _fill(client, _resp("delayed", 0, 0))
    assert (fill.shares, fill.gross, fill.pending, fill.estimated) == (10.0, 6.0, False, True)
    assert client.get_order.call_args.kwargs == {"order_id": "0xo"}


def test_delayed_order_that_was_killed_unfilled():
    client = MagicMock()
    client.get_order.return_value = _order("CANCELED", 0)
    fill = _fill(client, _resp("delayed", 0, 0))
    assert (fill.shares, fill.pending, fill.estimated) == (0.0, False, False)


def test_delayed_order_still_unknown_is_pending_not_unfilled():
    client = MagicMock()
    client.get_order.side_effect = RequestRejectedError("Order 0xo not found", status=404)
    fill = _fill(client, _resp("delayed", 0, 0))
    assert fill.pending
    assert 10 <= client.get_order.call_count <= 16  # ~15 s at 1 s polls
