#!/usr/bin/env python3
"""Build the one-day billed-cost regression fixture from stored production data.

    AWS_PROFILE=... pixi run python scripts/build_billed_cost_fixture.py \\
        --metrics-bucket BUCKET --finops-bucket BUCKET --day 2026-11-08

Writes `tests/metrics/fixtures/billed_cost_day.json.gz`, which
`tests/metrics/test_billed_cost_day.py` replays through the whole engine (openspec
replace-kubecost-with-billed-cost, task 4.8). It holds, for one UTC day:

- every pod the snapshots saw run that day (merged to one sighting each): start,
  end, whether it finished, host, template and `resourcesDuration`;
- every captured instance that held one of those hosts' IPs;
- the day's CUR compute lines for those instances;
- for each pod, the instance its stored `pod_costs` row proved (#1060), if any.

Pods are columns, in start order: `start_delta` is the start's offset from the
previous pod's, `host` and `template` index
into `hosts` and `templates`, and `stored` is the proven instance's rank among the
instances that held the pod's host IP, in launch order.

NOTHING PARTICIPANT-DERIVED IS KEPT. The repository is public, and workflow and pod
names carry subject IDs. Workflows are dropped altogether, not pseudonymised: pods
grouped by workflow would still show per-subject structure (how many functional runs
each anonymous subject had), and neither attribution nor the split reads the
workflow. Private IPs become `10.255.x.y` and instance IDs `i-0000000000000001`…,
each consistently, so attribution (which compares only equality) is unchanged.
Template names are kept: they are the pipeline's own step names. Times are seconds
from the day's start.
"""

from __future__ import annotations

import argparse
import gzip
import io
import json
import sys
from datetime import date, datetime
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src" / "metrics"))

import billed_cost as bc  # noqa: E402

OUT = REPO / "tests" / "metrics" / "fixtures" / "billed_cost_day.json.gz"


def _rel(t: datetime | None, t0: datetime) -> int | None:
    return None if t is None else int(round((t - t0).total_seconds()))


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--metrics-bucket", required=True)
    p.add_argument("--finops-bucket", required=True)
    p.add_argument("--cur-prefix", default="athena")
    p.add_argument("--report-name", default="cloudpipe-cur-report")
    p.add_argument("--day", required=True, type=date.fromisoformat)
    p.add_argument("--region", default=None, help="default: this deployment's region")
    args = p.parse_args()

    import boto3
    import deployment_env  # type: ignore[import-not-found]
    import pyarrow.parquet as pq

    s3 = boto3.client("s3", region_name=args.region or deployment_env.region())
    day = args.day
    t0, _ = bc.day_bounds(day)

    pods = bc.load_snapshot_pods(s3, args.metrics_bucket, day)
    index, _ = bc.load_instances(s3, args.metrics_bucket, day)
    cur = bc.CurReader(
        s3, bc.CurLocation(args.finops_bucket, args.cur_prefix, args.report_name)
    ).day(day)
    bill = bc.bill_day(day, pods, index, cur or {})
    on_day = [pd.pod for pd in bill.pods]

    stored: dict[tuple[str, str], str] = {}
    prefix = f"metrics/compacted/pod_costs/dt={day.isoformat()}/"
    for page in s3.get_paginator("list_objects_v2").paginate(
        Bucket=args.metrics_bucket, Prefix=prefix
    ):
        for o in page.get("Contents", []):
            body = s3.get_object(Bucket=args.metrics_bucket, Key=o["Key"])["Body"].read()
            table = pq.read_table(
                io.BytesIO(body), columns=["workflow_name", "pod", "node_instance_id"]
            )
            for r in table.to_pylist():
                stored[(r["workflow_name"], r["pod"])] = r["node_instance_id"] or ""

    # Pseudonyms, assigned in a stable order.
    on_day.sort(key=lambda q: (q.started_at, q.workflow, q.node_id))
    wf_ids: dict[str, int] = {}
    ips: dict[str, str] = {}

    def ip_alias(ip: str) -> str:
        if ip not in ips:
            n = len(ips) + 1
            ips[ip] = f"10.255.{n // 250}.{n % 250 + 1}"
        return ips[ip]

    host_ips = {bc.host_ip(q.host_node or "") for q in on_day} - {None}
    # Only the holders alive within two days of the day: the rest can never overlap one
    # of its pods, and three months of IP reuse would otherwise multiply the fixture.
    lo, hi = t0 - 2 * bc.DAY, t0 + 3 * bc.DAY
    holders = [
        i
        for ip in sorted(host_ips)
        for i in index.by_ip.get(ip, [])
        if i.launch < hi and (i.until is None or i.until > lo)
    ]
    holders.sort(key=lambda i: (i.launch, i.instance_id))
    inst_ids = {i.instance_id: f"i-{n + 1:017x}" for n, i in enumerate(holders)}
    holder_rank: dict[str, dict[str, int]] = {}
    for i in holders:
        ranks = holder_rank.setdefault(i.private_ip or "", {})
        ranks[i.instance_id] = len(ranks)
    templates: list[str] = sorted({q.template or "" for q in on_day})
    tpl = {t: n for n, t in enumerate(templates)}

    hosts: dict[str, int] = {}
    cols: dict[str, list] = {
        k: []
        for k in (
            "start_delta",
            "duration",
            "finished",
            "host",
            "template",
            "rd_cpu",
            "rd_mem",
            "rd_gpu",
            "stored",
        )
    }
    prev_start = 0
    for q in on_day:
        wf_ids.setdefault(q.workflow, len(wf_ids) + 1)
        ip = bc.host_ip(q.host_node or "")
        host = ip_alias(ip) if ip else (q.host_node or "")
        rd = q.resources_duration
        key = (q.workflow, q.name)
        start = _rel(q.started_at, t0)
        cols["start_delta"].append(start - prev_start)
        prev_start = start
        cols["duration"].append(_rel(q.end, q.started_at))
        cols["finished"].append(1 if q.finished_at else 0)
        cols["host"].append(hosts.setdefault(host, len(hosts)))
        cols["template"].append(tpl[q.template or ""])
        cols["rd_cpu"].append(None if not rd else rd.get("cpu", 0))
        cols["rd_mem"].append(None if not rd else rd.get("memory", 0))
        cols["rd_gpu"].append(None if not rd else rd.get(bc.GPU_KEY, 0))
        # The proven instance, as its rank among the holders of this pod's host IP (in
        # launch order, within the fixture's instances); -1 for a stored row with no
        # proven instance, -2 for one proven outside them; None with no row at all.
        if key in stored:
            ranks = holder_rank.get(ip or "", {})
            cols["stored"].append(ranks.get(stored[key], -2) if stored[key] else -1)
        else:
            cols["stored"].append(None)

    instances = [
        {
            "id": inst_ids[i.instance_id],
            "ip": ip_alias(i.private_ip or ""),
            "launch": _rel(i.launch, t0),
            "end": _rel(i.end, t0),
            "evicted": _rel(i.evicted_at, t0),
            "type": i.instance_type,
            "lifecycle": i.lifecycle,
            "nodepool": i.nodepool,
            "nodegroup": i.nodegroup,
        }
        for i in holders
    ]

    lines = []
    for real, alias in inst_ids.items():
        b = (cur or {}).get(real)
        if b is None:
            continue
        lines.append(
            {
                "id": alias,
                "type": b.instance_type,
                "capacity": b.capacity_type,
                "vcpu": b.vcpu,
                "memory_gib": b.memory_gib,
                "gpus": b.gpus,
                "billed_usd": round(b.billed_usd, 10),
                "ondemand_usd": round(b.ondemand_usd, 10),
                "billed_hours": round(b.billed_hours, 10),
                "hours": sorted(_rel(h, t0) // 3600 for h in b.hours),
            }
        )

    if -2 in cols["stored"]:
        print("warning: a stored instance is not among the IP holders", file=sys.stderr)

    fixture = {
        "day": day.isoformat(),
        "templates": templates,
        "hosts": list(hosts),
        "pods": cols,
        "instances": instances,
        "cur": lines,
    }
    raw = json.dumps(fixture, separators=(",", ":")).encode()
    OUT.write_bytes(gzip.compress(raw, compresslevel=9, mtime=0))
    print(
        f"wrote {OUT.relative_to(REPO)}: {len(on_day)} pods from {len(wf_ids)} workflows, "
        f"{len(instances)} instances, {len(lines)} billed; {len(raw)} bytes raw, "
        f"{OUT.stat().st_size} gzipped"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
