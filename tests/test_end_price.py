import tomllib

import numpy as np
import pandas as pd
import pytest

from grid_fee import StaticFlatMethod, compose_end_price, generate_grid_fee_timeseries


def _result(fee: float = 3.78, periods: int = 4) -> pd.DataFrame:
    frame = pd.DataFrame(
        {"timestamp": pd.date_range("2026-01-01", periods=periods, freq="15min", tz="UTC")}
    )
    return generate_grid_fee_timeseries(
        frame,
        signal_column=None,
        method=StaticFlatMethod(base_fee=fee),
        h0_neutrality_check=False,
    )


def test_compose_end_price_scalar_components():
    out = compose_end_price(
        _result(),
        energy_price=20.0,
        levies={"electricity_tax": 2.05, "concession_fee": 1.32},
        vat_rate=0.19,
    )
    net = 20.0 + 3.78 + 2.05 + 1.32
    assert np.allclose(out["levies_total"], 3.37)
    assert np.allclose(out["net_price"], net)
    assert np.allclose(out["vat"], net * 0.19)
    assert np.allclose(out["gross_price"], net * 1.19)
    assert np.allclose(out["levy_electricity_tax"], 2.05)
    assert np.allclose(out["levy_concession_fee"], 1.32)


def test_compose_end_price_keeps_input_columns_and_does_not_mutate():
    result = _result()
    before = result.copy()
    out = compose_end_price(result, energy_price=20.0)
    pd.testing.assert_frame_equal(result, before)
    assert list(out.columns[: len(result.columns)]) == list(result.columns)


def test_compose_end_price_without_levies_and_vat():
    out = compose_end_price(_result(), energy_price=20.0)
    assert np.allclose(out["levies_total"], 0.0)
    assert np.allclose(out["gross_price"], 23.78)
    assert not any(col.startswith("levy_") for col in out.columns)


def test_compose_end_price_accepts_per_row_energy_price():
    out = compose_end_price(_result(), energy_price=[10.0, 20.0, 30.0, 40.0])
    assert np.allclose(out["net_price"], [13.78, 23.78, 33.78, 43.78])


def test_compose_end_price_rejects_series_with_foreign_index():
    result = _result()
    shifted = pd.Series([1.0, 2.0, 3.0, 4.0], index=result.index + 1)
    with pytest.raises(ValueError, match="same index"):
        compose_end_price(result, energy_price=shifted)


def test_compose_end_price_rejects_wrong_length():
    with pytest.raises(ValueError, match="one value per row"):
        compose_end_price(_result(), energy_price=[1.0, 2.0])


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_compose_end_price_rejects_missing_component(bad):
    with pytest.raises(ValueError, match="finite"):
        compose_end_price(_result(), energy_price=20.0, levies={"kwkg": bad})


@pytest.mark.parametrize("bad", [19, -0.1, float("nan")])
def test_compose_end_price_rejects_invalid_vat(bad):
    with pytest.raises(ValueError):
        compose_end_price(_result(), energy_price=20.0, vat_rate=bad)


def test_compose_end_price_hides_levy_columns_on_request():
    out = compose_end_price(
        _result(), energy_price=20.0, levies={"a": 1.0}, include_levy_columns=False
    )
    assert "levy_a" not in out.columns
    assert np.allclose(out["levies_total"], 1.0)


def test_compose_end_price_refuses_second_application():
    once = compose_end_price(_result(), energy_price=20.0)
    with pytest.raises(ValueError, match="already contains"):
        compose_end_price(once, energy_price=20.0)


def test_compose_end_price_from_toml_table():
    config = tomllib.loads(
        """
        [end_price]
        energy_price = 20.0
        vat_rate = 0.19
        [end_price.levies]
        electricity_tax = 2.05
        concession_fee = 1.32
        """
    )
    out = compose_end_price(_result(), **config["end_price"])
    assert np.allclose(out["gross_price"], (20.0 + 3.78 + 3.37) * 1.19)


def test_compose_end_price_toml_nan_placeholder_fails_early():
    config = tomllib.loads(
        """
        [end_price]
        energy_price = nan
        """
    )
    with pytest.raises(ValueError, match="energy_price"):
        compose_end_price(_result(), **config["end_price"])
