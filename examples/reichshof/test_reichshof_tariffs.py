import os

import numpy as np
import pandas as pd
import pytest

from reichshof_tariffs import (
    DEFAULT_CONFIG,
    LocalTimeOfUseMethod,
    align_to_timeline,
    build_tariff_set,
    build_timeline,
    h0_weighted_mean,
    load_config,
    load_signal,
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


def _synthetic_day_ahead(timeline: pd.DataFrame) -> np.ndarray:
    """Tagesprofil wie am Day-Ahead-Markt: PV-Tal mittags, Spitze am Abend (€/MWh)."""
    local = timeline["timestamp"].dt.tz_convert("Europe/Berlin")
    hour = (local.dt.hour + local.dt.minute / 60).to_numpy()
    day = local.dt.dayofyear.to_numpy()
    return (
        100.0
        - 60.0 * np.exp(-(((hour - 13.0) / 3.0) ** 2))
        + 50.0 * np.exp(-(((hour - 19.5) / 1.5) ** 2))
        + 5.0 * np.sin(day)
    )


@pytest.fixture(scope="module")
def tariff_set():
    config = load_config(DEFAULT_CONFIG)
    tl = config["timeline"]
    signal = _synthetic_day_ahead(build_timeline(tl["start"], tl["end"], tl["freq"], tl["tz"]))
    return build_tariff_set(config, dynamic_signal=signal), config


def test_tariff_set_shapes_and_gross_price(tariff_set):
    tariffs, config = tariff_set
    levies = sum(config["end_price"]["levies"].values())
    for variant, frame in tariffs.frames.items():
        assert len(frame) == 35040, variant
        assert not frame["gross_price"].isna().any(), variant
        expected = (config["end_price"]["energy_price"] + frame["grid_fee"] + levies) * 1.19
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


def test_dynamic_windows_follow_the_signal(tariff_set):
    tariffs, _ = tariff_set
    dynamic = tariffs.frames["dynamic"]
    local_hour = dynamic["timestamp"].dt.tz_convert("Europe/Berlin").dt.hour
    assert local_hour[dynamic["window_flag"] == 1].between(10, 16).all()  # NT um das Mittagstal
    assert local_hour[dynamic["window_flag"] == 2].between(18, 20).all()  # HT um die Abendspitze


def test_energy_price_is_fixed_from_config(tariff_set):
    tariffs, config = tariff_set
    for frame in tariffs.frames.values():
        assert (frame["energy_price"] == config["end_price"]["energy_price"]).all()


def test_missing_energy_price_fails_before_grid_fee_run():
    config = load_config(DEFAULT_CONFIG)
    config["end_price"]["energy_price"] = float("nan")
    with pytest.raises(ValueError, match="energy_price must be set"):
        build_tariff_set(config, dynamic_signal=[])


def test_dynamic_signal_must_match_timeline():
    config = load_config(DEFAULT_CONFIG)
    with pytest.raises(ValueError, match="one finite value per timeline step"):
        build_tariff_set(config, dynamic_signal=[1.0, 2.0])


def test_align_hourly_prices_to_quarter_hours():
    timeline = build_timeline("2025-01-01 00:00", "2025-01-01 02:00")
    prices = pd.Series(
        [10.0, 20.0], index=pd.to_datetime(["2024-12-31 23:00", "2025-01-01 00:00"], utc=True)
    )
    assert list(align_to_timeline(prices, timeline, "1h")) == [10.0] * 4 + [20.0] * 4


def test_align_rejects_gaps_and_inexact_timestamps():
    timeline = build_timeline("2025-01-01 00:00", "2025-01-01 03:00")
    hourly = pd.Series([10.0], index=pd.to_datetime(["2024-12-31 23:00"], utc=True))
    with pytest.raises(ValueError, match="does not cover"):
        align_to_timeline(hourly, timeline, "1h")
    with pytest.raises(ValueError, match="does not cover"):
        align_to_timeline(hourly, timeline)  # ohne max_hold nur exakte Zeitstempel


def test_csv_signal(tmp_path):
    timeline = build_timeline("2025-01-01 00:00", "2025-01-01 01:00")
    path = tmp_path / "signal.csv"
    path.write_text("zeit;wert\n01.01.2025 00:00;1,5\n01.01.2025 00:15;2\n"
                    "01.01.2025 00:30;3\n01.01.2025 00:45;4\n")
    config = {"type": "csv", "path": str(path), "timestamp_column": "zeit", "column": "wert",
              "timestamp_format": "%d.%m.%Y %H:%M", "tz": "Europe/Berlin", "sep": ";",
              "decimal": ","}
    assert list(load_signal(config, timeline)) == [1.5, 2.0, 3.0, 4.0]


def test_unknown_signal_type():
    with pytest.raises(ValueError, match="unknown signal type"):
        load_signal({"type": "smard"}, build_timeline("2025-01-01", "2025-01-02"))


@pytest.mark.skipif(os.environ.get("OEDS_LIVE") != "1", reason="set OEDS_LIVE=1 for the database test")
def test_live_day_ahead_signal_across_market_switch():
    config = load_config(DEFAULT_CONFIG)
    timeline = build_timeline("2025-09-30 00:00", "2025-10-02 00:00")
    values = load_signal(config["grid_fee"]["dynamic"]["signal"], timeline)
    assert len(values) == 192
    assert np.isfinite(values).all()
    assert (values[:96].reshape(-1, 4) == values[:96].reshape(-1, 4)[:, :1]).all()  # Stundenwerte


def test_write_outputs(tariff_set, tmp_path):
    tariffs, _ = tariff_set
    write_outputs(tariffs, tmp_path)
    assert {p.name for p in tmp_path.iterdir()} == {
        "static.csv", "time_of_use.csv", "dynamic.csv", "gross_prices.csv", "metadata.json"
    }
    wide = pd.read_csv(tmp_path / "gross_prices.csv")
    assert list(wide.columns) == ["timestamp", "static", "time_of_use", "dynamic"]
    assert wide["timestamp"].iloc[0] == "2024-12-31T23:00:00Z"


@pytest.fixture(scope="module")
def spot_set():
    config = load_config(DEFAULT_CONFIG)
    config["dynamic_energy"] = {"mode": "spot", "markup": "h0_neutral"}
    tl = config["timeline"]
    prices = _synthetic_day_ahead(build_timeline(tl["start"], tl["end"], tl["freq"], tl["tz"]))
    return build_tariff_set(config, dynamic_signal=prices, day_ahead_prices=prices), config, prices


def test_spot_energy_follows_day_ahead_plus_h0_neutral_markup(spot_set):
    tariffs, config, prices = spot_set
    dynamic = tariffs.frames["dynamic"]
    fixed = config["end_price"]["energy_price"]
    markup = tariffs.metadata["variants"]["dynamic"]["energy"]["markup"]
    assert np.allclose(dynamic["energy_price"], prices / 10 + markup)
    assert h0_weighted_mean(dynamic, "energy_price") == pytest.approx(fixed, rel=1e-9)
    levies = sum(config["end_price"]["levies"].values())
    expected = (dynamic["energy_price"] + dynamic["grid_fee"] + levies) * 1.19
    assert np.allclose(dynamic["gross_price"], expected)


def test_spot_mode_leaves_grid_fee_and_other_variants_unchanged(spot_set, tariff_set):
    spot, config, _ = spot_set
    fixed, _ = tariff_set
    for variant in ("static", "time_of_use", "dynamic"):
        assert np.array_equal(spot.frames[variant]["grid_fee"], fixed.frames[variant]["grid_fee"])
    for variant in ("static", "time_of_use"):
        assert (spot.frames[variant]["energy_price"] == config["end_price"]["energy_price"]).all()


@pytest.mark.filterwarnings("ignore:H0/SLP neutrality violated")  # Modul 3 ist nur übers Jahr neutral
def test_spot_mode_with_numeric_markup():
    config = load_config(DEFAULT_CONFIG)
    config["timeline"].update(start="2025-07-01 00:00", end="2025-07-08 00:00")
    config["dynamic_energy"] = {"mode": "spot", "markup": 2.5}
    tl = config["timeline"]
    prices = _synthetic_day_ahead(build_timeline(tl["start"], tl["end"], tl["freq"], tl["tz"]))
    tariffs = build_tariff_set(config, dynamic_signal=prices, day_ahead_prices=prices)
    assert np.allclose(tariffs.frames["dynamic"]["energy_price"], prices / 10 + 2.5)


@pytest.mark.filterwarnings("ignore:H0/SLP neutrality violated")  # Modul 3 ist nur übers Jahr neutral
def test_spot_mode_loads_csv_source_when_window_signal_is_given(tmp_path):
    config = load_config(DEFAULT_CONFIG)
    config["timeline"].update(start="2025-07-01 00:00", end="2025-07-02 00:00")
    tl = config["timeline"]
    timeline = build_timeline(tl["start"], tl["end"], tl["freq"], tl["tz"])
    prices = _synthetic_day_ahead(timeline)
    path = tmp_path / "da.csv"
    pd.DataFrame({"ts": timeline["timestamp"], "price": prices}).to_csv(path, index=False)
    config["dynamic_energy"] = {
        "mode": "spot", "markup": 0.0,
        "source": {"type": "csv", "path": str(path), "timestamp_column": "ts", "column": "price"},
    }
    tariffs = build_tariff_set(config, dynamic_signal=prices)
    assert np.allclose(tariffs.frames["dynamic"]["energy_price"], prices / 10)


@pytest.mark.filterwarnings("ignore:H0/SLP neutrality violated")  # Modul 3 ist nur übers Jahr neutral
@pytest.mark.parametrize(
    ("energy", "match"),
    [
        ({"mode": "market"}, "unknown dynamic_energy.mode"),
        ({"mode": "spot", "markup": "high"}, "markup must be a number"),
    ],
)
def test_dynamic_energy_rejects_invalid_config(energy, match):
    config = load_config(DEFAULT_CONFIG)
    config["timeline"].update(start="2025-07-01 00:00", end="2025-07-02 00:00")
    config["dynamic_energy"] = energy
    tl = config["timeline"]
    prices = _synthetic_day_ahead(build_timeline(tl["start"], tl["end"], tl["freq"], tl["tz"]))
    with pytest.raises(ValueError, match=match):
        build_tariff_set(config, dynamic_signal=prices, day_ahead_prices=prices)


@pytest.mark.filterwarnings("ignore:H0/SLP neutrality violated")  # Modul 3 ist nur übers Jahr neutral
def test_day_ahead_prices_must_match_timeline():
    config = load_config(DEFAULT_CONFIG)
    config["timeline"].update(start="2025-07-01 00:00", end="2025-07-02 00:00")
    config["dynamic_energy"] = {"mode": "spot"}
    tl = config["timeline"]
    prices = _synthetic_day_ahead(build_timeline(tl["start"], tl["end"], tl["freq"], tl["tz"]))
    with pytest.raises(ValueError, match="day_ahead_prices needs one finite value"):
        build_tariff_set(config, dynamic_signal=prices, day_ahead_prices=[1.0])
