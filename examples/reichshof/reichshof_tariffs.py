"""
Tarif-Zeitreihen für Reichshof-Eckenhagen: statisch, zeitvariabel (Modul 3), dynamisch.

Projektschicht über dem generischen Paket ``grid_fee``. Alles hier ist auch ohne
TOML nutzbar: ``build_tariff_set`` nimmt ein dict mit derselben Struktur wie
``reichshof_2026.toml``.

    python examples/reichshof/reichshof_tariffs.py --energy-price 12.0
    python examples/reichshof/reichshof_tariffs.py --dynamic-energy spot
"""

from __future__ import annotations

import argparse
import json
import math
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from grid_fee import (
    StaticFlatMethod,
    compose_end_price,
    create_method,
    generate_grid_fee_timeseries,
)
from grid_fee.bdew_profiles import build_bdew_weights_for_timestamps, get_bdew_profile
from grid_fee.oeds import OEDSConnector

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "reichshof_2026.toml"
DEFAULT_OUTPUT = HERE / "output"

VARIANTS = ("static", "time_of_use", "dynamic")
_LEVEL_METHODS = ("topn_peak_reference_day", "quantile_daily_budget")
_DYNAMIC_META_KEYS = ("method", "signal", "calibration")
ENERGY_MODES = ("fixed", "spot")
EUR_PER_MWH_TO_CT_PER_KWH = 0.1
_CSV_FORMAT = {"date_format": "%Y-%m-%dT%H:%M:%SZ", "float_format": "%.6f"}


# --------------------------------------------------------------------------- config


def load_config(path: str | Path = DEFAULT_CONFIG) -> dict[str, Any]:
    """Read the TOML config; CSV source paths are resolved relative to the file."""
    path = Path(path)
    with path.open("rb") as handle:
        config = tomllib.load(handle)
    sources = (
        config.get("grid_fee", {}).get("dynamic", {}).get("signal"),
        config.get("dynamic_energy", {}).get("source"),
    )
    for source in sources:
        if source and "path" in source:
            source["path"] = str((path.parent / source["path"]).resolve())
    return config


def build_timeline(
    start: str, end: str, freq: str = "15min", tz: str = "Europe/Berlin"
) -> pd.DataFrame:
    """Regular UTC timestamps covering ``[start, end)`` given in local time."""
    local = pd.date_range(
        pd.Timestamp(start, tz=tz), pd.Timestamp(end, tz=tz), freq=freq, inclusive="left"
    )
    if local.empty:
        raise ValueError("timeline is empty: end must be after start.")
    return pd.DataFrame({"timestamp": local.tz_convert("UTC")})


# ------------------------------------------------------------------ Modul 3 (lokal)


def parse_time_window(text: str) -> tuple[int, int]:
    """``"HH:MM-HH:MM"`` → (start, end) in minutes after local midnight; end exclusive."""
    try:
        start_text, end_text = (part.strip() for part in text.split("-"))
    except ValueError as exc:
        raise ValueError(f"time window must look like 'HH:MM-HH:MM', got {text!r}.") from exc

    def to_minutes(value: str) -> int:
        hours, minutes = value.split(":")
        total = int(hours) * 60 + int(minutes)
        if not 0 <= total <= 24 * 60 or not 0 <= int(minutes) < 60:
            raise ValueError(f"invalid clock time {value!r} in window {text!r}.")
        return total

    start, end = to_minutes(start_text), to_minutes(end_text)
    if start == end:
        raise ValueError(f"time window {text!r} is empty.")
    return start % (24 * 60), end


def _window_mask(minutes: np.ndarray, window: tuple[int, int]) -> np.ndarray:
    start, end = window
    if start < end:
        return (minutes >= start) & (minutes < end)
    return (minutes >= start) | (minutes < end)  # über Mitternacht


@dataclass(frozen=True)
class LocalTimeOfUseMethod:
    """
    Feste NT/ST/HT-Zeitfenster in Ortszeit (Modul 3 § 14a EnWG).

    Erfüllt das ``GridFeeMethod``-Protokoll des Pakets; Ein- und Ausgabe bleiben
    UTC, nur die Fensterzuordnung erfolgt in ``tz``. Ein Zeitschritt gehört zu
    einem Fenster, wenn sein Beginn darin liegt. Monate ohne Periode bekommen ST.
    """

    nt: float
    st: float
    ht: float
    periods: Sequence[Mapping[str, Any]]
    tz: str = "Europe/Berlin"
    name: str = "time_of_use_local"
    uses_input_signal: ClassVar[bool] = False
    _parsed: tuple = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        seen: set[int] = set()
        parsed = []
        for period in self.periods:
            months = [int(m) for m in period.get("months", [])]
            if not months or any(m < 1 or m > 12 for m in months):
                raise ValueError(f"period months must be within 1..12, got {months}.")
            overlap = seen.intersection(months)
            if overlap:
                raise ValueError(f"month(s) {sorted(overlap)} appear in more than one period.")
            seen.update(months)
            low = [parse_time_window(w) for w in period.get("low", [])]
            high = [parse_time_window(w) for w in period.get("high", [])]
            parsed.append((tuple(months), tuple(low), tuple(high)))
        object.__setattr__(self, "_parsed", tuple(parsed))

    @property
    def base_fee(self) -> float:
        """Pauschal-Referenz für den H0-Neutralitätscheck."""
        return float(self.st)

    def compute_details(self, signal: pd.Series, timestamps: pd.Series) -> pd.DataFrame:
        local = pd.to_datetime(timestamps, utc=True).dt.tz_convert(self.tz)
        minutes = (local.dt.hour * 60 + local.dt.minute).to_numpy()
        months = local.dt.month.to_numpy()

        is_low = np.zeros(len(local), dtype=bool)
        is_high = np.zeros(len(local), dtype=bool)
        for period_months, low, high in self._parsed:
            in_period = np.isin(months, period_months)
            for window in low:
                is_low |= in_period & _window_mask(minutes, window)
            for window in high:
                is_high |= in_period & _window_mask(minutes, window)
        if (is_low & is_high).any():
            raise ValueError("NT and HT windows overlap.")

        fee = np.where(is_low, self.nt, np.where(is_high, self.ht, self.st))
        return pd.DataFrame(
            {
                "grid_fee": fee.astype(float),
                "is_low_window": is_low.astype(int),
                "is_high_window": is_high.astype(int),
                "window_flag": np.where(is_low, 1, np.where(is_high, 2, 0)),
            },
            index=signal.index,
        )


# ---------------------------------------------------------------------- dynamisch


def align_to_timeline(
    series: pd.Series, timeline: pd.DataFrame, max_hold: str | None = None
) -> np.ndarray:
    """
    Map a UTC-indexed series onto the timeline.

    ``max_hold=None``: timestamps must match exactly. Otherwise each value holds
    until the next one, at most ``max_hold`` (e.g. hourly day-ahead prices before
    the 15-min market on 01.10.2025 → four quarter hours).
    """
    if series.index.duplicated().any():
        raise ValueError("signal has duplicate timestamps.")
    target = pd.DatetimeIndex(timeline["timestamp"])
    if max_hold is None:
        values = series.reindex(target).to_numpy(dtype=float)
    else:
        position = series.index.searchsorted(target, side="right") - 1
        valid = position >= 0
        values = np.full(len(target), np.nan)
        held = np.full(len(target), np.inf)
        values[valid] = series.to_numpy(dtype=float)[position[valid]]
        held[valid] = (target[valid] - series.index[position[valid]]).total_seconds()
        values[held >= pd.Timedelta(max_hold).total_seconds()] = np.nan
    missing = int(np.isnan(values).sum())
    if missing:
        first = target[np.isnan(values)][0]
        raise ValueError(
            f"signal does not cover the timeline: {missing} timestep(s) missing, first {first}."
        )
    return values


def _load_oeds_day_ahead(signal_config: Mapping[str, Any], timeline: pd.DataFrame) -> np.ndarray:
    max_hold = signal_config.get("max_hold", "1h")
    start, end = timeline["timestamp"].iloc[0], timeline["timestamp"].iloc[-1]
    frame = OEDSConnector(dsn=signal_config.get("dsn")).day_ahead_prices(
        start - pd.Timedelta(max_hold),
        end + pd.Timedelta("1s"),
        country=signal_config.get("country", "DE_LU"),
        table=signal_config.get("table", "entsoe.query_day_ahead_prices"),
    )
    return align_to_timeline(
        frame.set_index("timestamp")["day_ahead_price"], timeline, max_hold
    )


def _load_csv(signal_config: Mapping[str, Any], timeline: pd.DataFrame) -> np.ndarray:
    ts_col = signal_config["timestamp_column"]
    value_col = signal_config["column"]
    frame = pd.read_csv(
        signal_config["path"],
        sep=signal_config.get("sep", ","),
        decimal=signal_config.get("decimal", "."),
        thousands=signal_config.get("thousands"),
        encoding="utf-8-sig",
        usecols=[ts_col, value_col],
    )
    timestamps = pd.to_datetime(frame[ts_col], format=signal_config.get("timestamp_format"))
    if timestamps.dt.tz is None:
        timestamps = timestamps.dt.tz_localize(
            signal_config.get("tz", "UTC"), ambiguous="infer", nonexistent="raise"
        )
    series = pd.Series(
        frame[value_col].astype(float).to_numpy(),
        index=pd.DatetimeIndex(timestamps).tz_convert("UTC"),
    )
    return align_to_timeline(series, timeline, signal_config.get("max_hold"))


_SIGNAL_LOADERS = {"oeds_day_ahead": _load_oeds_day_ahead, "csv": _load_csv}


def load_signal(signal_config: Mapping[str, Any], timeline: pd.DataFrame) -> np.ndarray:
    """Window signal aligned to the timeline; ``type`` picks the source."""
    signal_type = signal_config.get("type", "csv")
    if signal_type not in _SIGNAL_LOADERS:
        raise ValueError(
            f"unknown signal type {signal_type!r}; use one of {sorted(_SIGNAL_LOADERS)}."
        )
    return _SIGNAL_LOADERS[signal_type](signal_config, timeline)


def build_dynamic_method(
    levels: Mapping[str, float], dynamic_config: Mapping[str, Any], base_fee: float | None = None
):
    """Grid-fee method with the Modul-3 levels; window placement comes from the signal."""
    method_name = dynamic_config["method"]
    if method_name not in _LEVEL_METHODS:
        raise ValueError(
            f"dynamic method must be one of {_LEVEL_METHODS} (uses NT/ST/HT levels), "
            f"got {method_name!r}."
        )
    st, nt, ht = float(levels["st"]), float(levels["nt"]), float(levels["ht"])
    params = {k: v for k, v in dynamic_config.items() if k not in _DYNAMIC_META_KEYS}
    return create_method(
        method_name,
        base_fee=st if base_fee is None else base_fee,
        relative_fee_reduction=1.0 - nt / st,
        relative_fee_surcharge=ht / st - 1.0,
        **params,
    )


def _given_series(values, timeline: pd.DataFrame, name: str) -> np.ndarray:
    array = np.asarray(values, dtype=float)
    if array.shape != (len(timeline),) or not np.isfinite(array).all():
        raise ValueError(f"{name} needs one finite value per timeline step.")
    return array


def dynamic_energy_price(
    energy_config: Mapping[str, Any],
    fixed_price: float,
    timeline: pd.DataFrame,
    day_ahead: np.ndarray | None,
) -> tuple[float | np.ndarray, dict[str, Any]]:
    """
    Energy price of the dynamic variant (ct/kWh net) and its metadata.

    ``mode = "fixed"``: ``fixed_price``. ``mode = "spot"``: day-ahead price
    (€/MWh → ct/kWh) plus ``markup`` for procurement costs, sales and margin.
    ``markup = "h0_neutral"`` sets it so that the H25-weighted mean equals
    ``fixed_price``; a number is used as is.
    """
    mode = energy_config.get("mode", "fixed")
    if mode not in ENERGY_MODES:
        raise ValueError(f"unknown dynamic_energy.mode {mode!r}; use one of {ENERGY_MODES}.")
    if mode == "fixed":
        return fixed_price, {"mode": mode}
    if day_ahead is None:
        raise ValueError("dynamic_energy.mode = 'spot' needs day-ahead prices.")
    spot = day_ahead * EUR_PER_MWH_TO_CT_PER_KWH
    markup = energy_config.get("markup", "h0_neutral")
    if markup == "h0_neutral":
        markup = fixed_price - h0_weighted_mean(timeline.assign(spot=spot), "spot")
    elif isinstance(markup, str) or not math.isfinite(float(markup)):
        raise ValueError(f"dynamic_energy.markup must be a number or 'h0_neutral', got {markup!r}.")
    meta = {
        "mode": mode,
        "markup_setting": energy_config.get("markup", "h0_neutral"),
        "markup": float(markup),
    }
    return spot + float(markup), meta


def h0_weighted_mean(result: pd.DataFrame, column: str = "grid_fee") -> float:
    """Mean of ``column`` weighted with the BDEW H25 profile (dynamised)."""
    weights = build_bdew_weights_for_timestamps(
        result["timestamp"], get_bdew_profile(None, sheet_name="H25")
    ).to_numpy(dtype=float)
    return float((weights / weights.sum() * result[column].to_numpy(dtype=float)).sum())


# ------------------------------------------------------------------------- Ablauf


@dataclass
class TariffSet:
    frames: dict[str, pd.DataFrame]
    metadata: dict[str, Any]


def _window_hours_per_day(result: pd.DataFrame, step_hours: float) -> dict[str, float]:
    per_day = result.groupby(result["timestamp"].dt.date)[["is_low_window", "is_high_window"]]
    totals = per_day.sum() * step_hours
    return {
        "low_hours_per_day_median": float(totals["is_low_window"].median()),
        "high_hours_per_day_median": float(totals["is_high_window"].median()),
    }


def build_tariff_set(
    config: Mapping[str, Any],
    *,
    dynamic_signal: Sequence[float] | np.ndarray | None = None,
    day_ahead_prices: Sequence[float] | np.ndarray | None = None,
) -> TariffSet:
    """
    Build the three tariff variants incl. gross price from a config mapping.

    ``dynamic_signal`` (one value per timeline step) replaces the configured
    signal source, e.g. for tests or a signal computed elsewhere.
    ``day_ahead_prices`` (€/MWh, one value per step) replace the price source for
    ``dynamic_energy.mode = "spot"``; without them the window signal is reused
    if it is the OEDS day-ahead price, else ``dynamic_energy.source`` is loaded.
    """
    timeline_cfg = config["timeline"]
    tz = timeline_cfg.get("tz", "Europe/Berlin")
    timeline = build_timeline(
        timeline_cfg["start"], timeline_cfg["end"], timeline_cfg.get("freq", "15min"), tz
    )
    step_hours = pd.Timedelta(timeline_cfg.get("freq", "15min")).total_seconds() / 3600.0

    end_price = dict(config["end_price"])
    energy_price = end_price.get("energy_price")
    if energy_price is None or not math.isfinite(float(energy_price)):
        raise ValueError("end_price.energy_price must be set (fixed energy price, ct/kWh).")

    levels = config["grid_fee"]["levels"]
    st = float(levels["st"])
    for key in ("st", "nt", "ht"):
        if not math.isfinite(float(levels[key])):
            raise ValueError(f"grid_fee.levels.{key} must be set.")

    def run(frame: pd.DataFrame, signal_column: str | None, method) -> pd.DataFrame:
        return generate_grid_fee_timeseries(
            frame,
            signal_column=signal_column,
            method=method,
            flat_fee_reference=st,
            h0_neutrality_tolerance=1e-9,  # kalibrierter Tarif liegt rechnerisch genau auf ST
        )

    results: dict[str, pd.DataFrame] = {}
    variant_meta: dict[str, dict[str, Any]] = {}

    # statisch
    results["static"] = run(timeline, None, StaticFlatMethod(base_fee=st))
    variant_meta["static"] = {"method": "static_flat", "base_fee": st}

    # zeitvariabel (Modul 3)
    tou_cfg = config["grid_fee"]["time_of_use"]
    tou_method = LocalTimeOfUseMethod(
        nt=float(levels["nt"]), st=st, ht=float(levels["ht"]),
        periods=tou_cfg.get("periods", []), tz=tz,
    )
    results["time_of_use"] = run(timeline, None, tou_method)
    variant_meta["time_of_use"] = {"method": tou_method.name, "periods": tou_cfg.get("periods", [])}

    # dynamisch
    dyn_cfg = config["grid_fee"]["dynamic"]
    if dynamic_signal is None:
        signal_values = load_signal(dyn_cfg["signal"], timeline)
        signal_meta = {
            k: v for k, v in dyn_cfg["signal"].items()
            if k in ("type", "country", "table", "path", "column")
        }
    else:
        signal_values = _given_series(dynamic_signal, timeline, "dynamic_signal")
        signal_meta = {"type": "given"}
    signal_frame = timeline.assign(signal=signal_values)
    calibration = dyn_cfg.get("calibration", "none")
    base_fee = st
    if calibration == "h0_neutral":
        uncalibrated = generate_grid_fee_timeseries(
            signal_frame, "signal", build_dynamic_method(levels, dyn_cfg), h0_neutrality_check=False
        )
        # Der H0-Mittelwert ist linear in base_fee.
        base_fee = st * st / h0_weighted_mean(uncalibrated)
    elif calibration != "none":
        raise ValueError(f"unknown calibration {calibration!r}; use 'h0_neutral' or 'none'.")
    dyn_method = build_dynamic_method(levels, dyn_cfg, base_fee=base_fee)
    results["dynamic"] = run(signal_frame, "signal", dyn_method)
    variant_meta["dynamic"] = {
        "method": dyn_cfg["method"],
        "calibration": calibration,
        "base_fee": base_fee,
        "fee_low": base_fee * (1 - dyn_method.relative_fee_reduction),
        "fee_high": base_fee * (1 + dyn_method.relative_fee_surcharge),
        "signal": signal_meta,
    }

    energy_cfg = config.get("dynamic_energy", {})
    day_ahead = None
    if energy_cfg.get("mode", "fixed") == "spot":
        if day_ahead_prices is not None:
            day_ahead = _given_series(day_ahead_prices, timeline, "day_ahead_prices")
        elif (
            "source" not in energy_cfg
            and dynamic_signal is None
            and dyn_cfg["signal"].get("type") == "oeds_day_ahead"
        ):
            day_ahead = signal_values  # Fenstersignal ist schon der Day-Ahead-Preis
        else:
            day_ahead = load_signal(energy_cfg.get("source", {"type": "oeds_day_ahead"}), timeline)
    dynamic_energy, energy_meta = dynamic_energy_price(
        energy_cfg, float(energy_price), timeline, day_ahead
    )
    variant_meta["dynamic"]["energy"] = energy_meta

    frames: dict[str, pd.DataFrame] = {}
    for variant in VARIANTS:
        variant_price = dict(end_price)
        if variant == "dynamic":
            variant_price["energy_price"] = dynamic_energy
        priced = compose_end_price(results[variant], **variant_price)
        frames[variant] = priced
        variant_meta[variant].update(
            {
                "grid_fee_mean": float(priced["grid_fee"].mean()),
                "grid_fee_h0_weighted_mean": h0_weighted_mean(priced),
                "energy_price_mean": float(priced["energy_price"].mean()),
                "energy_price_h0_weighted_mean": h0_weighted_mean(priced, "energy_price"),
                "gross_price_mean": float(priced["gross_price"].mean()),
                "gross_price_h0_weighted_mean": h0_weighted_mean(priced, "gross_price"),
                **_window_hours_per_day(priced, step_hours),
            }
        )

    metadata = {
        "meta": dict(config.get("meta", {})),
        "timeline": dict(timeline_cfg),
        "grid_fee_levels": dict(levels),
        "end_price": json.loads(json.dumps(end_price)),
        "fixed_annual": dict(config.get("fixed_annual", {})),
        "variants": variant_meta,
    }
    return TariffSet(frames=frames, metadata=metadata)


def write_outputs(tariffs: TariffSet, out_dir: str | Path) -> Path:
    """One CSV per variant, a wide ``gross_prices.csv`` and ``metadata.json``."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for variant, frame in tariffs.frames.items():
        frame.to_csv(out_dir / f"{variant}.csv", index=False, **_CSV_FORMAT)
    first = next(iter(tariffs.frames.values()))
    wide = pd.DataFrame({"timestamp": first["timestamp"]})
    for variant, frame in tariffs.frames.items():
        wide[variant] = frame["gross_price"].to_numpy()
    wide.to_csv(out_dir / "gross_prices.csv", index=False, **_CSV_FORMAT)
    (out_dir / "metadata.json").write_text(
        json.dumps(tariffs.metadata, indent=2, ensure_ascii=False, default=str) + "\n",
        encoding="utf-8",
    )
    return out_dir


def main(argv: Sequence[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--config", default=DEFAULT_CONFIG, type=Path)
    parser.add_argument("--out", default=DEFAULT_OUTPUT, type=Path)
    parser.add_argument(
        "--energy-price", type=float, default=None,
        help="überschreibt end_price.energy_price aus der Config (ct/kWh netto)",
    )
    parser.add_argument(
        "--dynamic-energy", choices=ENERGY_MODES, default=None,
        help="überschreibt dynamic_energy.mode: fester Energiepreis oder Börse + Aufschlag",
    )
    args = parser.parse_args(argv)

    config = load_config(args.config)
    if args.energy_price is not None:
        config["end_price"]["energy_price"] = args.energy_price
    if args.dynamic_energy is not None:
        config.setdefault("dynamic_energy", {})["mode"] = args.dynamic_energy
    tariffs = build_tariff_set(config)
    out_dir = write_outputs(tariffs, args.out)

    print(f"Ausgabe: {out_dir}")
    for variant, meta in tariffs.metadata["variants"].items():
        print(
            f"  {variant:12s} Netzentgelt Ø {meta['grid_fee_mean']:.3f} | "
            f"H0-gewichtet {meta['grid_fee_h0_weighted_mean']:.3f} | "
            f"Energie Ø {meta['energy_price_mean']:.2f} | "
            f"Brutto Ø {meta['gross_price_mean']:.2f} ct/kWh | "
            f"NT {meta['low_hours_per_day_median']:.2f} h/Tag, "
            f"HT {meta['high_hours_per_day_median']:.2f} h/Tag"
        )


if __name__ == "__main__":
    main()
