import copy

import numpy as np
import pandas as pd
import pytest

from reichshof_tariffs import (
    DEFAULT_CONFIG,
    LocalTimeOfUseMethod,
    build_tariff_set,
    build_timeline,
    h0_weighted_mean,
    load_config,
    parse_time_window,
    write_outputs,
)

TOU_PERIODS = [{"months": list(range(1, 13)), "low": ["23:45-05:45"], "high": ["17:00-19:30"]}]


def _local_day(day: str) -> pd.DataFrame:
    return build_timeline(f"{day} 00:00", str(pd.Timestamp(day) + pd.Timedelta(days=1)))


def _tou(frame: pd.DataFrame, periods=TOU_PERIODS) -> pd.DataFrame:
    method = LocalTimeOfUseMethod(nt=1.13, st=3.78, ht=6.64, periods=periods)
    details = method.compute_details(pd.Series(0.0, index=frame.index), frame["timestamp"])
    details["local"] = frame["timestamp"].dt.tz_convert("Europe/Berlin").dt.strftime("%H:%M")
    return details.set_index("local")


@pytest.mark.parametrize(
    ("text", "expected"),
    [("17:00-19:30", (1020, 1170)), ("23:45-05:45", (1425, 345)), ("22:00-24:00", (1320, 1440))],
)
def test_parse_time_window(text, expected):
    assert parse_time_window(text) == expected


@pytest.mark.parametrize("text", ["17:00", "17:00-17:00", "25:00-26:00", "10:61-11:00"])
def test_parse_time_window_rejects_invalid(text):
    with pytest.raises(ValueError):
        parse_time_window(text)


def test_time_of_use_matches_rheinnetz_windows_in_local_time():
    fees = _tou(_local_day("2025-07-15"))["grid_fee"]
    assert fees["23:45"] == fees["00:00"] == fees["05:30"] == 1.13
    assert fees["05:45"] == fees["16:45"] == fees["19:30"] == 3.78
    assert fees["17:00"] == fees["19:15"] == 6.64
    assert (fees == 1.13).sum() * 0.25 == 6.0
    assert (fees == 6.64).sum() * 0.25 == 2.5


@pytest.mark.parametrize(("day", "steps"), [("2025-03-30", 92), ("2025-10-26", 100)])
def test_time_of_use_handles_dst_days(day, steps):
    details = _tou(_local_day(day))
    assert len(details) == steps
    assert details["grid_fee"].iloc[0] == 1.13
    assert (details["window_flag"] == 2).sum() == 10


def test_time_of_use_months_without_period_get_st():
    periods = [{"months": [4, 5, 6], "low": ["00:00-06:00"], "high": ["17:00-20:00"]}]
    assert (_tou(_local_day("2025-01-15"), periods)["grid_fee"] == 3.78).all()


def test_time_of_use_rejects_overlapping_windows_and_months():
    with pytest.raises(ValueError, match="overlap"):
        _tou(_local_day("2025-01-15"), [{"months": [1], "low": ["16:00-18:00"], "high": ["17:00-19:00"]}])
    with pytest.raises(ValueError, match="more than one period"):
        LocalTimeOfUseMethod(nt=1, st=2, ht=3, periods=[{"months": [1]}, {"months": [1, 2]}])


@pytest.fixture(scope="module")
def tariff_set():
    config = load_config(DEFAULT_CONFIG)
    config["end_price"]["energy_price"] = 12.0
    return build_tariff_set(config), config


def test_tariff_set_shapes_and_gross_price(tariff_set):
    tariffs, config = tariff_set
    levies = sum(config["end_price"]["levies"].values())
    for variant, frame in tariffs.frames.items():
        assert len(frame) == 35040, variant
        assert not frame["gross_price"].isna().any(), variant
        expected = (12.0 + frame["grid_fee"] + levies) * 1.19
        assert np.allclose(frame["gross_price"], expected), variant


def test_dynamic_is_h0_neutral_and_keeps_window_lengths(tariff_set):
    tariffs, _ = tariff_set
    dynamic = tariffs.frames["dynamic"]
    assert h0_weighted_mean(dynamic) == pytest.approx(3.78, rel=1e-9)
    meta = tariffs.metadata["variants"]["dynamic"]
    assert meta["low_hours_per_day_median"] == 6.0
    assert meta["high_hours_per_day_median"] == 2.5
    assert meta["fee_low"] / meta["base_fee"] == pytest.approx(1.13 / 3.78)
    assert meta["fee_high"] / meta["base_fee"] == pytest.approx(6.64 / 3.78)


def test_rheinnetz_modul3_is_h0_neutral(tariff_set):
    tariffs, _ = tariff_set
    assert tariffs.metadata["variants"]["time_of_use"]["grid_fee_h0_weighted_mean"] >= 3.78


def test_missing_energy_price_fails():
    config = load_config(DEFAULT_CONFIG)
    assert np.isnan(config["end_price"]["energy_price"])
    with pytest.raises(ValueError, match="energy_price"):
        build_tariff_set(config)


def test_signal_must_cover_timeline():
    config = copy.deepcopy(load_config(DEFAULT_CONFIG))
    config["end_price"]["energy_price"] = 12.0
    config["timeline"]["end"] = "2026-01-02 00:00"
    with pytest.raises(ValueError, match="does not cover"):
        build_tariff_set(config)


def test_write_outputs(tariff_set, tmp_path):
    tariffs, _ = tariff_set
    write_outputs(tariffs, tmp_path)
    assert {p.name for p in tmp_path.iterdir()} == {
        "static.csv", "time_of_use.csv", "dynamic.csv", "gross_prices.csv", "metadata.json"
    }
    wide = pd.read_csv(tmp_path / "gross_prices.csv")
    assert list(wide.columns) == ["timestamp", "static", "time_of_use", "dynamic"]
    assert wide["timestamp"].iloc[0] == "2024-12-31T23:00:00Z"
