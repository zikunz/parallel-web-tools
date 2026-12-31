"""JSON processor for data enrichment."""

import json
import logging
from datetime import date
from typing import Any

from parallel_web_tools.core import InputSchema, parse_input_and_output_models, run_tasks
from parallel_web_tools.core.batch import create_task_group

logger = logging.getLogger(__name__)


def process_json(
    schema: InputSchema, no_wait: bool = False, previous_interaction_id: str | None = None
) -> dict[str, Any] | None:
    """Process JSON file and enrich data."""
    logger.info("Processing JSON file: %s", schema.source)

    InputModel, OutputModel = parse_input_and_output_models(schema)

    # Read all rows from JSON (expects a JSON array of objects)
    with open(schema.source) as f:
        data = json.load(f)

    # A row can leave out a column, but if no row has it, the name may be misspelled
    rows = [row for row in data if isinstance(row, dict)]
    missing = [column.name for column in schema.source_columns if not any(column.name in row for row in rows)]
    if rows and missing:
        logger.warning("No source row has these columns: %s", missing)

    if no_wait:
        return create_task_group(
            data, InputModel, OutputModel, schema.processor, previous_interaction_id=previous_interaction_id
        )

    # Process all rows in batch
    output_rows = run_tasks(
        data,
        InputModel,
        OutputModel,
        schema.processor,
        previous_interaction_id=previous_interaction_id,
        keep_invalid_input=True,
    )

    # JSON has no type for dates and datetimes
    for row in output_rows:
        row.update({name: value.isoformat() for name, value in row.items() if isinstance(value, date)})

    # Write results to target JSON
    with open(schema.target, "w") as f:
        json.dump(output_rows, f, indent=2)

    return None
