"""Tests for SQLite helpers (init, trades, signals, bot_state)."""

import tempfile
from pathlib import Path

import pytest
import pytest_asyncio

from app.config import get_settings


@pytest_asyncio.fixture
async def isolated_db(monkeypatch: pytest.MonkeyPatch):
    """Temporary DB file; resets global connection and settings cache."""
    import app.database as database

    await database.close_db()
    get_settings.cache_clear()

    with tempfile.TemporaryDirectory() as tmp:
        db_path = Path(tmp) / "test.db"
        monkeypatch.setenv("DATABASE_PATH", str(db_path))
        get_settings.cache_clear()
        await database.init_db()
        try:
            yield database
        finally:
            await database.close_db()
            get_settings.cache_clear()


async def test_init_db_creates_file(isolated_db: object) -> None:
    import app.database as database

    settings = get_settings()
    assert Path(settings.database_path).is_file()


async def test_insert_trade_and_get_trades(isolated_db: object) -> None:
    import app.database as database

    tid = await database.insert_trade(
        "BTC/USDC:USDC",
        "buy",
        0.01,
        "simple_sma",
        "2026-01-01T00:00:00Z",
        entry_price=95000.0,
        is_dry_run=True,
    )
    assert tid > 0
    rows = await database.get_trades(limit=10)
    assert len(rows) == 1
    assert rows[0]["symbol"] == "BTC/USDC:USDC"
    assert rows[0]["side"] == "buy"
    assert rows[0]["size"] == 0.01
    assert rows[0]["strategy"] == "simple_sma"


async def test_get_trades_filters_symbol(isolated_db: object) -> None:
    import app.database as database

    await database.insert_trade(
        "ETH/USDC:USDC",
        "sell",
        1.0,
        "simple_sma",
        "2026-01-01T00:00:00Z",
    )
    await database.insert_trade(
        "BTC/USDC:USDC",
        "buy",
        0.1,
        "simple_sma",
        "2026-01-02T00:00:00Z",
    )
    btc_only = await database.get_trades(limit=10, symbol="BTC/USDC:USDC")
    assert len(btc_only) == 1
    assert btc_only[0]["symbol"] == "BTC/USDC:USDC"


async def test_insert_signal_and_get_signals(isolated_db: object) -> None:
    import app.database as database

    sid = await database.insert_signal(
        "BTC/USDC:USDC",
        "BUY",
        0.8,
        "simple_sma",
        reason="crossover",
        was_executed=False,
        risk_approved=True,
        risk_reason="approved",
    )
    assert sid > 0
    rows = await database.get_signals(limit=5)
    assert len(rows) == 1
    assert rows[0]["signal_type"] == "BUY"
    assert rows[0]["strength"] == 0.8


async def test_get_pnl_summary(isolated_db: object) -> None:
    import app.database as database

    await database.insert_trade(
        "BTC/USDC:USDC",
        "buy",
        0.01,
        "simple_sma",
        "2026-01-01T00:00:00Z",
        pnl=12.5,
    )
    summary = await database.get_pnl_summary()
    assert summary["total_pnl"] == 12.5
    assert summary["trades_count"] == 1


async def test_bot_state_roundtrip(isolated_db: object) -> None:
    import app.database as database

    assert await database.get_bot_state("heartbeat") is None
    await database.set_bot_state("heartbeat", "2026-01-01T12:00:00Z")
    assert await database.get_bot_state("heartbeat") == "2026-01-01T12:00:00Z"


async def test_init_db_idempotent(isolated_db: object) -> None:
    """Second init_db() should not raise and should keep using same connection."""
    import app.database as database

    await database.init_db()
    await database.set_bot_state("k", "v")
    assert await database.get_bot_state("k") == "v"
