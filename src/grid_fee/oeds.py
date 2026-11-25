"""
Small read-only connector for the Open Energy Data Server (OEDS, NOWUM / FH Aachen).

Optional: needs ``psycopg2`` (``pip install -e ".[oeds]"``). The rest of the
package does not depend on it.

    from grid_fee.oeds import OEDSConnector

    oeds = OEDSConnector()                       # or OEDSConnector.from_dsn(...)
    prices = oeds.day_ahead_prices("2025-01-01", "2026-01-01")
    result = generate_grid_fee_timeseries(prices, "day_ahead_price", method)

The connection string comes from ``dsn`` → environment variable ``OEDS_DSN`` →
the public read-only default.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pandas as pd

DEFAULT_DSN = "postgresql://readonly:readonly@timescale.nowum.fh-aachen.de:5432/opendata"
DSN_ENV_VAR = "OEDS_DSN"

TimestampLike = str | pd.Timestamp


def _psycopg2():
    try:
        import psycopg2
        from psycopg2 import sql
    except ImportError as exc:
        raise ImportError(
            "The OEDS connector needs psycopg2: pip install -e '.[oeds]'."
        ) from exc
    return psycopg2, sql


def _to_utc(value: TimestampLike, tz: str) -> pd.Timestamp:
    """Naive timestamps are read in ``tz`` (local time), aware ones are converted."""
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        ts = ts.tz_localize(tz)
    return ts.tz_convert("UTC")


@dataclass(frozen=True)
class OEDSConnector:
    """Read-only access to OEDS tables; every call opens and closes its own connection."""

    dsn: str | None = None
    connect_timeout: int = 30

    @classmethod
    def from_dsn(cls, dsn: str, **kwargs: Any) -> "OEDSConnector":
        return cls(dsn=dsn, **kwargs)

    @property
    def resolved_dsn(self) -> str:
        return self.dsn or os.environ.get(DSN_ENV_VAR) or DEFAULT_DSN

    def _connect(self):
        psycopg2, _ = _psycopg2()
        conn = psycopg2.connect(self.resolved_dsn, connect_timeout=self.connect_timeout)
        conn.set_session(readonly=True, autocommit=True)
        return conn

    def _fetch(self, query, params: Sequence[Any] = ()) -> pd.DataFrame:
        conn = self._connect()
        try:
            with conn.cursor() as cur:
                cur.execute(query, params)
                columns = [col.name for col in cur.description]
                return pd.DataFrame(cur.fetchall(), columns=columns)
        finally:
            conn.close()

    def check_connection(self) -> bool:
        """True if the server answers; never raises."""
        try:
            return self._fetch("select 1 as ok")["ok"].iat[0] == 1
        except Exception:
            return False

    def query(self, sql_text: str, params: Sequence[Any] = ()) -> pd.DataFrame:
        """Run a read-only SQL query with ``%s`` placeholders."""
        return self._fetch(sql_text, params)

    def list_tables(self, schema: str | None = None) -> pd.DataFrame:
        """Tables (schema, name) visible to the user, optionally filtered by schema."""
        query = (
            "select table_schema, table_name from information_schema.tables "
            "where table_schema not in ('pg_catalog', 'information_schema')"
        )
        params: tuple[Any, ...] = ()
        if schema is not None:
            query += " and table_schema = %s"
            params = (schema,)
        return self._fetch(query + " order by 1, 2", params)

    def time_series(
        self,
        table: str,
        start: TimestampLike,
        end: TimestampLike,
        *,
        filters: dict[str, Any] | None = None,
        time_column: str = "index",
        value_column: str = "value",
        tz: str = "Europe/Berlin",
    ) -> pd.DataFrame:
        """
        Generic time series ``[start, end)`` from ``schema.table``.

        Returns columns ``timestamp`` (UTC) and ``value_column``, sorted and unique.
        Identifiers are quoted; filter values are passed as parameters.
        """
        _, sql = _psycopg2()
        schema, _, name = table.rpartition(".")
        identifier = sql.Identifier(schema, name) if schema else sql.Identifier(name)
        conditions = [
            sql.SQL("{} >= %s").format(sql.Identifier(time_column)),
            sql.SQL("{} < %s").format(sql.Identifier(time_column)),
        ]
        params: list[Any] = [
            _to_utc(start, tz).to_pydatetime(),
            _to_utc(end, tz).to_pydatetime(),
        ]
        for column, value in (filters or {}).items():
            conditions.append(sql.SQL("{} = %s").format(sql.Identifier(column)))
            params.append(value)
        query = sql.SQL("select {t} as timestamp, {v} from {tbl} where {cond} order by {t}").format(
            t=sql.Identifier(time_column),
            v=sql.Identifier(value_column),
            tbl=identifier,
            cond=sql.SQL(" and ").join(conditions),
        )
        frame = self._fetch(query, params)
        frame["timestamp"] = pd.to_datetime(frame["timestamp"], utc=True)
        frame[value_column] = frame[value_column].astype(float)
        if frame["timestamp"].duplicated().any():
            raise ValueError(f"{table} returned duplicate timestamps; add a filter.")
        return frame

    def day_ahead_prices(
        self,
        start: TimestampLike,
        end: TimestampLike,
        *,
        country: str = "DE_LU",
        table: str = "entsoe.query_day_ahead_prices",
        tz: str = "Europe/Berlin",
    ) -> pd.DataFrame:
        """
        ENTSO-E day-ahead prices in €/MWh as ``timestamp`` (UTC) + ``day_ahead_price``.

        Resolution follows the market: hourly until 30.09.2025, 15 min afterwards
        for DE_LU. Naive ``start``/``end`` are read in ``tz``.
        """
        frame = self.time_series(table, start, end, filters={"country": country}, tz=tz)
        if frame.empty:
            raise ValueError(f"no day-ahead prices for {country} in [{start}, {end}).")
        return frame.rename(columns={"value": "day_ahead_price"})
