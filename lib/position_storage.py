"""Position storage - JSON file with atomic writes."""

import json
import shutil
import threading
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Optional

def get_storage_dir() -> Path:
    """Get the storage directory for PolyClaw data."""
    storage_dir = Path.home() / ".openclaw" / "polyclaw"
    storage_dir.mkdir(parents=True, exist_ok=True)
    return storage_dir


POSITIONS_FILE = get_storage_dir() / "positions.json"

# Global lock for thread-safe file operations
_storage_lock = threading.Lock()


class PositionsFileError(ValueError):
    """positions.json can't be read; nothing is written to it until it's fixed."""


@dataclass
class PositionEntry:
    """Position entry stored in JSON file."""

    position_id: str

    # Market info
    market_id: str
    question: str
    position: str  # YES or NO
    token_id: str

    # Entry data
    entry_time: str  # ISO timestamp
    entry_amount: float  # USD spent on split
    entry_price: float  # Price at time of purchase

    # Transaction records (split_tx is None while the split is unconfirmed)
    split_tx: Optional[str]
    clob_order_id: Optional[str] = None
    clob_filled: bool = False

    # Status
    status: str = "open"  # open, closed, resolved
    notes: Optional[str] = None

    # On-chain identifiers needed for redemption after market resolution.
    # Optional for backward compatibility with positions written before this change.
    condition_id: Optional[str] = None
    redeem_tx: Optional[str] = None

    # Which wallet holds the tokens: "deposit" (current) or "eoa" (positions
    # opened by polyclaw <= 0.1.0 on the bare signing wallet; see `recover`).
    holder: str = "eoa"
    unwanted_token_id: Optional[str] = None
    sold_shares: float = 0.0
    # pUSD the unwanted side sold for at buy time (None before polyclaw 0.3.0,
    # or while the sale is pending).
    sell_proceeds: Optional[float] = None
    # pUSD paid out by `redeem` (None before polyclaw 0.3.0).
    redeem_payout: Optional[float] = None
    # Market protocol: "v1" (CTF tokens) or "v2" (Protocol V2 PositionManager).
    protocol: str = "v1"
    # Sells and merges done by `polyclaw sell`, oldest first.
    exits: list = field(default_factory=list)
    # What the buy couldn't confirm: "split" (the relayer accepted it but
    # didn't confirm in time) or "sale" (the exchange delayed the unwanted
    # side's order and its fill wasn't known). None when nothing is pending.
    pending: Optional[str] = None
    # Relayer transaction id of the split, to look it up when it's pending.
    split_relayer_id: Optional[str] = None


class PositionStorage:
    """Manage positions.json file with atomic writes."""

    def __init__(self, path: Path = POSITIONS_FILE):
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)

    @property
    def backup_path(self) -> Path:
        """Copy of the file as it was before the last write."""
        return self.path.with_name(self.path.name + ".bak")

    def load_all(self) -> list[dict]:
        """Load all positions. Raises PositionsFileError if the file is unreadable,
        so a write never replaces positions it couldn't read."""
        if not self.path.exists():
            return []
        try:
            data = json.loads(self.path.read_text())
        except (json.JSONDecodeError, UnicodeDecodeError) as e:
            raise PositionsFileError(
                f"{self.path} is not valid JSON ({e}). polyclaw won't write to it until "
                f"it's fixed; {self.backup_path} holds the copy before the last write."
            ) from e
        if not isinstance(data, list):
            raise PositionsFileError(f"{self.path} should hold a JSON list of positions")
        return data

    def save_all(self, positions: list[dict]) -> None:
        """Atomic write all positions to file, keeping the previous file as .bak."""
        temp = self.path.with_suffix(".tmp")
        temp.write_text(json.dumps(positions, indent=2))
        if self.path.exists():
            shutil.copy2(self.path, self.backup_path)
        temp.replace(self.path)

    def add(self, entry: PositionEntry) -> None:
        """Add new position entry (thread-safe)."""
        with _storage_lock:
            positions = self.load_all()
            positions.append(asdict(entry))
            self.save_all(positions)

    def get(self, position_id: str) -> Optional[dict]:
        """Get position by ID."""
        positions = self.load_all()
        for p in positions:
            if p.get("position_id") == position_id:
                return p
        return None

    def get_open(self) -> list[dict]:
        """Get all open positions."""
        positions = self.load_all()
        return [p for p in positions if p.get("status") == "open"]

    def update_status(self, position_id: str, status: str) -> bool:
        """Update position status (thread-safe)."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    p["status"] = status
                    self.save_all(positions)
                    return True
            return False

    def mark_redeemed(
        self, position_id: str, redeem_tx: str, payout: Optional[float] = None
    ) -> bool:
        """Record a redemption tx hash (and payout) and flip status to resolved."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    p["redeem_tx"] = redeem_tx
                    if payout is not None:
                        p["redeem_payout"] = payout
                    p["status"] = "resolved"
                    self.save_all(positions)
                    return True
            return False

    def record_exit(self, position_id: str, exit_record: dict, close: bool) -> bool:
        """Append a sell/merge record; close the position if it's fully exited."""
        with _storage_lock:
            positions = self.load_all()
            for p in positions:
                if p.get("position_id") == position_id:
                    p.setdefault("exits", []).append(exit_record)
                    if close:
                        p["status"] = "closed"
                    self.save_all(positions)
                    return True
            return False

    def delete(self, position_id: str) -> bool:
        """Delete position by ID (thread-safe)."""
        with _storage_lock:
            positions = self.load_all()
            filtered = [p for p in positions if p.get("position_id") != position_id]
            if len(filtered) < len(positions):
                self.save_all(filtered)
                return True
            return False

    def count(self) -> int:
        """Get total position count."""
        return len(self.load_all())
