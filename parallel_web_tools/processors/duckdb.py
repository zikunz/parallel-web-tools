"""DuckDB processor for data enrichment."""

import os
from typing import Any

import duckdb
import polars as pl

from parallel_web_tools.core import InputSchema, parse_input_and_output_models, run_tasks
from parallel_web_tools.core.batch import create_task_group
from parallel_web_tools.core.sql_utils import quote_identifier
from parallel_web_tools.processors.utils import rows_to_dataframe


def process_duckdb(
    schema: InputSchema, no_wait: bool = False, previous_interaction_id: str | None = None
) -> dict[str, Any] | None:
    """Process DuckDB table and enrich data."""
    InputModel, OutputModel = parse_input_and_output_models(schema)
    duckdb_file = os.getenv("DUCKDB_FILE")
    if duckdb_file is None:
        raise OSError("Missing DUCKDB_FILE in .env.local")

    source_quoted = quote_identifier(schema.source)
    target_quoted = quote_identifier(schema.target)

    with duckdb.connect(duckdb_file) as con:
        source = con.sql(f"SELECT * from {source_quoted}").pl()
        data = source.to_dicts()

        if no_wait:
            return create_task_group(
                data, InputModel, OutputModel, schema.processor, previous_interaction_id=previous_interaction_id
            )

        output_rows = run_tasks(
            data, InputModel, OutputModel, schema.processor, previous_interaction_id=previous_interaction_id
        )

        # Write output_rows to the target table
        df = rows_to_dataframe(output_rows)
        # Nulls have no type, and large unsigned integers become Int128, which DuckDB cannot read.
        # Take the type of such columns from the source.
        unclear = (pl.Null, pl.Int128)
        df = df.cast({name: dtype for name, dtype in source.schema.items() if df.schema.get(name) in unclear})
        con.sql(f"CREATE OR REPLACE TABLE {target_quoted} AS SELECT * FROM df")

    return None
