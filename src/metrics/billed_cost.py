"""billed_cost.py — pod and workflow cost from the bill, with no cost tool in the cluster.

openspec replace-kubecost-with-billed-cost (design D1-D9, spec billed-pod-cost). Three
inputs, all already in the deploying account:

- the CUR: hourly compute lines per EC2 instance, with the billed cost, the public
  on-demand cost, and the instance's vCPU, memory and GPU counts;
- the launch capture (`instance_launches.py`): each instance's private IP, launch,
  end, node pool, and whether a spot eviction ended it;
- the hourly argo-nodes snapshots: each pod node's host node, start and finish,
  Argo `resourcesDuration`, and (since group 3) its resolved labels and pod name.

For each report date (one UTC day):

1. ATTRIBUTE every pod to exactly one instance: of the instances that held the host
   node's IP, the one whose lifetime overlaps the pod's `[started_at, end]` the most.
   Argo's `started_at` is pod creation, so a pod is often created before its node
   launched, which is why "latest launch before started_at" is wrong (D2). A host
   node named for its instance (`i-…`, resource-name hostnames) is taken as is.
   A pod with no overlapping instance is left unattributed with a reason, never
   given to the nearest one.
2. REQUEST-SECONDS: the pod's `resourcesDuration`, scaled to the day by the share of
   its run time that fell on it. A pod with none (killed before its containers
   terminated) gets its template's median rate that day × its overlap with its
   instance, `request_source = "imputed"` (D6).
3. SPLIT each instance-day's bill into CPU/memory/GPU portions by `split_weights`,
   divide each portion by the instance's capacity-seconds (vCPU, GiB, and GPU ×
   time-slice replicas, × billed seconds), and charge each pod its request-seconds.
   What nobody requested is `idle_cost_usd`, shared by request. Σ(cost + idle) over
   an instance-day's pods is its bill (D4).
4. GATE on the bill: a date is complete when every pod-hosting instance has CUR lines
   for every whole hour of its lifetime that day, or ended in a spot eviction inside
   its first hour, which AWS does not bill (D9).

Pure functions throughout. The S3 readers at the bottom are the only I/O, and every
computation can be fed records directly, as the tests do.
"""

from __future__ import annotations

import gzip
import json
import logging
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from itertools import pairwise
from typing import Any

import audit_pairs  # type: ignore[import-not-found]
import instance_launches  # type: ignore[import-not-found]
import split_weights  # type: ignore[import-not-found]
from schemas import CostAllocation, PodCost  # type: ignore[import-not-found]

log = logging.getLogger(__name__)

UTC = timezone.utc
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)

SOURCE = "cur"
SNAPSHOT_PREFIX = "snapshots/argo-nodes/"
GPU_KEY = "nvidia.com/gpu"
# Argo's resourcesDuration counts memory per 100Mi (util/resource/duration.go).
GIB_PER_MEMORY_UNIT = 100 / 1024

# Workflows whose cost is deliberately not recorded. The same rule as
# kubecost_scraper.UNRECORDED_WORKFLOW_PREFIXES (a test keeps them equal until that
# module is retired, task 8.6). Their pods still take part in the split, because they
# held capacity; only their rows are not written.
UNRECORDED_WORKFLOW_PREFIXES = ("confounds-rerun-",)

# Time-slicing replicas per physical GPU, by the device-plugin profile a node pool
# selects (gitops/apps/nvidia-device-plugin/values.yaml; the pool's profile is its
# `nvidia.com/device-plugin.config` label in terraform/modules/karpenter/helm-values).
# A pool not listed uses `default`. tests/metrics/test_billed_cost.py reads both files
# and fails when they move apart. `dense` was 5 until 2026-09-15, before the replay's
# first date (2026-09-27).
TIMESLICE_REPLICAS = {"default": 3, "dense": 4}
NODEPOOL_PROFILE = {"gpu-dense-nodepool": "dense"}

# Attribution outcomes, written to each row's `attribution`.
BY_IP = "ip_overlap"  # max overlap among the instances that held the host IP
BY_NAME = "instance_name"  # the host node is named for its instance
EVICTED_UNBILLED = "evicted_unbilled"  # attributed; AWS did not bill a first-hour eviction
NO_HOST = "no_host_node"  # the snapshot never saw the pod scheduled
BAD_HOST = "unparsed_host_node"  # neither ip-a-b-c-d nor i-…
NO_LAUNCH = "no_launch_record"  # no captured instance ever held the IP
NO_OVERLAP = "no_overlap"  # instances held the IP, none while the pod ran
AMBIGUOUS = "ambiguous"  # two instances overlap it equally (should not happen)
ATTRIBUTED = frozenset({BY_IP, BY_NAME, EVICTED_UNBILLED})

# request_source values.
FROM_ARGO = "resources_duration"
IMPUTED = "imputed"
NO_REQUEST = "none"  # no resourcesDuration and no template peer to impute from

# Bill status of one pod-hosting instance on one day.
BILLED = "billed"
UNBILLED_EVICTION = "unbilled_eviction"
NO_LINES = "no_cur_lines"
MISSING_HOURS = "missing_hours"
NO_LIFETIME = "no_lifetime"  # named host with no launch record: lines, but no lifetime to check
COMPLETE_STATUSES = frozenset({BILLED, UNBILLED_EVICTION, NO_LIFETIME})

# Σ(cost + idle) must equal the bill to this (spec), and two CUR totals closer than
# this are "unchanged" for the re-read rule.
TOLERANCE_USD = 1e-4
ROUND = 9

IP_HOST = re.compile(r"^ip-(\d{1,3})-(\d{1,3})-(\d{1,3})-(\d{1,3})(?:\.|$)")
ID_HOST = re.compile(r"^(i-[0-9a-f]{8,17})(?:\.|$)")


def cost_is_recorded(workflow_name: str) -> bool:
    return not workflow_name.startswith(UNRECORDED_WORKFLOW_PREFIXES)


def ts(value: Any) -> datetime | None:
    """ISO-8601 (with or without Z) -> aware UTC datetime; None for any spelling of absent."""
    if value is None or str(value) in ("", "nan", "None", "<NA>"):
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    d0 = datetime(day.year, day.month, day.day, tzinfo=UTC)
    return d0, d0 + DAY


def overlap_s(a0: datetime, a1: datetime | None, b0: datetime, b1: datetime | None) -> float:
    """Seconds two intervals share; an end of None is open."""
    lo = max(a0, b0)
    if a1 is None and b1 is None:
        return float("inf")
    hi = b1 if a1 is None else a1 if b1 is None else min(a1, b1)
    return max(0.0, (hi - lo).total_seconds())


# ---------------------------------------------------------------------------
# Pod names (Argo GeneratePodName v2) — the key stored pod_costs rows use
# ---------------------------------------------------------------------------

POD_NAME_MAX = 253
POD_HASH_LEN = 10


def fnv32a(text: str) -> int:
    h = 0x811C9DC5
    for b in text.encode():
        h = ((h ^ b) * 0x01000193) & 0xFFFFFFFF
    return h


def pod_name(workflow: str, node_name: str | None, node_id: str, template: str | None) -> str:
    """The pod's name, as the argo-nodes snapshot builds it (a test keeps the two equal).

    Snapshots taken before group 3 carry no node name; `node_id` stands in, which is
    exact for the root-pod case (a root node's ID is the workflow name) and unused
    otherwise, since the suffix comes from the ID.
    """
    name = node_name or node_id or ""
    if workflow and name == workflow:
        return workflow
    prefix = workflow + "-" + template if template else workflow
    limit = POD_NAME_MAX - POD_HASH_LEN - 1
    if len(prefix) > limit:
        prefix = prefix[:limit]
    if node_id.startswith(workflow + "-"):
        suffix = node_id[len(workflow) + 1 :]
        excess = len(prefix) + 1 + len(suffix) - POD_NAME_MAX
        if excess > 0:
            prefix = prefix[: len(prefix) - excess]
        return prefix + "-" + suffix
    return prefix + "-" + str(fnv32a(name))


# ---------------------------------------------------------------------------
# CUR
# ---------------------------------------------------------------------------

# Instance-hour usage types, after the region prefix (`USE2-SpotUsage:c7i.2xlarge`;
# us-east-1 has no prefix). EBS-optimised surcharges and data transfer also carry an
# `i-` resource ID, which is why the usage type, not the ID, decides.
COMPUTE_USAGE = frozenset({"BoxUsage", "SpotUsage", "DedicatedUsage", "HostBoxUsage"})
# Which column is the billed cost, per line type. This account has neither RIs nor
# Savings Plans, but a public deployer may, and their covered lines carry the
# on-demand rate as unblended cost.
COST_COLUMN = {
    "Usage": "line_item_unblended_cost",
    "DiscountedUsage": "reservation_effective_cost",
    "SavingsPlanCoveredUsage": "savings_plan_savings_plan_effective_cost",
}
CUR_COLUMNS = (
    "line_item_line_item_type",
    "line_item_product_code",
    "line_item_usage_type",
    "line_item_resource_id",
    "line_item_usage_start_date",
    "line_item_usage_amount",
    "line_item_unblended_cost",
    "reservation_effective_cost",
    "savings_plan_savings_plan_effective_cost",
    "pricing_public_on_demand_cost",
    "product_instance_type",
    "product_vcpu",
    "product_memory",
    "product_gpu",
)


@dataclass(frozen=True)
class CurLocation:
    """Where the CUR lands: `s3://{bucket}/{prefix}/{report_name}/…` (finops module)."""

    bucket: str
    prefix: str
    report_name: str

    def manifest_key(self, year: int, month: int) -> str:
        start = date(year, month, 1)
        end = date(year + month // 12, month % 12 + 1, 1)
        period = f"{start:%Y%m%d}-{end:%Y%m%d}"
        return f"{self.prefix}/{self.report_name}/{period}/{self.report_name}-Manifest.json"


@dataclass
class BilledInstanceDay:
    """One instance's compute lines on one UTC day."""

    instance_id: str
    instance_type: str = ""
    capacity_type: str = ""  # "spot" | "on-demand"
    vcpu: float = 0.0
    memory_gib: float = 0.0
    gpus: float = 0.0
    billed_usd: float = 0.0
    ondemand_usd: float = 0.0
    billed_hours: float = 0.0
    hours: set[datetime] = field(default_factory=set)  # usage-start of every line

    @property
    def billed_seconds(self) -> float:
        return self.billed_hours * 3600.0


def _number(text: Any) -> float:
    m = re.match(r"^\s*([0-9]*\.?[0-9]+)", str(text or ""))
    return float(m.group(1)) if m else 0.0


def usage_kind(usage_type: str) -> str | None:
    """`USE2-SpotUsage:c7i.2xlarge` -> "SpotUsage"; None for anything not instance-hours."""
    head = (usage_type or "").split(":", 1)[0]
    kind = head.rsplit("-", 1)[-1]
    return kind if kind in COMPUTE_USAGE else None


def parse_cur_rows(rows: Iterable[dict]) -> dict[date, dict[str, BilledInstanceDay]]:
    """{day: {instance_id: BilledInstanceDay}} from CUR rows (dicts of CUR_COLUMNS)."""
    out: dict[date, dict[str, BilledInstanceDay]] = defaultdict(dict)
    for r in rows:
        if r.get("line_item_product_code") != "AmazonEC2":
            continue
        cost_col = COST_COLUMN.get(r.get("line_item_line_item_type") or "")
        kind = usage_kind(r.get("line_item_usage_type") or "")
        rid = r.get("line_item_resource_id") or ""
        if cost_col is None or kind is None or not rid.startswith("i-"):
            continue
        start = ts(r.get("line_item_usage_start_date"))
        if start is None:
            continue
        day = start.date()
        inst = out[day].get(rid)
        if inst is None:
            inst = out[day][rid] = BilledInstanceDay(
                instance_id=rid,
                instance_type=r.get("product_instance_type") or "",
                capacity_type="spot" if kind == "SpotUsage" else "on-demand",
                vcpu=_number(r.get("product_vcpu")),
                memory_gib=_number(r.get("product_memory")),
                gpus=_number(r.get("product_gpu")),
            )
        inst.billed_usd += float(r.get(cost_col) or 0.0)
        inst.ondemand_usd += float(r.get("pricing_public_on_demand_cost") or 0.0)
        inst.billed_hours += float(r.get("line_item_usage_amount") or 0.0)
        inst.hours.add(start)
    return dict(out)


class CurReader:
    """Reads the CUR month by month, straight from its Parquet (no Athena, no pandas).

    The month's manifest names its current report files; the files are rewritten in
    place through the month, so they are read fresh on each run, and kept for the
    life of this reader so a multi-day replay reads each month once.
    """

    def __init__(self, s3, location: CurLocation):
        self.s3 = s3
        self.location = location
        self._months: dict[tuple[int, int], dict[date, dict[str, BilledInstanceDay]] | None] = {}

    def day(self, day: date) -> dict[str, BilledInstanceDay] | None:
        """The day's instances, {} for a day with no compute lines, None if no CUR yet."""
        key = (day.year, day.month)
        if key not in self._months:
            self._months[key] = self._load_month(*key)
        month = self._months[key]
        return None if month is None else month.get(day, {})

    def _load_month(self, year: int, month: int) -> dict[date, dict[str, BilledInstanceDay]] | None:
        import io

        import pyarrow.compute as pc
        import pyarrow.parquet as pq
        from botocore.exceptions import ClientError

        loc = self.location
        try:
            body = self.s3.get_object(Bucket=loc.bucket, Key=loc.manifest_key(year, month))
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") not in {"NoSuchKey", "404"}:
                raise
            log.warning("No CUR manifest for %04d-%02d", year, month)
            return None
        manifest = json.loads(body["Body"].read())
        rows: list[dict] = []
        for key in manifest.get("reportKeys") or []:
            data = self.s3.get_object(Bucket=loc.bucket, Key=key)["Body"].read()
            pf = pq.ParquetFile(io.BytesIO(data))
            present = [c for c in CUR_COLUMNS if c in pf.schema_arrow.names]
            table = pf.read(columns=present)
            mask = pc.and_(
                pc.equal(table["line_item_product_code"], "AmazonEC2"),
                pc.starts_with(table["line_item_resource_id"], "i-"),
            )
            rows.extend(table.filter(mask).to_pylist())
        log.info("CUR %04d-%02d: %d instance line(s)", year, month, len(rows))
        return parse_cur_rows(rows)


# ---------------------------------------------------------------------------
# Instances, from the launch capture
# ---------------------------------------------------------------------------


@dataclass
class Instance:
    instance_id: str
    private_ip: str | None
    launch: datetime
    end: datetime | None  # first TerminateInstances or BidEvictedEvent; None if still up
    evicted_at: datetime | None = None
    instance_type: str = ""
    lifecycle: str = ""
    nodepool: str | None = None
    nodegroup: str | None = None
    # The next launch on the same IP, which bounds `end` when no end event was captured:
    # an IP has one holder at a time.
    next_on_ip: datetime | None = None

    @property
    def until(self) -> datetime | None:
        """The end of the lifetime used for overlap and the hour check."""
        if self.end is None:
            return self.next_on_ip
        if self.next_on_ip is None:
            return self.end
        return min(self.end, self.next_on_ip)

    @property
    def first_hour_eviction(self) -> bool:
        return self.evicted_at is not None and self.evicted_at - self.launch <= HOUR

    def replicas(self) -> int:
        return TIMESLICE_REPLICAS[NODEPOOL_PROFILE.get(self.nodepool or "", "default")]


def build_instances(records: Iterable[dict]) -> dict[str, Instance]:
    """{instance_id: Instance} from capture records (instance_launches.parse_event).

    `RunInstances` is preferred for the launch: it has the private IP, the node pool
    tag and the real `launchTime`. Karpenter's `CreateFleet` names the instance but
    has no IP, so it is used only when no `RunInstances` was captured. The end is the
    first end event at or after the launch.
    """
    launches: dict[str, dict] = {}
    ends: dict[str, list[tuple[datetime, str]]] = defaultdict(list)
    for r in records:
        iid = r.get("instance_id")
        if not iid:
            continue
        if r.get("kind") == "launch":
            prev = launches.get(iid)
            if prev is None or (
                prev.get("event_name") != "RunInstances" and r.get("event_name") == "RunInstances"
            ):
                launches[iid] = r
        elif r.get("kind") == "end":
            t = ts(r.get("event_time"))
            if t is not None:
                ends[iid].append((t, r.get("event_name") or ""))

    out: dict[str, Instance] = {}
    for iid, r in launches.items():
        launch = ts(r.get("launch_time")) or ts(r.get("event_time"))
        if launch is None:
            continue
        after = sorted((t, n) for t, n in ends.get(iid, ()) if t >= launch - timedelta(minutes=1))
        evictions = [t for t, n in after if n == "BidEvictedEvent"]
        out[iid] = Instance(
            instance_id=iid,
            private_ip=r.get("private_ip"),
            launch=launch,
            end=after[0][0] if after else None,
            evicted_at=evictions[0] if evictions else None,
            instance_type=r.get("instance_type") or "",
            lifecycle=r.get("lifecycle") or "",
            nodepool=r.get("nodepool"),
            nodegroup=r.get("nodegroup"),
        )
    return out


class InstanceIndex:
    """Instances by ID and by private IP, each IP's holders in launch order."""

    def __init__(self, instances: dict[str, Instance]):
        self.by_id = instances
        self.by_ip: dict[str, list[Instance]] = defaultdict(list)
        for inst in instances.values():
            if inst.private_ip:
                self.by_ip[inst.private_ip].append(inst)
        for holders in self.by_ip.values():
            holders.sort(key=lambda i: i.launch)
            for prev, nxt in pairwise(holders):
                prev.next_on_ip = nxt.launch


# ---------------------------------------------------------------------------
# Pods, from the argo-nodes snapshots
# ---------------------------------------------------------------------------


@dataclass
class SnapshotPod:
    workflow: str
    node_id: str
    started_at: datetime
    finished_at: datetime | None
    last_seen: datetime
    host_node: str | None
    template: str | None
    template_ref: str | None = None
    subject: str | None = None
    pipeline: str | None = None
    phase: str | None = None
    node_name: str | None = None
    pod_name: str | None = None
    resources_duration: dict | None = None
    labels: dict | None = None
    label_status: str | None = None

    @property
    def key(self) -> tuple[str, str, str]:
        return self.workflow, self.node_id, self.started_at.isoformat()

    @property
    def end(self) -> datetime:
        """The pod's end: its finish, or the last snapshot that saw it still running."""
        return self.finished_at or max(self.last_seen, self.started_at)

    @property
    def template_key(self) -> tuple[str, str]:
        return self.template_ref or "", self.template or ""

    @property
    def name(self) -> str:
        return self.pod_name or pod_name(self.workflow, self.node_name, self.node_id, self.template)

    @property
    def wall_s(self) -> float:
        return (self.end - self.started_at).total_seconds()


def _better(new: SnapshotPod, old: SnapshotPod) -> bool:
    """Which sighting of one pod to keep: a finished one, then the latest."""
    if (new.finished_at is None) != (old.finished_at is None):
        return new.finished_at is not None
    return new.last_seen > old.last_seen


def merge_sightings(snapshot_records: Iterable[dict]) -> list[SnapshotPod]:
    """One SnapshotPod per pod from any number of hourly snapshot workflow records.

    Keyed by (workflow, node_id, started_at), as cost_gaps.load_snapshot_pods is: a
    reused workflow name gives two runs the same node IDs, and `started_at` keeps them
    apart. A pod that never started (no `started_at`) held no node and is dropped.
    """
    pods: dict[tuple[str, str, str], SnapshotPod] = {}
    for rec in snapshot_records:
        seen = ts(rec.get("snapshot_at"))
        workflow = rec.get("workflow") or ""
        for p in rec.get("pods") or []:
            started = ts(p.get("started_at"))
            if started is None or seen is None or not workflow:
                continue
            ref = p.get("template_ref") or {}
            pod = SnapshotPod(
                workflow=workflow,
                node_id=p.get("node_id") or "",
                started_at=started,
                finished_at=ts(p.get("finished_at")),
                last_seen=seen,
                host_node=p.get("host_node"),
                template=p.get("template"),
                template_ref=ref.get("name") if isinstance(ref, dict) else None,
                subject=rec.get("subject"),
                pipeline=rec.get("pipeline"),
                phase=p.get("phase"),
                node_name=p.get("node_name"),
                pod_name=p.get("pod_name"),
                resources_duration=p.get("resources_duration") or None,
                labels=p.get("labels"),
                label_status=p.get("label_status"),
            )
            prev = pods.get(pod.key)
            if prev is None:
                pods[pod.key] = pod
            elif _better(pod, prev):
                pod.last_seen = max(pod.last_seen, prev.last_seen)
                pods[pod.key] = pod
            else:
                prev.last_seen = max(prev.last_seen, pod.last_seen)
    return list(pods.values())


# ---------------------------------------------------------------------------
# Attribution (D2)
# ---------------------------------------------------------------------------


def host_ip(host_node: str) -> str | None:
    m = IP_HOST.match(host_node or "")
    return ".".join(m.groups()) if m else None


def attribute(pod: SnapshotPod, index: InstanceIndex) -> tuple[str | None, str]:
    """(instance_id, reason): the instance that held the pod's host IP longest while it ran.

    A pod whose run has zero length is attributed to the holder whose lifetime
    contains its start.
    """
    host = pod.host_node or ""
    if not host:
        return None, NO_HOST
    named = ID_HOST.match(host)
    if named:
        return named.group(1), BY_NAME
    ip = host_ip(host)
    if ip is None:
        return None, BAD_HOST
    holders = index.by_ip.get(ip)
    if not holders:
        return None, NO_LAUNCH

    start, end = pod.started_at, pod.end
    scored = []
    for inst in holders:
        o = overlap_s(start, end, inst.launch, inst.until)
        contains = inst.launch <= start and (inst.until is None or start < inst.until)
        scored.append((o, contains, inst.instance_id))
    scored.sort(reverse=True)
    best = scored[0]
    if best[0] <= 0 and not best[1]:
        return None, NO_OVERLAP
    if len(scored) > 1 and scored[1][:2] == best[:2]:
        return None, AMBIGUOUS
    return best[2], BY_IP


# ---------------------------------------------------------------------------
# Request-seconds (D4.3, D6)
# ---------------------------------------------------------------------------


@dataclass
class Requested:
    """Request-seconds on one day: core-seconds, GiB-seconds and GPU-slice-seconds."""

    cpu: float = 0.0
    mem_gib: float = 0.0
    gpu: float = 0.0

    def scaled(self, k: float) -> Requested:
        return Requested(self.cpu * k, self.mem_gib * k, self.gpu * k)

    def total(self) -> float:
        return self.cpu + self.mem_gib + self.gpu


def from_resources_duration(rd: dict | None) -> Requested | None:
    """Argo `resourcesDuration` -> whole-life Requested; None when the pod has none."""
    if not rd:
        return None
    return Requested(
        cpu=float(rd.get("cpu") or 0),
        mem_gib=float(rd.get("memory") or 0) * GIB_PER_MEMORY_UNIT,
        gpu=float(rd.get(GPU_KEY) or 0),
    )


def seconds_on_day(pod: SnapshotPod, day: date) -> float:
    d0, d1 = day_bounds(day)
    return overlap_s(pod.started_at, pod.end, d0, d1)


def day_fraction(pod: SnapshotPod, day: date) -> float:
    """The share of the pod's run that fell on `day` (a zero-length run is all on its day)."""
    whole = pod.wall_s
    if whole <= 0:
        d0, d1 = day_bounds(day)
        return 1.0 if d0 <= pod.started_at < d1 else 0.0
    return seconds_on_day(pod, day) / whole


def template_rates(pods: Iterable[SnapshotPod]) -> dict[tuple[str, str], Requested]:
    """Median request rate (request-seconds per wall second) per template, from pods that
    have a `resourcesDuration` and a run longer than zero."""
    samples: dict[tuple[str, str], list[Requested]] = defaultdict(list)
    for p in pods:
        req = from_resources_duration(p.resources_duration)
        if req is not None and p.wall_s > 0:
            samples[p.template_key].append(req.scaled(1.0 / p.wall_s))
    return {
        k: Requested(
            cpu=statistics.median(r.cpu for r in v),
            mem_gib=statistics.median(r.mem_gib for r in v),
            gpu=statistics.median(r.gpu for r in v),
        )
        for k, v in samples.items()
    }


def requested_on_day(
    pod: SnapshotPod,
    day: date,
    instance: Instance | None,
    rates: dict[tuple[str, str], Requested],
) -> tuple[Requested, str]:
    """The pod's request-seconds on `day` and where they came from."""
    req = from_resources_duration(pod.resources_duration)
    if req is not None:
        return req.scaled(day_fraction(pod, day)), FROM_ARGO
    rate = rates.get(pod.template_key)
    if rate is None:
        return Requested(), NO_REQUEST
    d0, d1 = day_bounds(day)
    lo = max(pod.started_at, d0, instance.launch if instance else d0)
    until = instance.until if instance else None
    hi = min(pod.end, d1, until) if until else min(pod.end, d1)
    return rate.scaled(max(0.0, (hi - lo).total_seconds())), IMPUTED


# ---------------------------------------------------------------------------
# Bill completeness (D9)
# ---------------------------------------------------------------------------


def required_hours(instance: Instance, day: date) -> set[datetime]:
    """Every whole clock hour of `day` the instance was up for.

    Edge hours are not required: billing starts when the instance reaches `running`
    and stops at shutdown, seconds to a minute either side of the API calls the
    capture records, so a line for a partial edge hour may legitimately be absent.
    """
    d0, d1 = day_bounds(day)
    lo = max(instance.launch, d0)
    hi = min(instance.until or d1, d1)
    first = lo.replace(minute=0, second=0, microsecond=0)
    if first < lo:
        first += HOUR
    out = set()
    h = first
    while h + HOUR <= hi:
        out.add(h)
        h += HOUR
    return out


def bill_status(instance: Instance | None, billed: BilledInstanceDay | None, day: date) -> str:
    if billed is None:
        if instance is not None and instance.first_hour_eviction:
            return UNBILLED_EVICTION
        return NO_LINES
    if instance is None:
        return NO_LIFETIME
    return BILLED if required_hours(instance, day) <= billed.hours else MISSING_HOURS


# ---------------------------------------------------------------------------
# The split (D4)
# ---------------------------------------------------------------------------


@dataclass
class PodDay:
    """One pod's share of one day."""

    pod: SnapshotPod
    day: date
    instance_id: str | None
    attribution: str
    request_source: str
    req: Requested
    seconds: float  # wall seconds on the day
    cpu_cost: float | None = None
    memory_cost: float | None = None
    gpu_cost: float | None = None
    idle_cost: float | None = None
    bill_complete: bool = False

    @property
    def total_cost(self) -> float | None:
        if self.cpu_cost is None:
            return None
        return (self.cpu_cost or 0.0) + (self.memory_cost or 0.0) + (self.gpu_cost or 0.0)


@dataclass
class InstanceDaySplit:
    instance_id: str
    status: str
    billed_usd: float
    allocated_usd: float  # Σ cost over its pods
    idle_usd: float  # Σ idle over its pods
    oversubscribed: tuple[str, ...] = ()  # components whose requests exceeded capacity


def split_instance_day(
    billed: BilledInstanceDay, pods: list[PodDay], replicas: int
) -> InstanceDaySplit:
    """Charge one instance-day's bill to its pods, cost by request and idle by share.

    Each component's portion is divided by its capacity-seconds. When the pods'
    requests exceed capacity (it can happen at the edges, where a pod's day share is
    by wall time and the instance's last hour is billed by the second) the portion is
    divided by the requests instead, so nothing is charged twice and there is no idle.
    """
    a, b, g = split_weights.weights_for(billed.instance_type, billed.gpus)
    w = {"cpu": a * billed.vcpu, "mem": b * billed.memory_gib, "gpu": g * billed.gpus}
    w_total = sum(w.values())
    if w_total <= 0:
        w, w_total = {"cpu": 1.0, "mem": 0.0, "gpu": 0.0}, 1.0
    portion = {c: billed.billed_usd * w[c] / w_total for c in w}
    secs = billed.billed_seconds
    capacity = {
        "cpu": billed.vcpu * secs,
        "mem": billed.memory_gib * secs,
        "gpu": billed.gpus * replicas * secs,
    }
    reqs = {
        "cpu": [p.req.cpu for p in pods],
        "mem": [p.req.mem_gib for p in pods],
        "gpu": [p.req.gpu for p in pods],
    }

    costs = {c: [0.0] * len(pods) for c in w}
    idle = {c: 0.0 for c in w}
    over = []
    for c in w:
        total_req = sum(reqs[c])
        denom = max(capacity[c], total_req)
        if denom <= 0:
            idle[c] = portion[c]
            continue
        if total_req > capacity[c] * (1 + 1e-9):
            over.append(c)
        costs[c] = [portion[c] * r / denom for r in reqs[c]]
        idle[c] = portion[c] - sum(costs[c])

    # Idle shares: per component by the pod's share of that component's requests; a
    # component nobody requested (the GPU portion of a GPU node running only CPU pods)
    # falls back to each pod's share of all of its cost, then of its wall time.
    cost_sum = [sum(costs[c][i] for c in w) for i in range(len(pods))]
    fallback = _shares(cost_sum) or _shares([p.seconds for p in pods]) or _equal(len(pods))
    idle_by_pod = [0.0] * len(pods)
    for c in w:
        shares = _shares(reqs[c]) or fallback
        for i, s in enumerate(shares):
            idle_by_pod[i] += idle[c] * s

    for i, p in enumerate(pods):
        p.cpu_cost = round(costs["cpu"][i], ROUND)
        p.memory_cost = round(costs["mem"][i], ROUND)
        p.gpu_cost = round(costs["gpu"][i], ROUND)
        p.idle_cost = round(idle_by_pod[i], ROUND)
    return InstanceDaySplit(
        instance_id=billed.instance_id,
        status=BILLED,
        billed_usd=billed.billed_usd,
        allocated_usd=sum(cost_sum),
        idle_usd=sum(idle_by_pod),
        oversubscribed=tuple(over),
    )


def _shares(values: list[float]) -> list[float] | None:
    total = sum(values)
    return [v / total for v in values] if total > 0 else None


def _equal(n: int) -> list[float]:
    return [1.0 / n] * n if n else []


# ---------------------------------------------------------------------------
# One report date
# ---------------------------------------------------------------------------


@dataclass
class DayBill:
    day: date
    pods: list[PodDay]
    instances: dict[str, InstanceDaySplit]
    unhosted_instances: dict[str, float]  # billed instance-days with no workflow pod
    complete: bool
    attribution: Counter = field(default_factory=Counter)

    @property
    def cur_total(self) -> float:
        """The bill of the instances hosting this date's attributed pods."""
        return sum(s.billed_usd for s in self.instances.values())

    @property
    def incomplete(self) -> dict[str, str]:
        return {i: s.status for i, s in self.instances.items() if s.status not in COMPLETE_STATUSES}

    def request_coverage(self) -> float:
        """Share of the day's request-seconds that were attributed to an instance."""
        total = sum(p.req.total() for p in self.pods)
        done = sum(p.req.total() for p in self.pods if p.attribution in ATTRIBUTED)
        return done / total if total > 0 else 1.0


def bill_day(
    day: date,
    pods: Iterable[SnapshotPod],
    index: InstanceIndex,
    cur_day: dict[str, BilledInstanceDay],
) -> DayBill:
    """Attribute, measure and split every pod that ran on `day`."""
    d0, d1 = day_bounds(day)
    on_day = [
        p
        for p in pods
        if p.started_at < d1 and (p.end > d0 or (p.wall_s <= 0 and p.started_at >= d0))
    ]
    rates = template_rates(on_day)

    pod_days: list[PodDay] = []
    for p in on_day:
        iid, reason = attribute(p, index)
        inst = index.by_id.get(iid) if iid else None
        req, source = requested_on_day(p, day, inst, rates)
        pod_days.append(
            PodDay(
                pod=p,
                day=day,
                instance_id=iid,
                attribution=reason,
                request_source=source,
                req=req,
                seconds=seconds_on_day(p, day),
            )
        )

    by_instance: dict[str, list[PodDay]] = defaultdict(list)
    for pd in pod_days:
        if pd.instance_id:
            by_instance[pd.instance_id].append(pd)

    splits: dict[str, InstanceDaySplit] = {}
    for iid, group in by_instance.items():
        inst = index.by_id.get(iid)
        billed = cur_day.get(iid)
        status = bill_status(inst, billed, day)
        if billed is not None:
            replicas = inst.replicas() if inst else TIMESLICE_REPLICAS["default"]
            split = split_instance_day(billed, group, replicas)
            split.status = status
            splits[iid] = split
        else:
            if status == UNBILLED_EVICTION:
                for pd in group:
                    pd.cpu_cost = pd.memory_cost = pd.gpu_cost = pd.idle_cost = 0.0
                    pd.attribution = EVICTED_UNBILLED
            splits[iid] = InstanceDaySplit(iid, status, 0.0, 0.0, 0.0)
        for pd in group:
            pd.bill_complete = status in COMPLETE_STATUSES

    complete = all(s.status in COMPLETE_STATUSES for s in splits.values())
    unhosted = {
        iid: b.billed_usd for iid, b in cur_day.items() if iid not in by_instance and b.billed_usd
    }
    bill = DayBill(
        day=day,
        pods=pod_days,
        instances=splits,
        unhosted_instances=unhosted,
        complete=complete,
        attribution=Counter(pd.attribution for pd in pod_days),
    )
    _log_day(bill)
    return bill


def _log_day(bill: DayBill) -> None:
    unattributed = {r: n for r, n in bill.attribution.items() if r not in ATTRIBUTED}
    log.info(
        "%s: %d pod(s) on %d instance(s), billed $%.2f; attribution %s",
        bill.day,
        len(bill.pods),
        len(bill.instances),
        bill.cur_total,
        dict(sorted(bill.attribution.items())),
    )
    if unattributed:
        lost = sum(p.req.total() for p in bill.pods if p.attribution not in ATTRIBUTED)
        log.warning(
            "%s: %d pod(s) unattributed (%s), %.0f request-second(s); request coverage %.4f",
            bill.day,
            sum(unattributed.values()),
            ", ".join(f"{r}={n}" for r, n in sorted(unattributed.items())),
            lost,
            bill.request_coverage(),
        )
    if bill.incomplete:
        log.warning(
            "%s: bill incomplete for %d instance(s): %s",
            bill.day,
            len(bill.incomplete),
            ", ".join(f"{i}={s}" for i, s in sorted(bill.incomplete.items())[:20]),
        )
    over = [s.instance_id for s in bill.instances.values() if s.oversubscribed]
    if over:
        log.info("%s: %d instance-day(s) had requests above capacity", bill.day, len(over))
    if bill.unhosted_instances:
        log.info(
            "%s: $%.2f billed on %d instance(s) that hosted no workflow pod (backend, idle)",
            bill.day,
            sum(bill.unhosted_instances.values()),
            len(bill.unhosted_instances),
        )


# ---------------------------------------------------------------------------
# Rows, routing and the write decision
# ---------------------------------------------------------------------------


def label_source(pod: SnapshotPod) -> str:
    """ "snapshot" when the snapshot resolved the pod's template, else "missing".

    Resolved means the labels are what the template sets, including none at all (a
    probe workflow with no `cloudpipe.io/step`). Borrowing from a stored Kubecost row
    is the replay's alone (task 6.2).
    """
    return "snapshot" if pod.label_status == "resolved" else "missing"


def _h(seconds: float) -> float:
    return round(seconds / 3600.0, ROUND)


def pod_rows(
    bill: DayBill,
    cur_day: dict[str, BilledInstanceDay],
    index: InstanceIndex,
    scrape_age_days: int,
    pipeline_default: str = "cloudpipe_minproc",
) -> list[dict]:
    """One pod_costs row (PodCost 1.3, as a dict) per pod-day, with the billed columns.

    Cost columns are NULL when the pod is unattributed or its instance's bill is not
    complete; they are never 0 for "unknown". `step`, `phase` and `session` are the
    snapshot's resolved labels.
    """
    rows = []
    for pd in bill.pods:
        p = pd.pod
        if not cost_is_recorded(p.workflow):
            continue
        billed = cur_day.get(pd.instance_id or "")
        inst = index.by_id.get(pd.instance_id or "")
        priced = pd.bill_complete and pd.attribution in ATTRIBUTED
        labels = p.labels or {}
        hours = billed.billed_hours if billed else 0.0
        row = {
            "date": bill.day.isoformat(),
            "workflow_name": p.workflow,
            "pod": p.name,
            "step": labels.get("step") or "",
            "phase": labels.get("phase") or "",
            "subject": p.subject or "",
            "session": labels.get("session") or "",
            "label_source": label_source(p),
            "total_cost_usd": round(pd.total_cost, ROUND) if priced else None,
            "cpu_cost_usd": pd.cpu_cost if priced else None,
            "memory_cost_usd": pd.memory_cost if priced else None,
            "gpu_cost_usd": pd.gpu_cost if priced else None,
            "idle_cost_usd": pd.idle_cost if priced else None,
            "pv_cost_usd": None,
            "network_cost_usd": None,
            "total_adjustment_usd": None,
            "runtime_minutes": round(pd.seconds / 60.0, 3),
            "cpu_core_hours": _h(pd.req.cpu),
            "ram_gb_hours": _h(pd.req.mem_gib),
            "gpu_hours": _h(pd.req.gpu),
            "cpu_efficiency": None,
            "ram_efficiency": None,
            "node": p.host_node or "",
            "node_instance_type": (billed.instance_type if billed else "")
            or (inst.instance_type if inst else ""),
            "node_capacity_type": (billed.capacity_type if billed else "")
            or ("spot" if inst and inst.lifecycle == "spot" else ""),
            "node_effective_usd_per_hour": (
                round(billed.billed_usd / hours, 6) if billed and hours > 0 else None
            ),
            "node_ondemand_usd_per_hour": (
                round(billed.ondemand_usd / hours, 6) if billed and hours > 0 else None
            ),
            "node_instance_id": pd.instance_id or "",
            "attribution": pd.attribution,
            "request_source": pd.request_source,
            "bill_complete": pd.bill_complete,
            "split_weights_version": split_weights.VERSION,
            "scrape_age_days": scrape_age_days,
            "source": SOURCE,
            "pipeline": p.pipeline or pipeline_default,
        }
        rows.append(PodCost(**row).to_dict())
    return rows


def workflow_rows(rows: list[dict]) -> list[dict]:
    """One costs row (CostAllocation 1.4, as a dict) per (date, workflow): its pods' sums.

    A workflow's cost columns are NULL only when none of its pods was priced; its
    `bill_complete` is false when any of its pods was not.
    """
    grouped: dict[tuple[str, str], list[dict]] = defaultdict(list)
    for r in rows:
        grouped[(r["date"], r["workflow_name"])].append(r)
    out = []
    for (day, wf), pods in sorted(grouped.items()):
        priced = [r for r in pods if r["total_cost_usd"] is not None]

        def total(col: str, priced: list[dict] = priced) -> float | None:
            return round(sum(r[col] for r in priced), ROUND) if priced else None

        row = {
            "date": day,
            "workflow_name": wf,
            "subject": next((r["subject"] for r in pods if r["subject"]), ""),
            "total_cost_usd": total("total_cost_usd"),
            "cpu_cost_usd": total("cpu_cost_usd"),
            "memory_cost_usd": total("memory_cost_usd"),
            "gpu_cost_usd": total("gpu_cost_usd"),
            "idle_cost_usd": total("idle_cost_usd"),
            "total_adjustment_usd": None,
            "bill_complete": all(r["bill_complete"] for r in pods),
            "split_weights_version": split_weights.VERSION,
            "scrape_age_days": pods[0]["scrape_age_days"],
            "source": SOURCE,
            "pipeline": pods[0]["pipeline"],
        }
        out.append(CostAllocation(**row).to_dict())
    return out


def route(
    rows: list[dict], bucket: str, pairs: dict[str, dict[str, str]] | None
) -> dict[str, list[dict]]:
    """{metrics bucket: rows}: production rows to `bucket`, audit runs to their pair's.

    The split is computed over every pod on an instance, whichever bucket it goes to,
    so the two buckets' rows together reproduce each instance's bill. An audit workflow
    with no configured pair is dropped with an error, never written to production
    (audit-isolation).
    """
    out: dict[str, list[dict]] = defaultdict(list)
    dropped: set[str] = set()
    for r in rows:
        target = audit_pairs.metrics_bucket_for(r["workflow_name"], bucket, pairs or {})
        if target is None:
            dropped.add(r["workflow_name"])
        else:
            out[target].append(r)
    if dropped:
        log.error(
            "%d audit workflow(s) have no configured bucket pair (Prefect Variable %s) and "
            "were NOT recorded anywhere: %s",
            len(dropped),
            audit_pairs.PAIRS_VARIABLE,
            ", ".join(sorted(dropped)[:10]),
        )
    return dict(out)


@dataclass(frozen=True)
class Prefixes:
    """Where one run's rows go. Each has its own Glue tables (D10), so none can be
    summed with `costs`/`pod_costs` by accident."""

    costs: str
    pod_costs: str
    name: str

    def state_key(self, day: date) -> str:
        return f"metrics/billed-cost-state/{self.name}/dt={day.isoformat()}.json"

    def cost_key(self, day: str, workflow: str) -> str:
        return f"{self.costs}dt={day}/{day}_{workflow}_cost_allocation.json"

    def pod_key(self, day: str, workflow: str) -> str:
        return f"{self.pod_costs}dt={day}/{day}_{workflow}_pod_costs.json"


SHADOW = Prefixes("metrics/costs-cur/", "metrics/pod-costs-cur/", "shadow")
REPLAY = Prefixes("metrics/costs-cur-replay/", "metrics/pod-costs-cur-replay/", "replay")

WRITE, HOLD, SKIP = "write", "hold", "skip"


def candidate_dates(today: date, max_bill_age_days: int) -> list[date]:
    """The report dates a nightly run considers: every one inside the retry window."""
    return [today - timedelta(days=age) for age in range(max_bill_age_days, 0, -1)]


def decide(
    complete: bool,
    cur_total: float,
    age_days: int,
    max_bill_age_days: int,
    prior: dict | None,
) -> tuple[str, str]:
    """Whether to write a date now (D9). `prior` is its stored state, if any.

    - A complete bill is written, unless an identical complete bill already was: a
      later read rewrites only when the CUR totals changed, and says so.
    - An incomplete bill is held and retried nightly until the date reaches
      `max_bill_age_days`, then written once with `bill_complete = false`.
    """
    if prior is not None:
        same = abs(float(prior.get("cur_total_usd") or 0.0) - cur_total) <= TOLERANCE_USD
        if prior.get("bill_complete"):
            if not complete:
                return SKIP, "already written complete; this read is incomplete"
            if same:
                return SKIP, "already written complete, CUR unchanged"
            return WRITE, (
                f"CUR total changed from ${float(prior.get('cur_total_usd') or 0):.4f} "
                f"to ${cur_total:.4f}"
            )
        if not complete and same:
            return SKIP, "already written incomplete at the maximum age, CUR unchanged"
    if complete:
        return WRITE, "complete"
    if age_days >= max_bill_age_days:
        return WRITE, f"still incomplete at age {age_days}; written with bill_complete=false"
    return HOLD, f"incomplete at age {age_days}; retried next run"


# ---------------------------------------------------------------------------
# S3 readers
# ---------------------------------------------------------------------------


def _snapshot_keys(s3, bucket: str, day: date) -> list[str]:
    keys = []
    for dt in (day, day + DAY):
        for page in s3.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=f"{SNAPSHOT_PREFIX}dt={dt.isoformat()}/"
        ):
            keys += [o["Key"] for o in page.get("Contents", []) if o["Key"].endswith(".jsonl.gz")]
    return sorted(keys)


def load_snapshot_pods(s3, bucket: str, day: date, workers: int = 16) -> list[SnapshotPod]:
    """Every pod seen in the snapshots of `day` and the day after (pods crossing midnight,
    and pods that finished late in the day and were first seen finished after it)."""

    def read(key: str) -> list[dict]:
        body = gzip.decompress(s3.get_object(Bucket=bucket, Key=key)["Body"].read())
        return [json.loads(line) for line in body.decode().splitlines() if line.strip()]

    with ThreadPoolExecutor(workers) as ex:
        records = [r for chunk in ex.map(read, _snapshot_keys(s3, bucket, day)) for r in chunk]
    return merge_sightings(records)


def load_instances(s3, bucket: str, through: date) -> tuple[InstanceIndex, set[date]]:
    """Every captured instance with a launch on or before `through` + 1 day.

    All captured days are read, not a window: a long-lived node (a managed group's)
    can host a pod months after its launch, and a capture day is ~100 KB.
    """
    days = sorted(d for d in instance_launches.captured_days(s3, bucket) if d <= through + DAY)
    records: list[dict] = []
    for d in days:
        records += instance_launches.read_day(s3, bucket, d) or []
    return InstanceIndex(build_instances(records)), set(days)


# ---------------------------------------------------------------------------
# S3 writers and the per-date entry point
# ---------------------------------------------------------------------------


def read_state(s3, bucket: str, prefixes: Prefixes, day: date) -> dict | None:
    """The stored state of a written date, or None when it has never been written."""
    from botocore.exceptions import ClientError

    try:
        body = s3.get_object(Bucket=bucket, Key=prefixes.state_key(day))["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
            return None
        raise
    return json.loads(body)


def write_day(
    s3,
    bucket: str,
    prefixes: Prefixes,
    bill: DayBill,
    rows: list[dict],
    pairs: dict[str, dict[str, str]] | None,
    reason: str,
) -> dict[str, int]:
    """Write a date's rows to each bucket they route to, then its state.

    One pod_costs key per workflow (JSONL) and one costs key per workflow, as the
    Kubecost-era tables are keyed. The state goes to `bucket` (production) last, so its
    existence means every row was written. Returns {bucket: pod rows written}.
    """
    written: dict[str, int] = {}
    for target, target_rows in sorted(route(rows, bucket, pairs).items()):
        by_wf: dict[str, list[dict]] = defaultdict(list)
        for r in target_rows:
            by_wf[r["workflow_name"]].append(r)
        for wf_row in workflow_rows(target_rows):
            wf = wf_row["workflow_name"]
            body = "".join(json.dumps(r) + "\n" for r in by_wf[wf]).encode()
            s3.put_object(Bucket=target, Key=prefixes.pod_key(wf_row["date"], wf), Body=body)
            s3.put_object(
                Bucket=target,
                Key=prefixes.cost_key(wf_row["date"], wf),
                Body=json.dumps(wf_row).encode(),
            )
        written[target] = len(target_rows)
    state = {
        "date": bill.day.isoformat(),
        "bill_complete": bill.complete,
        "cur_total_usd": round(bill.cur_total, 6),
        "incomplete_instances": bill.incomplete,
        "pods": len(bill.pods),
        "rows": written,
        "attribution": dict(bill.attribution),
        "request_coverage": round(bill.request_coverage(), 6),
        "split_weights_version": split_weights.VERSION,
        "reason": reason,
        "written_at": datetime.now(UTC).isoformat(),
    }
    s3.put_object(
        Bucket=bucket,
        Key=prefixes.state_key(bill.day),
        Body=json.dumps(state, indent=2).encode(),
        ContentType="application/json",
    )
    return written


@dataclass
class DateResult:
    day: date
    action: str  # WRITE / HOLD / SKIP
    reason: str
    complete: bool
    cur_total: float
    written: dict[str, int] = field(default_factory=dict)


def bill_date(
    s3,
    metrics_bucket: str,
    cur: CurReader,
    index: InstanceIndex,
    day: date,
    today: date,
    max_bill_age_days: int,
    prefixes: Prefixes,
    pairs: dict[str, dict[str, str]] | None = None,
) -> DateResult:
    """Bill one report date and write it if the gate allows (D9).

    `index` must hold the instances captured through `day` + 1 (load_instances), and
    is shared across dates by a caller billing several. A date whose CUR month has no
    manifest yet is held like any other incomplete bill.
    """
    age = (today - day).days
    cur_day = cur.day(day)
    pods = load_snapshot_pods(s3, metrics_bucket, day)
    bill = bill_day(day, pods, index, cur_day or {})
    complete = bill.complete and cur_day is not None
    prior = read_state(s3, metrics_bucket, prefixes, day)
    action, reason = decide(complete, bill.cur_total, age, max_bill_age_days, prior)
    log.info("%s (age %d): %s — %s", day, age, action, reason)
    if action != WRITE:
        return DateResult(day, action, reason, complete, bill.cur_total)
    if prior is not None:
        log.warning(
            "%s: rewriting a stored date (was complete=%s, $%.4f; now complete=%s, $%.4f)",
            day,
            prior.get("bill_complete"),
            float(prior.get("cur_total_usd") or 0.0),
            complete,
            bill.cur_total,
        )
    bill.complete = complete
    rows = pod_rows(bill, cur_day or {}, index, scrape_age_days=age)
    written = write_day(s3, metrics_bucket, prefixes, bill, rows, pairs, reason)
    return DateResult(day, action, reason, complete, bill.cur_total, written)
