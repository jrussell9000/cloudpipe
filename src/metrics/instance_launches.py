"""EC2 instance launches and ends, captured from CloudTrail event history.

The billed-cost engine (openspec replace-kubecost-with-billed-cost, D2/D3) maps each
pod's host node to the EC2 instance that held its private IP, and needs every
instance's launch and end to do it. CloudTrail event history is the one source that
has both for terminated instances, exists in every account without a trail, and keeps
90 days of management events. Nothing else does: DescribeInstances forgets a
terminated instance within about an hour, Karpenter's logs are not retained, and an
in-pod IMDS lookup is blocked on purpose (#635).

So once a night this pages `LookupEvents` for the four events below and writes one
object per UTC day:

    s3://{metrics bucket}/snapshots/ec2-instances/dt=YYYY-MM-DD/events.jsonl.gz

The object exists only once the whole day has been paged, so its presence is the
"captured" test, and an empty day is still written (as a gzip with no lines). Each
run backfills every day still inside retention that has no object, oldest first,
because the oldest is the next to expire. A day that ages out uncaptured is gone, and
its pods are written unattributed (`no_launch_record`).

Records are normalised, one per instance per event, and the raw event is NOT kept:
it carries the caller's source IP and user agent, which the cost engine never needs.

- `RunInstances`: issued once per instance by `ec2fleet.amazonaws.com` (Karpenter) or
  `autoscaling.amazonaws.com` (managed node groups). Both carry the private IP, subnet
  and launch time; Karpenter's also tag the node pool (`karpenter.sh/nodepool`), which
  sets the GPU time-slicing replica count. Verified on 2026-11-06..12: 2,227/2,227
  ec2fleet launches had IP and node pool, 5/5 Auto Scaling launches had IP and
  `eks:nodegroup-name`.
- `CreateFleet`: Karpenter's own call. Names the instance IDs but no IP, so it is a
  cross-check on type and lifecycle, not a source of the IP.
- `TerminateInstances` and `BidEvictedEvent` (spot interruption): the instance's end.

Failed calls (`errorCode`, including Karpenter's `DryRunOperation` probes) are skipped.
"""

from __future__ import annotations

import gzip
import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from typing import Any

log = logging.getLogger(__name__)

PREFIX = "snapshots/ec2-instances/"
OBJECT_NAME = "events.jsonl.gz"
SCHEMA_VERSION = "1.0"

EVENT_NAMES = ("RunInstances", "CreateFleet", "TerminateInstances", "BidEvictedEvent")

# CloudTrail event history keeps 90 days. A day is captured only if all of it is
# still inside that window, so the oldest day attempted is the one that starts
# after now - 90 d.
RETENTION_DAYS = 90
# Event history can lag the API call by up to ~15 minutes. A day is not attempted
# until this long after it ends, so the nightly 02:00 UTC run always gets yesterday.
SETTLE = timedelta(hours=1)
WINDOW = timedelta(hours=6)

# LookupEvents allows 2 requests per second per account and region, shared with
# every other caller. Spacing calls at 0.5 s keeps this run at the limit on its own;
# throttling from other callers is absorbed by the backoff below.
MIN_INTERVAL_S = 0.5
THROTTLE_CODES = frozenset({"ThrottlingException", "Throttling", "RequestLimitExceeded"})
MAX_THROTTLE_RETRIES = 8
MAX_BACKOFF_S = 30.0

# Only these tags are kept from a launch, and only so the engine can tell node pools
# apart (time-slicing replicas) and managed groups from Karpenter nodes.
NODEPOOL_TAG = "karpenter.sh/nodepool"
NODEGROUP_TAG = "eks:nodegroup-name"


class CaptureThrottled(RuntimeError):
    """LookupEvents stayed throttled past every retry. Days already written stand."""


# --- parsing -------------------------------------------------------------------------


def _items(x: Any) -> list:
    """CloudTrail's XML-derived shapes: {"items": [...]}, {"item": x | [...]}, x, or None."""
    if x is None or x == "":
        return []
    if isinstance(x, dict) and "items" in x:
        return x["items"] or []
    if isinstance(x, dict) and "item" in x:
        x = x["item"]
    return x if isinstance(x, list) else [x]


def _invoked_by(rec: dict) -> str:
    """Who issued the call, coarsely. Never the raw user agent (see module docstring)."""
    ua = rec.get("userAgent") or ""
    if ua.startswith("ec2fleet.amazonaws.com"):
        return "ec2fleet"
    if ua.startswith("autoscaling.amazonaws.com"):
        return "autoscaling"
    if "karpenter.sh" in ua:
        return "karpenter"
    if ua == "ec2.amazonaws.com":
        return "ec2"
    return "other"


def _instance_tags(request: dict) -> dict[str, str]:
    """Instance tags requested at launch, from RunInstances' tagSpecificationSet."""
    tags: dict[str, str] = {}
    for spec in _items(request.get("tagSpecificationSet")):
        if spec.get("resourceType") != "instance":
            continue
        for t in spec.get("tags") or []:
            tags[t.get("key")] = t.get("value")
    return tags


def _ms_to_iso(ms: Any) -> str | None:
    if not isinstance(ms, int | float):
        return None
    return datetime.fromtimestamp(ms / 1000, tz=UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_event(rec: dict) -> list[dict]:
    """Normalise one CloudTrail record into zero or more per-instance records."""
    if rec.get("errorCode"):
        return []
    name = rec.get("eventName")
    base = {
        "schema_version": SCHEMA_VERSION,
        "event_name": name,
        "event_id": rec.get("eventID"),
        "event_time": rec.get("eventTime"),
        "invoked_by": _invoked_by(rec),
    }
    out: list[dict] = []

    if name == "RunInstances":
        req = rec.get("requestParameters") or {}
        market = (req.get("instanceMarketOptions") or {}).get("marketType")
        tags = _instance_tags(req)
        for it in _items((rec.get("responseElements") or {}).get("instancesSet")):
            out.append(
                {
                    **base,
                    "kind": "launch",
                    "instance_id": it.get("instanceId"),
                    "instance_type": it.get("instanceType"),
                    "lifecycle": it.get("instanceLifecycle") or market or "on-demand",
                    "private_ip": it.get("privateIpAddress"),
                    "subnet_id": it.get("subnetId"),
                    "availability_zone": (it.get("placement") or {}).get("availabilityZone"),
                    "launch_time": _ms_to_iso(it.get("launchTime")) or rec.get("eventTime"),
                    "nodepool": tags.get(NODEPOOL_TAG),
                    "nodegroup": tags.get(NODEGROUP_TAG),
                }
            )

    elif name == "CreateFleet":
        resp = (rec.get("responseElements") or {}).get("CreateFleetResponse") or {}
        for it in _items((resp.get("fleetInstanceSet") or {}).get("item")):
            for iid in _items((it.get("instanceIds") or {}).get("item")):
                out.append(
                    {
                        **base,
                        "kind": "launch",
                        "instance_id": iid,
                        "instance_type": it.get("instanceType"),
                        "lifecycle": it.get("lifecycle"),
                        "private_ip": None,
                        "subnet_id": it.get("subnetId"),
                        "availability_zone": it.get("availabilityZone"),
                        "launch_time": rec.get("eventTime"),
                        "nodepool": None,
                        "nodegroup": None,
                    }
                )

    elif name == "TerminateInstances":
        for it in _items((rec.get("responseElements") or {}).get("instancesSet")):
            out.append({**base, "kind": "end", "instance_id": it.get("instanceId")})

    elif name == "BidEvictedEvent":
        for iid in (rec.get("serviceEventDetails") or {}).get("instanceIdSet") or []:
            out.append({**base, "kind": "end", "instance_id": iid})

    return [r for r in out if r.get("instance_id")]


# --- paging --------------------------------------------------------------------------


@dataclass
class DayCapture:
    """One UTC day's capture: its records and what it cost to page them."""

    day: date
    records: list[dict] = field(default_factory=list)
    events: Counter = field(default_factory=Counter)
    pages: int = 0
    throttles: int = 0

    def summary(self) -> dict:
        return {
            "dt": self.day.isoformat(),
            "records": len(self.records),
            "events": dict(self.events),
            "pages": self.pages,
            "throttles": self.throttles,
        }


class _Pacer:
    """Spaces LookupEvents calls and backs off on throttling."""

    def __init__(self, sleep: Callable[[float], None], clock: Callable[[], float]):
        self.sleep = sleep
        self.clock = clock
        self._last = float("-inf")

    def call(self, fn: Callable[..., dict], cap: DayCapture, **kw) -> dict:
        from botocore.exceptions import ClientError

        for attempt in range(MAX_THROTTLE_RETRIES + 1):
            wait = MIN_INTERVAL_S - (self.clock() - self._last)
            if wait > 0:
                self.sleep(wait)
            self._last = self.clock()
            try:
                page = fn(**kw)
                cap.pages += 1
                return page
            except ClientError as exc:
                if exc.response.get("Error", {}).get("Code") not in THROTTLE_CODES:
                    raise
                cap.throttles += 1
                if attempt == MAX_THROTTLE_RETRIES:
                    raise CaptureThrottled(
                        f"LookupEvents throttled {MAX_THROTTLE_RETRIES + 1} times in a row "
                        f"capturing {cap.day}"
                    ) from exc
                self.sleep(min(MAX_BACKOFF_S, 2.0**attempt))
        raise AssertionError("unreachable")


def _windows(day: date) -> Iterator[tuple[datetime, datetime]]:
    start = datetime(day.year, day.month, day.day, tzinfo=UTC)
    end = start + timedelta(days=1)
    while start < end:
        nxt = min(start + WINDOW, end)
        yield start, nxt
        start = nxt


def capture_day(
    cloudtrail,
    day: date,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    pacer: _Pacer | None = None,
) -> DayCapture:
    """Page every event of interest for one UTC day.

    Windows are inclusive at both ends, so an event on a boundary can come back
    twice; it is deduplicated by event ID, and only events whose own time falls on
    `day` are kept (one at exactly 00:00:00 belongs to the next day's object).
    """
    pacer = pacer or _Pacer(sleep, clock)
    cap = DayCapture(day=day)
    seen: set[str] = set()
    for name in EVENT_NAMES:
        for start, end in _windows(day):
            kw: dict[str, Any] = {
                "LookupAttributes": [{"AttributeKey": "EventName", "AttributeValue": name}],
                "StartTime": start,
                "EndTime": end,
                "MaxResults": 50,
            }
            while True:
                page = pacer.call(cloudtrail.lookup_events, cap, **kw)
                for ev in page.get("Events") or []:
                    eid = ev.get("EventId")
                    if eid in seen:
                        continue
                    seen.add(eid)
                    rec = json.loads(ev["CloudTrailEvent"])
                    if (rec.get("eventTime") or "")[:10] != day.isoformat():
                        continue
                    cap.events[name] += 1
                    cap.records.extend(parse_event(rec))
                token = page.get("NextToken")
                if not token:
                    break
                kw["NextToken"] = token
    return cap


# --- S3 ------------------------------------------------------------------------------


def object_key(day: date) -> str:
    return f"{PREFIX}dt={day.isoformat()}/{OBJECT_NAME}"


def captured_days(s3, bucket: str) -> set[date]:
    """Days whose object exists. The object is written only once a day is complete."""
    days: set[date] = set()
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=PREFIX):
        for obj in page.get("Contents") or []:
            key = obj["Key"]
            if not key.endswith("/" + OBJECT_NAME):
                continue
            part = key[len(PREFIX) :].split("/", 1)[0]
            if part.startswith("dt="):
                try:
                    days.add(date.fromisoformat(part[3:]))
                except ValueError:
                    continue
    return days


def capturable_range(now: datetime) -> tuple[date, date]:
    """(oldest, newest) day that is wholly inside retention and settled at `now`."""
    oldest = (now - timedelta(days=RETENTION_DAYS)).date() + timedelta(days=1)
    newest = (now - SETTLE).date() - timedelta(days=1)
    return oldest, newest


def missing_days(captured: Iterable[date], now: datetime) -> list[date]:
    """Uncaptured days still inside retention, oldest (next to expire) first."""
    oldest, newest = capturable_range(now)
    have = set(captured)
    out = []
    d = oldest
    while d <= newest:
        if d not in have:
            out.append(d)
        d += timedelta(days=1)
    return out


def encode(records: list[dict]) -> bytes:
    """gzip JSONL. An empty day is still a valid (line-less) gzip, so it reads as captured."""
    body = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in records)
    return gzip.compress(body.encode(), mtime=0)


def decode(body: bytes) -> list[dict]:
    return [json.loads(line) for line in gzip.decompress(body).decode().splitlines() if line]


def write_day(s3, bucket: str, cap: DayCapture) -> str:
    key = object_key(cap.day)
    s3.put_object(
        Bucket=bucket,
        Key=key,
        Body=encode(cap.records),
        # Not Content-Encoding: gzip, which would let an HTTP client decompress
        # it on the way in and hand decode() plain text.
        ContentType="application/gzip",
        Metadata={
            "schema-version": SCHEMA_VERSION,
            "pages": str(cap.pages),
            "throttles": str(cap.throttles),
        },
    )
    return key


def read_day(s3, bucket: str, day: date) -> list[dict] | None:
    """The day's records, or None when the day was never captured."""
    from botocore.exceptions import ClientError

    try:
        body = s3.get_object(Bucket=bucket, Key=object_key(day))["Body"].read()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") in {"NoSuchKey", "404"}:
            return None
        raise
    return decode(body)


def capture_missing(
    s3,
    cloudtrail,
    bucket: str,
    now: datetime | None = None,
    budget_s: float | None = None,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict]:
    """Capture and write every missing day, oldest first. Returns one summary per day written.

    Stops early, without raising, when `budget_s` runs out or CloudTrail stays
    throttled past every retry: the days already finished are written, and the rest
    are picked up the next night. A throttled capture must never fail the cost scrape
    (spec: billed-pod-cost). Any other error (AccessDenied, say) does raise.
    """
    now = now or datetime.now(UTC)
    todo = missing_days(captured_days(s3, bucket), now)
    if not todo:
        log.info("Instance launches: every day in retention already captured")
        return []
    log.info("Instance launches: %d day(s) to capture, %s..%s", len(todo), todo[0], todo[-1])

    t0 = clock()
    pacer = _Pacer(sleep, clock)
    written: list[dict] = []
    for day in todo:
        if budget_s is not None and clock() - t0 > budget_s:
            log.warning(
                "Instance launches: time budget spent after %d day(s); %d left for the next run",
                len(written),
                len(todo) - len(written),
            )
            break
        try:
            cap = capture_day(cloudtrail, day, pacer=pacer)
        except CaptureThrottled as exc:
            log.warning(
                "Instance launches: %s; stopping with %d day(s) written, %d left for the next run",
                exc,
                len(written),
                len(todo) - len(written),
            )
            break
        write_day(s3, bucket, cap)
        summary = cap.summary()
        log.info("Instance launches: captured %s", summary)
        written.append(summary)
    return written
