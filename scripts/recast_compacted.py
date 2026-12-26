#!/usr/bin/env python3
"""Rewrite compacted Parquet files whose `double` columns were written as INT64.

Before compactor.cast_to_declared, a day on which every value of a double
column was integral wrote that column as INT64, and Athena fails every read of
it with HIVE_BAD_DATA. A scan on 2026-12-25 found 58 of 105 `costs_compacted`
files and 28 of 99 `pod_costs_compacted` files like that. The compactor only
revisits the last few `dt`s, so the older files stay broken until rewritten.

Each file is rewritten from its own rows, not re-compacted from raw: the change
is a pure type cast, and it holds for a `dt` whose raw records have since been
flushed.

- Dry run by default: reads only each file's footer and prints what it would
  cast. `--write` applies it.
- Each write is a conditional PutObject on the ETag read, never a delete. A
  file the compactor rewrote in between fails the write instead of being
  overwritten with an old copy; re-run to pick it up.
- Every cast value is checked against the original before the write.
- The metrics bucket is versioned, so every rewritten file's previous version
  survives as a noncurrent version.
- Idempotent: a re-run finds nothing left to cast.

Usage
-----
    pixi run -e ops python scripts/recast_compacted.py --metrics-bucket "$CLOUDPIPE_METRICS_BUCKET"
    pixi run -e ops python scripts/recast_compacted.py --metrics-bucket "$CLOUDPIPE_METRICS_BUCKET" --write
"""

from __future__ import annotations

import argparse
import struct
import sys
from collections import Counter
from pathlib import Path

import boto3
import pyarrow as pa
import pyarrow.parquet as pq

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src" / "metrics"))

from compactor import RAW_PREFIXES, cast_to_declared, write_parquet_to_s3  # noqa: E402
from glue_double_columns import DOUBLE_COLUMNS  # noqa: E402
from prep_test_batch import COMPACTED_PREFIX, list_keys  # noqa: E402


def footer_schema(s3, bucket: str, key: str) -> pa.Schema:
    """A Parquet file's schema from two ranged reads of its tail."""
    tail = s3.get_object(Bucket=bucket, Key=key, Range="bytes=-8")["Body"].read()
    length = struct.unpack("<I", tail[:4])[0]
    footer = s3.get_object(Bucket=bucket, Key=key, Range=f"bytes=-{length + 8}")["Body"].read()
    return pq.read_schema(pa.BufferReader(b"PAR1" + footer))


def int_doubles(schema: pa.Schema, table: str) -> list[str]:
    """The columns Glue declares double that this file stores as integers."""
    doubles = DOUBLE_COLUMNS.get(table, frozenset())
    return [f.name for f in schema if f.name in doubles and pa.types.is_integer(f.type)]


def recast_file(s3, bucket: str, table: str, key: str) -> None:
    """Cast one file in place. Raises if a value would change or the ETag moved."""
    obj = s3.get_object(Bucket=bucket, Key=key)
    original = pq.read_table(pa.BufferReader(obj["Body"].read()))
    cast = cast_to_declared(original, table)
    if int_doubles(cast.schema, table):
        raise RuntimeError(f"{key}: cast left an integer double column")
    for name in original.column_names:
        if cast.column(name).to_pylist() != original.column(name).to_pylist():
            raise RuntimeError(f"{key}: casting {name} would change its values")
    write_parquet_to_s3(s3, cast, bucket, key, if_match=obj["ETag"])


def recast(s3, bucket: str, tables, write: bool) -> int:
    """Plan (and with `write`, apply) every cast. Returns the number of failures."""
    failures = 0
    for table in tables:
        keys = [
            k
            for k in list_keys(s3, bucket, f"{COMPACTED_PREFIX}{table}/")
            if k.endswith(".parquet")
        ]
        bad = {}
        for key in keys:
            cols = int_doubles(footer_schema(s3, bucket, key), table)
            if cols:
                bad[key] = cols
        columns = Counter(c for cols in bad.values() for c in cols)
        print(f"{table}: {len(bad)} of {len(keys)} file(s) to cast {dict(columns)}")
        if not write:
            continue
        for key in sorted(bad):
            try:
                recast_file(s3, bucket, table, key)
            except Exception as exc:  # report and go on; a re-run finishes the rest
                failures += 1
                print(f"  FAILED {key}: {exc}", file=sys.stderr)
    return failures


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    # Required, never defaulted — the same stance as prep_test_batch.py.
    p.add_argument("--metrics-bucket", required=True)
    p.add_argument(
        "--region",
        help="AWS region (default: AWS_REGION, or the active AWS profile's region).",
    )
    p.add_argument(
        "--tables",
        default=",".join(RAW_PREFIXES),
        help="Comma-separated compacted tables (default: all).",
    )
    p.add_argument("--write", action="store_true", help="Apply the plan (default: dry run).")
    args = p.parse_args()

    tables = [t for t in args.tables.split(",") if t]
    unknown = set(tables) - set(RAW_PREFIXES)
    if unknown:
        p.error(f"unknown table(s): {', '.join(sorted(unknown))}")

    s3 = boto3.client("s3", region_name=args.region)
    print(f"{'Applying' if args.write else 'Planning (dry run)'}: s3://{args.metrics_bucket}")
    failures = recast(s3, args.metrics_bucket, tables, args.write)
    if failures:
        print(f"\n{failures} file(s) failed — re-run to finish; it is idempotent.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
