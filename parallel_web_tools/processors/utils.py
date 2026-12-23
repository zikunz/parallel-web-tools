"""Shared utilities for processors."""

from typing import Any

import polars as pl


def rows_to_dataframe(rows: list[dict[str, Any]]) -> pl.DataFrame:
    """Create a DataFrame whose column types fit every row.

    Polars reads the types from the first 100 rows by default, but a column can start with more nulls than that.
    """
    try:
        return pl.DataFrame(rows, infer_schema_length=None)
    except pl.exceptions.SchemaError:
        # For example, only some datetimes have a time zone. Then the first 100 rows decide.
        return pl.DataFrame(rows)
