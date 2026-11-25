"""
End-customer price composition on top of a grid-fee time series.

Optional post-processing step after :func:`grid_fee.generate_grid_fee_timeseries`:

    net_price   = energy_price + grid_fee + Σ levies
    vat         = net_price × vat_rate
    gross_price = net_price + vat

The function is unit-agnostic: every component must use the same unit as the
grid-fee column (e.g. all ct/kWh or all €/MWh).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

import numpy as np
import pandas as pd

ComponentValue = float | int | pd.Series | Sequence[float] | np.ndarray

LEVY_COLUMN_PREFIX = "levy_"


def _as_column(value: ComponentValue, result: pd.DataFrame, *, label: str) -> pd.Series:
    """Broadcast a scalar or align a per-timestep series to ``result``'s rows."""
    if isinstance(value, bool):
        raise TypeError(f"{label} must be numeric, not bool.")
    if isinstance(value, (int, float, np.integer, np.floating)):
        column = pd.Series(float(value), index=result.index, dtype=float)
    elif isinstance(value, pd.Series):
        # Index must match exactly; positional reuse of a foreign index could
        # silently shift prices against timestamps.
        if not value.index.equals(result.index):
            raise ValueError(
                f"{label} as pandas Series must have the same index as the result frame."
            )
        column = value.astype(float)
    else:
        values = np.asarray(value, dtype=float)
        if values.ndim != 1 or len(values) != len(result):
            raise ValueError(
                f"{label} must be a scalar or have one value per row "
                f"({len(result)}), got shape {values.shape}."
            )
        column = pd.Series(values, index=result.index, dtype=float)

    if column.isna().any() or not np.isfinite(column.to_numpy()).all():
        raise ValueError(f"{label} must be finite and non-null (missing value in config?).")
    return column


def compose_end_price(
    result: pd.DataFrame,
    *,
    energy_price: ComponentValue,
    levies: Mapping[str, ComponentValue] | None = None,
    vat_rate: float = 0.0,
    fee_column: str = "grid_fee",
    include_levy_columns: bool = True,
) -> pd.DataFrame:
    """
    Add energy price, levies and VAT to a grid-fee result and return a new frame.

    Parameters
    ----------
    result:
        Output of ``generate_grid_fee_timeseries`` (or any frame with ``fee_column``).
    energy_price:
        Energy (supply) price: a scalar for a fixed price, or one value per row
        (array-like, or a Series with the same index as ``result``).
    levies:
        Named per-kWh levies and taxes, e.g. ``{"electricity_tax": 2.05,
        "concession_fee": 1.32}``. Each value is a scalar or per-row series.
    vat_rate:
        VAT as a fraction (``0.19`` for 19 %), applied to the full net price.
    fee_column:
        Column holding the grid fee.
    include_levy_columns:
        If True, adds one ``levy_<name>`` column per levy in addition to
        ``levies_total``.

    Added columns: ``energy_price``, optionally ``levy_<name>``, ``levies_total``,
    ``net_price``, ``vat``, ``gross_price``. Missing (NaN) components raise
    ``ValueError`` so incomplete configurations fail early.

    Usage with a config mapping (e.g. a TOML table using the same keys)::

        compose_end_price(result, **config["end_price"])
    """
    if fee_column not in result.columns:
        raise ValueError(f"result must include fee column {fee_column!r}.")
    if isinstance(vat_rate, bool) or not isinstance(vat_rate, (int, float)):
        raise TypeError("vat_rate must be a number (fraction, e.g. 0.19).")
    if not math.isfinite(vat_rate) or vat_rate < 0:
        raise ValueError("vat_rate must be a finite fraction >= 0 (e.g. 0.19 for 19 %).")
    if vat_rate >= 1:
        raise ValueError("vat_rate is a fraction: use 0.19 for 19 %, not 19.")

    levies = dict(levies or {})
    for name in levies:
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Levy names must be non-empty strings.")

    fee = _as_column(result[fee_column], result, label=fee_column)
    energy = _as_column(energy_price, result, label="energy_price")
    levy_columns = {
        f"{LEVY_COLUMN_PREFIX}{name}": _as_column(value, result, label=f"levy {name!r}")
        for name, value in levies.items()
    }

    new_columns = ["energy_price", "levies_total", "net_price", "vat", "gross_price"]
    if include_levy_columns:
        new_columns += list(levy_columns)
    clashes = [col for col in new_columns if col in result.columns]
    if clashes:
        raise ValueError(
            "result already contains column(s) "
            f"{', '.join(clashes)}; compose_end_price must run on a grid-fee result once."
        )

    levies_total = (
        pd.concat(levy_columns.values(), axis=1).sum(axis=1)
        if levy_columns
        else pd.Series(0.0, index=result.index, dtype=float)
    )
    net = energy + fee + levies_total
    vat = net * float(vat_rate)

    output = result.copy()
    output["energy_price"] = energy
    if include_levy_columns:
        for column, values in levy_columns.items():
            output[column] = values
    output["levies_total"] = levies_total
    output["net_price"] = net
    output["vat"] = vat
    output["gross_price"] = net + vat
    return output
