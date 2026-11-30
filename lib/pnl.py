"""Position P&L from what was paid, what came back, and what's held now.

  cost      = pUSD split at buy time - what the other side sold for
  realized  = pUSD back from `sell` (sales + merges) and `redeem`
  value     = shares held now x current price, both sides; once the market
              has resolved on-chain, the recorded shares x their payout
              (Polymarket's auto-redeem may already have paid them out)
  P&L       = value + realized - cost

Holdings come from the chain when a balance reader is available and from
the recorded trades otherwise. One wallet holds every position, so two
positions on the same token share its balance: `shared_holdings` splits it,
each position getting at most what it recorded. Shares an unconfirmed
split, a delayed sale or an unconfirmed merge may have changed are served
last, from what the settled records leave; when several positions have such
claims on a token and the leftover can't cover them all, none of them gets
any (whose shares are left can't be told). Positions recorded before
polyclaw 0.3.0 lack the buy's sale proceeds; their cost uses the preview
estimate and is flagged `cost_estimated`.
"""

from dataclasses import dataclass
from typing import Callable, Optional


@dataclass
class PositionPnL:
    shares: float  # your side, held now
    other_shares: float  # the other side, held now (leftover from the buy)
    price: float  # current price of your side
    other_price: float
    cost: float
    cost_estimated: bool
    realized: float
    value: float
    pnl: float
    pnl_pct: float
    holdings_source: str  # "chain" or "recorded"


def recorded_holdings(position: dict) -> tuple[float, float]:
    """(your side, other side) implied by the recorded buy and exits."""
    exits = position.get("exits") or []
    amount = float(position.get("entry_amount") or 0)
    merged = sum(float(e.get("merged_shares") or 0) for e in exits)
    sold = sum(float(e.get("sold_shares") or 0) for e in exits)
    shares = amount - merged - sold
    other = 0.0
    if position.get("unwanted_token_id"):
        other = amount - float(position.get("sold_shares") or 0) - merged
    if position.get("status") == "lost" or position.get("redeem_payout") is not None:
        shares = other = 0.0  # paid out (or worthless); the payout is in `realized`
    return max(shares, 0.0), max(other, 0.0)


def token_claim(position: dict, token_id: str) -> float:
    """Shares of `token_id` the position recorded holding (either side)."""
    mine, other = recorded_holdings(position)
    claim = 0.0
    if position.get("token_id") == token_id:
        claim += mine
    if position.get("unwanted_token_id") == token_id:
        claim += other
    return claim


def uncertain_claim(position: dict, token_id: str) -> float:
    """Part of the position's claim on `token_id` that an unconfirmed outcome
    may already have spent: an unconfirmed split (both sides), the buy's
    delayed sale (other side), a delayed exit sale (your side), or an
    unconfirmed merge (both sides). Nothing reconciles these records, so the
    claim stays recorded but is served only after the settled claims."""
    claim = token_claim(position, token_id)
    if position.get("pending") == "split":
        return claim
    uncertain = 0.0
    if position.get("pending") == "sale" and position.get("unwanted_token_id") == token_id:
        uncertain += claim
    for e in position.get("exits") or []:
        if e.get("pending") and position.get("token_id") == token_id:
            # Records from before requested_shares: the whole claim is uncertain
            uncertain += float(e.get("requested_shares") or claim)
        uncertain += float(e.get("merge_pending_shares") or 0)
    return min(uncertain, claim)


class ContestedShares(ValueError):
    """Unconfirmed outcomes on several positions claim more of a token than
    the wallet has left for them, so it can't be told whose shares remain."""


def allocate_shared(balance: float, claims: list[float]) -> list[float]:
    """Split one token balance between the positions that hold it.

    Each gets at most its recorded claim; if the wallet holds less (sold or
    redeemed outside polyclaw), every claim is scaled down alike. Shares no
    position recorded (bought elsewhere) stay unassigned. Same rule as
    polymarket-alpha-bot's allocate_shared for tracked positions.
    """
    total = sum(claims)
    if total <= 0:
        return [0.0] * len(claims)
    scale = min(1.0, max(balance, 0.0) / total)
    return [c * scale for c in claims]


def _peers(position: dict, positions: list[dict]) -> list[dict]:
    """The other open positions on the same wallet."""
    holder = position.get("holder", "eoa")
    return [
        p
        for p in positions
        if p.get("status") == "open"
        and p.get("holder", "eoa") == holder
        and p.get("position_id") != position.get("position_id")
    ]


def settled_peers(position: dict, positions: list[dict], token_id: str) -> list[dict]:
    """Other open positions on the wallet with settled shares of `token_id`.

    If `position` sells shares of it that an unconfirmed outcome of its own
    may still spend, and that outcome lands after the sale is planned, the
    sale takes these positions' shares.
    """
    return [
        p
        for p in _peers(position, positions)
        if token_claim(p, token_id) - uncertain_claim(p, token_id) > 0
    ]


def shared_holdings(
    position: dict,
    positions: list[dict],
    balance_of: Callable[[str], float],
    *,
    refuse_contested: bool = False,
) -> tuple[float, float]:
    """(your side, other side) of the wallet's balance that belongs to `position`.

    `positions` = the stored positions (only open ones on the same wallet
    count); `balance_of(token_id)` reads the wallet's balance of a token.
    Settled claims are served first, then uncertain ones (`uncertain_claim`)
    from what's left. If several positions have uncertain claims and what's
    left can't cover them all, they get none of it; with `refuse_contested`
    (used by `sell`), raise ContestedShares instead when `position` is one of
    them. A position that isn't open holds nothing.
    """
    if position.get("status") != "open":
        return 0.0, 0.0
    peers = _peers(position, positions)
    out = []
    for token in (position.get("token_id"), position.get("unwanted_token_id")):
        mine = token_claim(position, token) if token else 0.0
        if mine <= 0:
            out.append(0.0)
            continue
        owners = [position, *peers]
        uncertain = [uncertain_claim(p, token) for p in owners]
        settled = [token_claim(p, token) - u for p, u in zip(owners, uncertain)]
        balance = balance_of(token)
        first = allocate_shared(balance, settled)
        left = balance - sum(first)
        claimants = [p for p, u in zip(owners, uncertain) if u > 0]
        if len(claimants) > 1 and left < sum(uncertain) - 1e-9:
            # Which of the unconfirmed outcomes happened decides whose shares
            # these are: count none of them as anyone's.
            if refuse_contested and uncertain[0] > 0 and left >= 0.01:
                others = ", ".join(p.get("position_id", "?")[:8] for p in claimants[1:])
                raise ContestedShares(
                    f"Can't tell whether the wallet's {left:g} shares left of this token "
                    f"belong to this position or to {others}: they have unconfirmed splits, "
                    "sales or merges that claim more than that. Run `polyclaw positions` "
                    "and try again in a minute (a split or merge may still land). If it "
                    "doesn't clear, check the orders on polymarket.com and close the position "
                    "whose shares are gone with `polyclaw positions close <id>`."
                )
            rest = 0.0
        else:
            rest = allocate_shared(left, uncertain)[0]
        out.append(first[0] + rest)
    return out[0], out[1]


def position_pnl(
    position: dict,
    yes_price: float,
    no_price: float,
    balances: Optional[tuple[float, float]] = None,
    payout: Optional[tuple[float, float]] = None,
) -> PositionPnL:
    """P&L for one stored position.

    `balances` = (your side, other side) read from the chain, or None to use
    the recorded trades. Prices are Gamma's outcome prices. `payout` =
    (your side, other side) pUSD per share once the market resolved on-chain
    (see lib/payout.py); it replaces both.
    """
    yes_side = position.get("position") == "YES"
    price, other_price = (yes_price, no_price) if yes_side else (no_price, yes_price)

    amount = float(position.get("entry_amount") or 0)
    proceeds = position.get("sell_proceeds")
    if proceeds is not None:
        cost, estimated = amount - float(proceeds), False
    else:
        cost, estimated = amount * float(position.get("entry_price") or 0), True

    exits = position.get("exits") or []
    realized = sum(
        float(e.get("proceeds") or 0) + float(e.get("merged_shares") or 0) for e in exits
    )
    realized += float(position.get("redeem_payout") or 0)

    # Redeemed before polyclaw 0.3.0 recorded payouts: the chain shows 0, so
    # value the recorded shares at the resolved prices instead.
    legacy_redeem = position.get("redeem_tx") and position.get("redeem_payout") is None
    if payout is not None:
        (shares, other), source = recorded_holdings(position), "resolved"
        price, other_price = payout
    elif balances is not None and not legacy_redeem:
        shares, other, source = balances[0], balances[1], "chain"
    else:
        (shares, other), source = recorded_holdings(position), "recorded"

    value = shares * price + other * other_price
    pnl = value + realized - cost
    return PositionPnL(
        shares=round(shares, 6),
        other_shares=round(other, 6),
        price=price,
        other_price=other_price,
        cost=round(cost, 4),
        cost_estimated=estimated,
        realized=round(realized, 4),
        value=round(value, 4),
        pnl=round(pnl, 4),
        pnl_pct=round(pnl / cost * 100, 2) if cost > 0 else 0.0,
        holdings_source=source,
    )
