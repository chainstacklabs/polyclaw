"""positions.json: an unreadable file fails loudly and is never overwritten."""

import pytest

from lib.position_storage import PositionEntry, PositionsFileError, PositionStorage


def _entry(pid: str) -> PositionEntry:
    return PositionEntry(
        position_id=pid, market_id="1", question="q", position="YES", token_id="111",
        entry_time="2026-11-20T00:00:00+00:00", entry_amount=10, entry_price=0.3,
        split_tx="0xsplit",
    )


def test_corrupt_file_raises_instead_of_reading_empty(tmp_path):
    path = tmp_path / "positions.json"
    path.write_text('[{"position_id": "a"')  # truncated write
    with pytest.raises(PositionsFileError, match="not valid JSON"):
        PositionStorage(path).load_all()


def test_corrupt_file_is_not_overwritten_by_the_next_buy(tmp_path):
    path = tmp_path / "positions.json"
    path.write_text('[{"position_id": "a"')
    with pytest.raises(PositionsFileError):
        PositionStorage(path).add(_entry("b"))
    assert path.read_text() == '[{"position_id": "a"'


def test_each_write_keeps_the_previous_file_as_backup(tmp_path):
    storage = PositionStorage(tmp_path / "positions.json")
    storage.add(_entry("a"))
    assert not storage.backup_path.exists()  # nothing to back up yet
    storage.add(_entry("b"))
    assert storage.backup_path.read_text().count('"position_id"') == 1
    assert len(storage.load_all()) == 2


def test_non_list_file_is_rejected(tmp_path):
    path = tmp_path / "positions.json"
    path.write_text("{}")
    with pytest.raises(PositionsFileError, match="JSON list"):
        PositionStorage(path).load_all()
