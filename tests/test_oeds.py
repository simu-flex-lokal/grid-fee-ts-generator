import os

import pandas as pd
import pytest

from grid_fee.oeds import DEFAULT_DSN, DSN_ENV_VAR, OEDSConnector, _to_utc

LIVE = pytest.mark.skipif(
    os.environ.get("OEDS_LIVE") != "1", reason="set OEDS_LIVE=1 for tests against the OEDS"
)


def test_dsn_resolution_order(monkeypatch):
    monkeypatch.delenv(DSN_ENV_VAR, raising=False)
    assert OEDSConnector().resolved_dsn == DEFAULT_DSN
    monkeypatch.setenv(DSN_ENV_VAR, "postgresql://env")
    assert OEDSConnector().resolved_dsn == "postgresql://env"
    assert OEDSConnector.from_dsn("postgresql://explicit").resolved_dsn == "postgresql://explicit"


def test_naive_timestamps_are_local_time():
    assert _to_utc("2025-07-01", "Europe/Berlin") == pd.Timestamp("2025-06-30 22:00", tz="UTC")
    aware = pd.Timestamp("2025-07-01", tz="UTC")
    assert _to_utc(aware, "Europe/Berlin") == aware


def test_check_connection_is_false_for_unreachable_server():
    connector = OEDSConnector.from_dsn("postgresql://x:y@127.0.0.1:1/none", connect_timeout=2)
    assert connector.check_connection() is False


@LIVE
def test_live_day_ahead_prices_switch_to_quarter_hours():
    prices = OEDSConnector().day_ahead_prices("2025-09-30", "2025-10-02")
    assert list(prices.columns) == ["timestamp", "day_ahead_price"]
    assert prices["timestamp"].iloc[0] == pd.Timestamp("2025-09-29 22:00", tz="UTC")
    assert len(prices) == 24 + 96
    assert prices["timestamp"].is_unique


@LIVE
def test_live_session_is_read_only():
    with pytest.raises(Exception, match="read-only"):
        OEDSConnector().query("create table entsoe.should_not_exist (a int)")
