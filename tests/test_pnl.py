"""Position P&L from cost, cash back and current holdings; balance reads."""

from unittest.mock import MagicMock, create_autospec

from polymarket import SecureClient

from lib.pnl import position_pnl
from lib.position_storage import PositionEntry, PositionStorage
from lib.wallet_manager import WalletManager
from positions import BalanceReader
from redeem import Claim, _redeem, assess


def _pos(**overrides) -> dict:
    base = dict(
        position_id="abcd1234",
        position="YES",
        token_id="111",
        unwanted_token_id="222",
        entry_amount=10.0,
        entry_price=0.37,  # preview estimate of cost per share
        sold_shares=10.0,
        sell_proceeds=6.5,
        status="open",
        holder="deposit",
        exits=[],
    )
    base.update(overrides)
    return base


def test_open_position_from_chain_balances():
    # Paid 10, got 6.5 back for NO: cost 3.5. Holds 10 YES at 0.40 = 4.00.
    pnl = position_pnl(_pos(), yes_price=0.4, no_price=0.6, balances=(10.0, 0.0))
    assert (pnl.cost, pnl.value, pnl.realized, pnl.pnl) == (3.5, 4.0, 0.0, 0.5)
    assert pnl.pnl_pct == round(0.5 / 3.5 * 100, 2)
    assert not pnl.cost_estimated
    assert pnl.holdings_source == "chain"


def test_no_side_uses_no_price():
    pnl = position_pnl(_pos(position="NO"), yes_price=0.4, no_price=0.6, balances=(10.0, 0.0))
    assert pnl.price == 0.6
    assert pnl.value == 6.0


def test_cost_falls_back_to_preview_estimate():
    pnl = position_pnl(_pos(sell_proceeds=None), 0.4, 0.6, balances=(10.0, 0.0))
    assert pnl.cost == 3.7
    assert pnl.cost_estimated


def test_leftover_other_side_counts_at_its_price():
    # Buy's sell filled 4 of 10: 6 NO still held
    pos = _pos(sold_shares=4.0, sell_proceeds=2.6)
    pnl = position_pnl(pos, 0.4, 0.6, balances=(10.0, 6.0))
    assert pnl.cost == 7.4
    assert pnl.value == round(10 * 0.4 + 6 * 0.6, 4)


def test_sold_position_realizes_sales_and_merges():
    exits = [{"merged_shares": 6.0, "sold_shares": 4.0, "proceeds": 1.8}]
    pos = _pos(sold_shares=4.0, sell_proceeds=2.6, exits=exits, status="closed")
    pnl = position_pnl(pos, 0.4, 0.6, balances=(0.0, 0.0))
    assert pnl.realized == 7.8  # 6 pairs merged at 1 pUSD + 1.80 from the sale
    assert pnl.pnl == round(7.8 - 7.4, 4)


def test_recorded_holdings_without_chain():
    exits = [{"merged_shares": 6.0, "sold_shares": 0.0, "proceeds": 0.0}]
    pos = _pos(sold_shares=4.0, sell_proceeds=2.6, exits=exits)
    pnl = position_pnl(pos, 0.4, 0.6)
    assert (pnl.shares, pnl.other_shares) == (4.0, 0.0)
    assert pnl.holdings_source == "recorded"


def test_redeemed_position_uses_recorded_payout():
    pos = _pos(redeem_tx="0xr", redeem_payout=10.0, status="resolved")
    pnl = position_pnl(pos, 1.0, 0.0, balances=(0.0, 0.0))
    assert (pnl.value, pnl.realized, pnl.pnl) == (0.0, 10.0, 6.5)


def test_redeemed_before_payouts_were_recorded_values_shares_at_resolution():
    # Chain shows 0 after the redeem; the recorded 10 YES at the resolved
    # price 1.0 stand in for the unrecorded payout.
    pos = _pos(redeem_tx="0xr", status="resolved")
    pnl = position_pnl(pos, 1.0, 0.0, balances=(0.0, 0.0))
    assert pnl.holdings_source == "recorded"
    assert pnl.value == 10.0
    assert pnl.pnl == 6.5


def test_lost_position_is_worth_nothing():
    pnl = position_pnl(_pos(status="lost"), 0.0, 1.0)
    assert (pnl.value, pnl.pnl) == (0.0, -3.5)


class TestBalanceReader:
    def _manager(self, rpc="https://rpc", configured=True):
        manager = create_autospec(WalletManager, instance=True)
        manager.is_configured = configured
        manager.rpc_url = rpc
        manager.deposit_wallet = "0xdeposit"
        manager.address = "0xsigner"
        held = {"111": 10.0, "222": 2.0}
        manager.token_balance.side_effect = lambda owner, token, protocol: held[token]
        return manager

    def test_reads_both_sides_from_the_deposit_wallet(self):
        manager = self._manager()
        # bought 10, sold 8 of the other side: 10 YES + 2 NO recorded
        assert BalanceReader(manager)(_pos(protocol="v2", sold_shares=8.0)) == (10.0, 2.0)
        assert manager.token_balance.call_args.args == ("0xdeposit", "222", "v2")

    def test_legacy_positions_read_the_signing_wallet(self):
        manager = self._manager()
        BalanceReader(manager)(_pos(holder="eoa"))
        assert manager.token_balance.call_args.args[0] == "0xsigner"

    def test_no_rpc_means_recorded_holdings(self):
        assert BalanceReader(self._manager(rpc=""))(_pos()) is None

    def test_read_errors_fall_back(self):
        manager = self._manager()
        manager.token_balance.side_effect = RuntimeError("rpc down")
        assert BalanceReader(manager)(_pos()) is None

    def test_payout_reads_resolution_on_chain(self):
        manager = self._manager()
        manager.web3.return_value = _w3(_ctf(1, [0, 1]))
        pos = _pos(condition_id="0x" + "ab" * 32)
        assert BalanceReader(manager).payout(pos) == (0.0, 1.0)

    def test_payout_none_without_rpc_or_on_errors(self):
        assert BalanceReader(self._manager(rpc="")).payout(_pos()) is None
        manager = self._manager()
        manager.web3.side_effect = RuntimeError("rpc down")
        assert BalanceReader(manager).payout(_pos(condition_id="0xab")) is None


def test_redeem_records_the_payout(tmp_path):
    storage = PositionStorage(tmp_path / "p.json")
    storage.add(
        PositionEntry(
            position_id="abcd1234",
            market_id="1",
            question="q",
            position="YES",
            token_id="111",
            entry_time="t",
            entry_amount=10,
            entry_price=0.37,
            split_tx="0xs",
            condition_id="0xcond",
            holder="deposit",
        )
    )
    client = create_autospec(SecureClient, instance=True)
    client.redeem_positions.return_value.wait.return_value = MagicMock(transaction_hash="0xr")
    _redeem(client, Claim(storage.load_all()[0], resolved=True, payout=10.0), storage)
    saved = storage.load_all()[0]
    assert saved["redeem_tx"] == "0xr"
    assert saved["redeem_payout"] == 10.0
    assert saved["status"] == "resolved"


# ── resolved markets: valued at payout (Polymarket auto-redeems) ─────────


def test_auto_redeemed_position_is_worth_its_payout():
    # Kept both sides (--skip-sell): 10 YES + 10 NO for $10. NO won and
    # Polymarket's auto-redeem emptied the wallet: P&L is 0, not -$10.
    pos = _pos(sold_shares=0.0, sell_proceeds=0.0)
    pnl = position_pnl(pos, 0.5, 0.5, balances=(0.0, 0.0), payout=(0.0, 1.0))
    assert (pnl.value, pnl.pnl) == (10.0, 0.0)
    assert pnl.holdings_source == "resolved"


def test_resolved_loser_ignores_the_last_price():
    pnl = position_pnl(_pos(), 0.4, 0.6, balances=(10.0, 0.0), payout=(0.0, 1.0))
    assert pnl.value == 0.0


def test_redeemed_by_polyclaw_is_not_counted_twice():
    pos = _pos(redeem_tx="0xr", redeem_payout=10.0, status="resolved")
    pnl = position_pnl(pos, 1.0, 0.0, balances=(0.0, 0.0), payout=(1.0, 0.0))
    assert (pnl.value, pnl.realized) == (0.0, 10.0)


def _ctf(denominator: int, numerators: list[int], balance=0) -> MagicMock:
    """`balance`: one amount for every token, or {token_id: amount}."""
    ctf = MagicMock()
    ctf.functions.payoutDenominator.return_value.call.return_value = denominator
    ctf.functions.payoutNumerators.side_effect = lambda cid, i: MagicMock(
        call=MagicMock(return_value=numerators[i])
    )
    held = balance if isinstance(balance, dict) else None
    ctf.functions.balanceOf.side_effect = lambda owner, tid: MagicMock(
        call=MagicMock(return_value=held.get(tid, 0) if held is not None else balance)
    )
    return ctf


def _w3(contract: MagicMock) -> MagicMock:
    w3 = MagicMock()
    w3.eth.contract.return_value = contract
    return w3


def test_assess_detects_auto_redeem():
    pos = _pos(sold_shares=0.0, sell_proceeds=0.0, condition_id="0x" + "ab" * 32)
    claim = assess(pos, _w3(_ctf(1, [0, 1])), "0x" + "11" * 20)
    assert claim.resolved and claim.auto
    assert claim.payout == 10.0


def test_assess_winner_paid_out_loser_left_behind():
    # Live 2026-11-23: kept 1 YES + 1 NO; NO won. Auto-redeem paid the NO and
    # left the worthless YES in the wallet. That's $1 paid, not a loss.
    pos = _pos(
        entry_amount=1.0, sold_shares=0.0, sell_proceeds=0.0, condition_id="0x" + "ab" * 32
    )
    claim = assess(pos, _w3(_ctf(1, [0, 1], balance={111: 1_000_000})), "0x" + "11" * 20)
    assert claim.resolved and claim.auto
    assert claim.payout == 1.0


def test_assess_held_tokens_are_not_auto():
    pos = _pos(condition_id="0x" + "ab" * 32)
    claim = assess(pos, _w3(_ctf(1, [1, 0], balance=10_000_000)), "0x" + "11" * 20)
    assert claim.resolved and not claim.auto
    assert claim.payout == 10.0


def test_auto_redeem_is_recorded_without_a_transaction(tmp_path):
    storage = PositionStorage(tmp_path / "p.json")
    storage.add(
        PositionEntry(
            position_id="abcd1234",
            market_id="1",
            question="q",
            position="YES",
            token_id="111",
            entry_time="t",
            entry_amount=10,
            entry_price=0.37,
            split_tx="0xs",
            condition_id="0xcond",
            holder="deposit",
        )
    )
    client = create_autospec(SecureClient, instance=True)
    claim = Claim(storage.load_all()[0], resolved=True, payout=10.0, auto=True)
    _redeem(client, claim, storage)
    client.redeem_positions.assert_not_called()
    saved = storage.load_all()[0]
    assert saved["redeem_payout"] == 10.0
    assert saved["redeem_tx"] == "auto-redeem"
    assert saved["status"] == "resolved"


def test_two_positions_on_one_market_each_get_their_own_shares():
    # A and B each recorded 10 YES; the wallet holds 20; YES won.
    pos = _pos(condition_id="0x" + "ab" * 32)  # 10 YES recorded, NO sold
    claim = assess(pos, _w3(_ctf(1, [1, 0], balance={111: 20_000_000})), "0x" + "11" * 20)
    assert claim.payout == 10.0  # not the wallet's 20


def test_one_redeem_tx_per_market_per_run(tmp_path):
    storage = PositionStorage(tmp_path / "p.json")
    for pid in ("aaaa0000", "bbbb0000"):
        storage.add(
            PositionEntry(
                position_id=pid,
                market_id="1",
                question="q",
                position="YES",
                token_id="111",
                entry_time="t",
                entry_amount=10,
                entry_price=0.37,
                split_tx="0xs",
                condition_id="0xcond",
                holder="deposit",
            )
        )
    client = create_autospec(SecureClient, instance=True)
    client.redeem_positions.return_value.wait.return_value = MagicMock(transaction_hash="0xr")
    done: dict[str, str] = {}
    for p in storage.load_all():
        _redeem(client, Claim(p, resolved=True, payout=10.0), storage, done)
    client.redeem_positions.assert_called_once()
    saved = storage.load_all()
    assert [p["redeem_payout"] for p in saved] == [10.0, 10.0]
    assert [p["redeem_tx"] for p in saved] == ["0xr", "0xr"]


def test_legacy_redeem_is_valued_at_the_payout():
    # Redeemed before payouts were recorded: the recorded shares are worth
    # the on-chain payout, not Gamma's last price.
    pos = _pos(redeem_tx="0xr", status="resolved")
    pnl = position_pnl(pos, 0.4, 0.6, balances=(0.0, 0.0), payout=(1.0, 0.0))
    assert pnl.value == 10.0
    assert pnl.holdings_source == "resolved"


def test_assess_reads_both_balances_at_one_block():
    # Auto-redeem landing between two `latest` reads would mix two states.
    ctf = _ctf(1, [0, 1])
    reads = []
    ctf.functions.balanceOf.side_effect = lambda owner, tid: MagicMock(
        call=lambda **kw: reads.append(kw) or 0
    )
    w3 = _w3(ctf)
    w3.eth.block_number = 123
    assess(_pos(sold_shares=0.0, condition_id="0x" + "ab" * 32), w3, "0x" + "11" * 20)
    assert len(reads) == 2
    assert all(kw == {"block_identifier": 123} for kw in reads)


# ── shared balances: positions on the same token split the wallet ────────


import pytest  # noqa: E402

from lib.pnl import ContestedShares, allocate_shared, shared_holdings  # noqa: E402


class TestAllocateShared:
    def test_enough_balance_gives_each_its_claim(self):
        assert allocate_shared(20.0, [10.0, 10.0]) == [10.0, 10.0]

    def test_extra_shares_stay_unassigned(self):
        assert allocate_shared(30.0, [10.0, 10.0]) == [10.0, 10.0]

    def test_short_balance_scales_everyone_down(self):
        assert allocate_shared(10.0, [10.0, 30.0]) == [2.5, 7.5]

    def test_no_claims(self):
        assert allocate_shared(5.0, [0.0, 0.0]) == [0.0, 0.0]


def _wallet(balances: dict):
    return lambda token: balances.get(token, 0.0)


def test_two_yes_buys_on_one_market_split_the_balance():
    a = _pos(position_id="a")  # 10 YES, NO side sold
    b = _pos(position_id="b")
    assert shared_holdings(a, [a, b], _wallet({"111": 20.0})) == (10.0, 0.0)


def test_yes_and_no_buys_dont_take_each_others_tokens():
    # A bought YES (sold its NO); B bought NO (sold its YES). The wallet's
    # 10 NO belong to B: A has no NO left to merge.
    a = _pos(position_id="a")
    b = _pos(position_id="b", position="NO", token_id="222", unwanted_token_id="111")
    wallet = _wallet({"111": 10.0, "222": 10.0})
    assert shared_holdings(a, [a, b], wallet) == (10.0, 0.0)
    assert shared_holdings(b, [a, b], wallet) == (10.0, 0.0)


def test_single_position_is_capped_at_its_recorded_shares():
    a = _pos(position_id="a", sold_shares=8.0)  # 10 YES + 2 NO recorded
    assert shared_holdings(a, [a], _wallet({"111": 15.0, "222": 5.0})) == (10.0, 2.0)


def test_closed_positions_dont_claim():
    a = _pos(position_id="a")
    old = _pos(position_id="old", status="closed")
    assert shared_holdings(a, [a, old], _wallet({"111": 10.0})) == (10.0, 0.0)


def test_closed_position_holds_nothing_of_the_wallet():
    old = _pos(position_id="old", status="closed",
               exits=[{"sold_shares": 10.0, "merged_shares": 0.0, "proceeds": 4.0}])
    a = _pos(position_id="a")
    assert shared_holdings(old, [a], _wallet({"111": 10.0})) == (0.0, 0.0)


def test_balance_reader_splits_between_open_positions():
    manager = create_autospec(WalletManager, instance=True)
    manager.is_configured, manager.rpc_url = True, "https://rpc"
    manager.deposit_wallet = "0xdeposit"
    manager.token_balance.side_effect = lambda owner, token, protocol: {"111": 20.0}.get(token, 0.0)
    a, b = _pos(position_id="a"), _pos(position_id="b")
    reader = BalanceReader(manager, positions=[a, b])
    assert reader(a) == (10.0, 0.0)
    assert reader(b) == (10.0, 0.0)
    assert manager.token_balance.call_count == 1  # one read per token, cached


# ── uncertain claims: unconfirmed splits, pending sales and merges ───────


def test_unconfirmed_split_gets_only_what_confirmed_positions_dont_hold():
    a = _pos(position_id="a")  # confirmed: 10 YES
    b = _pos(position_id="b", sold_shares=0.0, sell_proceeds=None, pending="split",
             split_tx=None)  # claims 10 YES + 10 NO if its split lands
    not_landed = _wallet({"111": 10.0})
    assert shared_holdings(a, [a, b], not_landed) == (10.0, 0.0)
    assert shared_holdings(b, [a, b], not_landed) == (0.0, 0.0)
    landed = _wallet({"111": 20.0, "222": 10.0})
    assert shared_holdings(b, [a, b], landed) == (10.0, 10.0)


def test_pending_exit_sale_doesnt_take_another_positions_shares():
    # A's delayed exit sold its 10 YES; the record still says sold 0.
    pending = {"sold_shares": 0.0, "merged_shares": 0.0, "proceeds": 0.0, "pending": True,
               "requested_shares": 10.0}
    a = _pos(position_id="a", exits=[pending])
    b = _pos(position_id="b")
    filled = _wallet({"111": 10.0})
    assert shared_holdings(b, [a, b], filled) == (10.0, 0.0)
    assert shared_holdings(a, [a, b], filled) == (0.0, 0.0)
    unfilled = _wallet({"111": 20.0})
    assert shared_holdings(a, [a, b], unfilled) == (10.0, 0.0)
    # A pending record without requested_shares: its whole claim is uncertain
    legacy = {k: v for k, v in pending.items() if k != "requested_shares"}
    a = _pos(position_id="a", exits=[legacy])
    assert shared_holdings(a, [a, b], filled) == (0.0, 0.0)


def test_pending_buy_sale_doesnt_take_another_positions_other_side():
    # A's delayed NO sale at buy time filled; B bought NO and holds 10.
    a = _pos(position_id="a", sold_shares=0.0, sell_proceeds=None, pending="sale")
    b = _pos(position_id="b", position="NO", token_id="222", unwanted_token_id="111")
    wallet = _wallet({"111": 10.0, "222": 10.0})
    assert shared_holdings(a, [a, b], wallet) == (10.0, 0.0)
    assert shared_holdings(b, [a, b], wallet) == (10.0, 0.0)


def test_pending_merge_doesnt_take_another_positions_shares():
    # A's merge of its 10 pairs landed after the relayer poll timed out.
    merge = {"sold_shares": 0.0, "merged_shares": 0.0, "proceeds": 0.0,
             "merge_pending_shares": 10.0, "merge_relayer_id": "r1"}
    a = _pos(position_id="a", sold_shares=0.0, exits=[merge])
    b = _pos(position_id="b")
    wallet = _wallet({"111": 10.0})
    assert shared_holdings(b, [a, b], wallet) == (10.0, 0.0)
    assert shared_holdings(a, [a, b], wallet) == (0.0, 0.0)


def test_two_pending_exit_sales_share_nothing_they_cant_both_cover():
    # A's and B's delayed exit sales each asked for 10 YES; one filled, one
    # was killed. The wallet's 10 YES belong to one of them, but which can't
    # be told, so neither gets any, and `sell` refuses both.
    pending = {"sold_shares": 0.0, "merged_shares": 0.0, "proceeds": 0.0, "pending": True,
               "requested_shares": 10.0}
    a = _pos(position_id="a", exits=[dict(pending)])
    b = _pos(position_id="b", exits=[dict(pending)])
    one_filled = _wallet({"111": 10.0})
    assert shared_holdings(a, [a, b], one_filled) == (0.0, 0.0)
    assert shared_holdings(b, [a, b], one_filled) == (0.0, 0.0)
    for p in (a, b):
        with pytest.raises(ContestedShares, match="positions close"):
            shared_holdings(p, [a, b], one_filled, refuse_contested=True)
    # Neither filled: the wallet covers both claims
    assert shared_holdings(a, [a, b], _wallet({"111": 20.0}), refuse_contested=True) == (10.0, 0.0)


def test_pending_split_cant_take_shares_a_pending_merge_may_still_hold():
    # A: confirmed split, merge of its 10 pairs unconfirmed. B: split
    # unconfirmed. The wallet's 10 YES + 10 NO are A's (merge failed) or
    # B's (merge and split both landed).
    merge = {"sold_shares": 0.0, "merged_shares": 0.0, "proceeds": 0.0,
             "merge_pending_shares": 10.0, "merge_relayer_id": "r1"}
    a = _pos(position_id="a", sold_shares=0.0, exits=[merge])
    b = _pos(position_id="b", sold_shares=0.0, sell_proceeds=None, pending="split",
             split_tx=None)
    wallet = _wallet({"111": 10.0, "222": 10.0})
    assert shared_holdings(b, [a, b], wallet) == (0.0, 0.0)
    with pytest.raises(ContestedShares):
        shared_holdings(b, [a, b], wallet, refuse_contested=True)
    # A position with only confirmed shares is never refused
    c = _pos(position_id="c")
    assert shared_holdings(c, [a, b, c], _wallet({"111": 20.0}), refuse_contested=True) == (
        10.0, 0.0)


def test_non_open_position_holds_nothing_even_with_a_recorded_claim():
    # Closed by `positions close`: it keeps its recorded 10 YES.
    old = _pos(position_id="old", status="closed")
    a = _pos(position_id="a")
    assert shared_holdings(old, [a], _wallet({"111": 10.0})) == (0.0, 0.0)


# ── redeem: a buy's delayed sale that was never reconciled ───────────────


def _pending_sale_pos():
    return _pos(sold_shares=0.0, sell_proceeds=None, pending="sale", clob_order_id="0xo",
                condition_id="0x" + "ab" * 32)


def test_pending_sale_payout_is_unknown_without_the_order():
    # NO won and the wallet has no NO: sold, or unsold and paid by auto-redeem.
    claim = assess(_pending_sale_pos(), _w3(_ctf(1, [0, 1], balance={111: 10_000_000})),
                   "0x" + "11" * 20)
    assert claim.note and "unknown" in claim.note


def test_pending_sale_payout_uses_the_orders_fill():
    w3 = _w3(_ctf(1, [0, 1], balance={111: 10_000_000}))
    sold = assess(_pending_sale_pos(), w3, "0x" + "11" * 20, fills={"0xo": 10.0})
    assert sold.payout == 0.0 and not sold.note
    unsold = assess(_pending_sale_pos(), w3, "0x" + "11" * 20, fills={"0xo": 0.0})
    assert unsold.payout == 10.0 and unsold.auto


def test_pending_sale_losing_other_side_is_known():
    claim = assess(_pending_sale_pos(), _w3(_ctf(1, [1, 0], balance={111: 10_000_000})),
                   "0x" + "11" * 20)
    assert claim.payout == 10.0 and not claim.note


def test_unknown_payout_is_not_recorded(tmp_path):
    storage = PositionStorage(tmp_path / "p.json")
    storage.add(PositionEntry(position_id="abcd1234", market_id="1", question="q",
                              position="YES", token_id="111", entry_time="t", entry_amount=10,
                              entry_price=0.37, split_tx="0xs", condition_id="0xcond",
                              holder="deposit", pending="sale"))
    client = create_autospec(SecureClient, instance=True)
    claim = Claim(storage.load_all()[0], resolved=True, payout=0.0, note="payout unknown")
    assert _redeem(client, claim, storage) is False
    client.redeem_positions.assert_not_called()
    assert storage.load_all()[0]["status"] == "open"


def test_sale_fills_read_settled_orders_only():
    from types import SimpleNamespace as NS

    from redeem import sale_fills

    orders = {"0xa": NS(status="MATCHED", size_matched="10"),
              "0xb": NS(status="DELAYED", size_matched="0")}

    def get_order(order_id):
        if order_id not in orders:
            raise RuntimeError("404")
        return orders[order_id]

    client = NS(get_order=get_order)
    positions = [
        _pos(position_id="a", pending="sale", clob_order_id="0xa"),
        _pos(position_id="b", pending="sale", clob_order_id="0xb"),
        _pos(position_id="c", pending="sale", clob_order_id="0xc"),
        _pos(position_id="d", clob_order_id="0xd"),  # nothing pending
        _pos(position_id="e", exits=[{"pending": True, "order_id": "0xe"},
                                     {"order_id": "0xd"}]),  # a delayed exit sale
    ]
    orders["0xd"] = orders["0xe"] = NS(status="MATCHED", size_matched="4")
    assert sale_fills(client, positions) == {"0xa": 10.0, "0xe": 4.0}


# ── redeem: a delayed exit sale or an unconfirmed merge ──────────────────


def _pending_exit_pos(**exit_fields):
    record = {"sold_shares": 0.0, "merged_shares": 0.0, "proceeds": 0.0, **exit_fields}
    return _pos(condition_id="0x" + "ab" * 32, exits=[record])  # 10 YES recorded


def test_pending_exit_sale_gone_tokens_are_unknown_without_the_order():
    # YES won and the wallet has no YES: sold by the delayed exit, or unsold
    # and paid by auto-redeem.
    pos = _pending_exit_pos(pending=True, requested_shares=10.0, order_id="0xe")
    claim = assess(pos, _w3(_ctf(1, [1, 0], balance={})), "0x" + "11" * 20)
    assert claim.note and "unknown" in claim.note
    assert claim.payout == 0.0


def test_pending_exit_sale_payout_uses_the_orders_fill():
    pos = _pending_exit_pos(pending=True, requested_shares=10.0, order_id="0xe")
    w3 = _w3(_ctf(1, [1, 0], balance={}))
    sold = assess(pos, w3, "0x" + "11" * 20, fills={"0xe": 10.0})
    assert sold.payout == 0.0 and not sold.note
    unsold = assess(pos, w3, "0x" + "11" * 20, fills={"0xe": 0.0})
    assert unsold.payout == 10.0 and unsold.auto and not unsold.note


def test_pending_merge_gone_pairs_are_not_auto_redeem_payout():
    # 10 YES + 10 NO, merge of 10 not confirmed; the wallet holds neither.
    pos = _pending_exit_pos(merge_pending_shares=10.0, merge_relayer_id="r1")
    pos["sold_shares"] = 0.0
    claim = assess(pos, _w3(_ctf(1, [1, 0], balance={})), "0x" + "11" * 20)
    assert claim.note and "unknown" in claim.note
    assert claim.payout == 0.0


def test_pending_exit_sale_doesnt_count_another_positions_tokens_as_held():
    # A's delayed exit sold its 10 YES (the order can't be read); B still
    # holds 10 YES. YES won: the wallet's 10 YES pay B, not A as well.
    a = _pending_exit_pos(pending=True, requested_shares=10.0, order_id="0xe")
    a["position_id"] = "a"
    b = _pos(position_id="b", condition_id="0x" + "ab" * 32)
    w3 = _w3(_ctf(1, [1, 0], balance={111: 10_000_000}))
    claim_a = assess(a, w3, "0x" + "11" * 20, positions=[a, b])
    assert claim_a.note and "unknown" in claim_a.note
    assert claim_a.payout == 0.0
    claim_b = assess(b, w3, "0x" + "11" * 20, positions=[a, b])
    assert claim_b.payout == 10.0 and not claim_b.note


def test_pending_merge_with_tokens_still_held_is_known():
    pos = _pending_exit_pos(merge_pending_shares=10.0, merge_relayer_id="r1")
    pos["sold_shares"] = 0.0
    held = {111: 10_000_000, 222: 10_000_000}
    claim = assess(pos, _w3(_ctf(1, [1, 0], balance=held)), "0x" + "11" * 20)
    assert claim.payout == 10.0 and not claim.note


def test_positions_tags_pending_exits_too():
    from positions import pending_tag

    assert pending_tag(_pos(pending="split")) == "split"
    assert pending_tag(_pos(pending="sale")) == "sale"
    assert pending_tag(_pos(exits=[{"pending": True, "order_id": "0xe"}])) == "sell"
    assert pending_tag(_pos(exits=[{"merge_pending_shares": 10.0}])) == "sell"
    assert pending_tag(_pos(exits=[{"pending": False, "sold_shares": 10.0}])) is None
    # A landed-or-not split and an unconfirmed merge: both are shown
    both = _pos(pending="split", exits=[{"merge_pending_shares": 10.0}])
    assert pending_tag(both) == "split, sell"
