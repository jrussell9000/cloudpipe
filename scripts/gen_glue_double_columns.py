#!/usr/bin/env python3
"""Write src/metrics/glue_double_columns.py from the compacted Glue tables.

The compactor builds each Parquet file with pyarrow's type inference, so a
column whose values are all integral on some day is written as INT64. Athena
fails any read of that column, with HIVE_BAD_DATA, when Glue declares it
`double`. The compactor casts those columns back, and this module is where it
learns which ones they are: the Prefect worker has no Glue access, so the
declarations ship with the code.

Run it after changing a `double` column on any `*_compacted` table in
terraform/modules/metrics/main.tf:

    pixi run python scripts/gen_glue_double_columns.py

tests/metrics/test_glue_double_columns.py fails until you do.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
METRICS_TF = ROOT / "terraform/modules/metrics/main.tf"
OUT = ROOT / "src/metrics/glue_double_columns.py"

_TABLE = re.compile(r'^resource "aws_glue_catalog_table" "(\w+)_compacted" \{$', re.MULTILINE)
# A top-level `columns` block, tolerating comment lines before `name`.
_COLUMN = re.compile(
    r'^    columns \{\n(?:\s*#[^\n]*\n)*\s*name\s*=\s*"([^"]+)"\s*\n\s*type\s*=\s*"([^"]+)"',
    re.MULTILINE,
)


def parse(tf: str) -> dict[str, list[str]]:
    """{table: its `double` columns in declaration order}, for each compacted table.

    Keyed by the compactor's table name, which is the Glue name without
    `_compacted`.
    """
    out = {}
    for m in _TABLE.finditer(tf):
        end = tf.find("\n}\n", m.end())
        block = tf[m.end() : end]
        out[m.group(1)] = [name for name, typ in _COLUMN.findall(block) if typ == "double"]
    return dict(sorted(out.items()))


def render(tables: dict[str, list[str]]) -> str:
    lines = [
        '"""Columns each compacted Glue table declares `double`. GENERATED: do not edit.',
        "",
        "Written by scripts/gen_glue_double_columns.py from the `*_compacted` tables in",
        "terraform/modules/metrics/main.tf. compactor.cast_to_declared() casts an",
        "integer-typed column in this set to float64, since Athena cannot read INT64",
        'Parquet as `double`."""',
        "",
        "DOUBLE_COLUMNS: dict[str, frozenset[str]] = {",
    ]
    for table, columns in tables.items():
        if not columns:
            lines.append(f'    "{table}": frozenset(),')
            continue
        lines.append(f'    "{table}": frozenset(')
        lines.append("        {")
        lines.extend(f'            "{c}",' for c in columns)
        lines.append("        }")
        lines.append("    ),")
    lines.append("}")
    return "\n".join(lines) + "\n"


def main() -> int:
    OUT.write_text(render(parse(METRICS_TF.read_text())))
    print(f"wrote {OUT.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
