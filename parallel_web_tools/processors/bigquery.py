"""BigQuery processor for data enrichment."""

import json
import logging
import os
from typing import Any

from sqlalchemy import String, create_engine, inspect, text
from sqlalchemy.engine.base import Connection

from parallel_web_tools.core import InputSchema, parse_input_and_output_models, run_tasks
from parallel_web_tools.core.batch import create_task_group
from parallel_web_tools.core.sql_utils import validate_table_name
from parallel_web_tools.processors.utils import rows_to_dataframe

logger = logging.getLogger(__name__)


def split_bq_name(fqtn: str) -> tuple[str | None, str | None, str]:
    """Split BigQuery fully qualified table name.

    Accepts:
      table                -> (None, default_dataset?, 'table')   # schema None here
      dataset.table        -> (None, 'dataset', 'table')
      project.dataset.table-> ('project', 'dataset', 'table')

    We only return (project, dataset, table). Use project in engine URL.
    """
    parts = fqtn.split(".")
    if len(parts) == 1:
        return None, None, parts[0]
    if len(parts) == 2:
        return None, parts[0], parts[1]
    if len(parts) == 3:
        return parts[0], parts[1], parts[2]
    raise ValueError(f"Bad BigQuery name: {fqtn}")


def fetch_all(conn: Connection, table: str) -> list[dict[str, Any]]:
    """Fetch all rows from BigQuery table."""
    # Validate table name to prevent SQL injection.
    # BigQuery table names are dotted identifiers (project.dataset.table)
    # which validate_table_name allows.
    validate_table_name(table)
    query = text(f"SELECT * FROM `{table}`")
    rows = conn.execute(query).mappings().all()
    return [dict(row) for row in rows]


def process_bigquery(
    schema: InputSchema, no_wait: bool = False, previous_interaction_id: str | None = None
) -> dict[str, Any] | None:
    """Process BigQuery table and enrich data."""
    InputModel, OutputModel = parse_input_and_output_models(schema)

    ENGINE_URL = f"bigquery://{os.getenv('BIGQUERY_PROJECT')}"
    engine = create_engine(ENGINE_URL)

    with engine.begin() as conn:
        data = fetch_all(conn, schema.source)

    if no_wait:
        return create_task_group(
            data, InputModel, OutputModel, schema.processor, previous_interaction_id=previous_interaction_id
        )

    output_rows = run_tasks(
        data, InputModel, OutputModel, schema.processor, previous_interaction_id=previous_interaction_id
    )

    _project, dataset, table = split_bq_name(schema.target)
    insp = inspect(engine)
    exists = insp.has_table(table_name=table, schema=dataset)

    logger.info(f"Table exists? {exists}")

    # Runs append to the target, so source values have to fit its columns. In a new table those are strings.
    source_only = InputModel.model_fields.keys() - OutputModel.model_fields.keys()
    types: dict[str, Any] = dict.fromkeys(source_only, String())
    if exists:
        columns = insp.get_columns(table, schema=dataset)
        types |= {column["name"]: column["type"] for column in columns if column["name"] in source_only}
    for row in output_rows:
        for name, column_type in types.items():
            if isinstance(column_type, String) and not isinstance(row[name], str | None):
                row[name] = json.dumps(row[name], ensure_ascii=False)

    df = rows_to_dataframe(output_rows)
    df.write_database(
        table_name=schema.target,
        connection=engine,
        engine="sqlalchemy",
        if_table_exists="append",
        engine_options={
            "chunksize": 10_000,  # tune
            "dtype": types,
        },
    )

    return None
