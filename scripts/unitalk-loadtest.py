"""Load test for `unitalk-api.py`.

Sends multipart partition requests from many concurrent clients and reports throughput, latency
percentiles, status codes, and the server's queue-wait and processing times (from the
`X-Queue-Wait-Ms` and `X-Processing-Ms` response headers).

The API key is read from the environment (`UNITALK_API_KEY` by default), never from arguments.
Requests to the hosted Unstructured API are refused.

Examples:

    UNITALK_API_KEY=... python scripts/unitalk-loadtest.py --url http://127.0.0.1:8000 \\
        --concurrency 4 --requests 40 --profile unitalk --strategy fast \\
        example-docs/fake-text.txt example-docs/fake.docx

    UNITALK_API_KEY=... python scripts/unitalk-loadtest.py --url https://files-parser.unitalk.ai \\
        --concurrency 8 --requests 64 --ramp-up 10 --profile scira --strategy hi_res doc.pdf
"""

from __future__ import annotations

import argparse
import asyncio
import collections
import json
import os
import statistics
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import ClientError, ClientSession, ClientTimeout, FormData

REFUSED_DOMAINS = ("unstructuredapp.io", "unstructured.io")

# -- fields sent by the unitalk.ai app through the TypeScript SDK (SDK defaults included) --
UNITALK_FIELDS = {
    "chunking_strategy": "by_title",
    "coordinates": "true",
    "include_orig_elements": "true",
    "include_page_breaks": "false",
    "include_slide_notes": "true",
    "max_characters": "800",
    "multipage_sections": "true",
    "output_format": "application/json",
    "overlap": "0",
    "overlap_all": "false",
    "pdf_infer_table_structure": "true",
    "split_pdf_allow_failed": "false",
    "split_pdf_concurrency_level": "5",
    "split_pdf_page": "false",
    "unique_element_ids": "true",
    "xml_keep_tags": "false",
}
# -- fields sent by scira as raw multipart --
SCIRA_FIELDS = {
    "chunking_strategy": "by_page",
    "max_characters": "800",
    "unique_element_ids": "true",
    "split_pdf_page": "false",
}
PROFILES = {"unitalk": UNITALK_FIELDS, "scira": SCIRA_FIELDS, "minimal": {}}


@dataclass
class Result:
    file: str
    status: int
    seconds: float
    queue_ms: int | None = None
    processing_ms: int | None = None
    error: str | None = None


@dataclass
class Memory:
    """Peak resident memory of a local process tree, sampled from /proc (Linux only)."""

    pid: int
    peak_total_kb: int = 0
    peak_total_pss_kb: int = 0
    peak_per_process_kb: dict[int, int] = field(default_factory=dict)


def refuse_hosted_api(url: str) -> None:
    host = (urlsplit(url).hostname or "").lower().rstrip(".")
    if any(host == domain or host.endswith("." + domain) for domain in REFUSED_DOMAINS):
        sys.exit(f"Refusing to load-test {host}: only the self-hosted unitalk-api is allowed.")


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(pct / 100 * len(ordered)) - 1))
    return ordered[index]


def _tree(pid: int) -> list[int]:
    children: dict[int, list[int]] = collections.defaultdict(list)
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            stat = Path(f"/proc/{entry}/stat").read_text()
        except OSError:
            continue
        ppid = int(stat.rsplit(")", 1)[1].split()[1])
        children[ppid].append(int(entry))
    found, todo = [], [pid]
    while todo:
        current = todo.pop()
        found.append(current)
        todo.extend(children.get(current, []))
    return found


def _memory_kb(pid: int, path: str, prefix: str) -> int:
    try:
        for line in Path(f"/proc/{pid}/{path}").read_text().splitlines():
            if line.startswith(prefix):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0


async def sample_memory(memory: Memory, stop: asyncio.Event) -> None:
    while not stop.is_set():
        pids = _tree(memory.pid)
        sizes = {pid: _memory_kb(pid, "status", "VmRSS:") for pid in pids}
        # -- RSS counts pages shared between workers once per process; PSS splits them --
        pss = sum(_memory_kb(pid, "smaps_rollup", "Pss:") for pid in pids)
        memory.peak_total_kb = max(memory.peak_total_kb, sum(sizes.values()))
        memory.peak_total_pss_kb = max(memory.peak_total_pss_kb, pss)
        for pid, size in sizes.items():
            memory.peak_per_process_kb[pid] = max(memory.peak_per_process_kb.get(pid, 0), size)
        with_timeout = asyncio.ensure_future(stop.wait())
        await asyncio.wait({with_timeout}, timeout=0.25)
        with_timeout.cancel()


async def send(
    session: ClientSession, url: str, key: str, path: Path, fields: dict[str, str]
) -> Result:
    data = FormData(default_to_multipart=True)
    data.add_field("files", path.read_bytes(), filename=path.name)
    for name, value in fields.items():
        for item in value if isinstance(value, list) else [value]:
            data.add_field(name, item)
    started = time.monotonic()
    try:
        async with session.post(url, data=data, headers={"unstructured-api-key": key}) as response:
            await response.read()
            queue = response.headers.get("X-Queue-Wait-Ms")
            processing = response.headers.get("X-Processing-Ms")
            return Result(
                path.name,
                response.status,
                time.monotonic() - started,
                int(queue) if queue else None,
                int(processing) if processing else None,
            )
    except (ClientError, asyncio.TimeoutError) as exc:
        return Result(path.name, 0, time.monotonic() - started, error=type(exc).__name__)


async def run(args: argparse.Namespace, key: str) -> dict:
    url = args.url.rstrip("/") + "/general/v0/general"
    files = [Path(f) for f in args.files]
    fields = dict(PROFILES[args.profile])
    if args.strategy:
        fields["strategy"] = args.strategy
    for item in args.field:
        name, _, value = item.partition("=")
        fields[name] = value
    if args.languages:
        fields["languages"] = args.languages

    counter = iter(range(args.requests))
    results: list[Result] = []

    async def client(index: int, session: ClientSession) -> None:
        if args.ramp_up:
            await asyncio.sleep(args.ramp_up * index / args.concurrency)
        for number in counter:
            results.append(await send(session, url, key, files[number % len(files)], fields))

    memory = Memory(args.server_pid) if args.server_pid else None
    stop = asyncio.Event()
    sampler = asyncio.ensure_future(sample_memory(memory, stop)) if memory else None
    timeout = ClientTimeout(total=args.timeout)
    started = time.monotonic()
    async with ClientSession(timeout=timeout) as session:
        await asyncio.gather(*(client(i, session) for i in range(args.concurrency)))
    elapsed = time.monotonic() - started
    stop.set()
    if sampler:
        await sampler

    ok = [r for r in results if r.status == 200]
    latencies = [r.seconds for r in results]
    ok_latencies = [r.seconds for r in ok]
    queue = [r.queue_ms for r in results if r.queue_ms is not None]
    processing = [r.processing_ms for r in results if r.processing_ms is not None]
    report = {
        "url": args.url,
        "profile": args.profile,
        "strategy": fields.get("strategy"),
        "concurrency": args.concurrency,
        "requests": len(results),
        "seconds": round(elapsed, 2),
        "throughput_rps": round(len(results) / elapsed, 2) if elapsed else None,
        "ok_rps": round(len(ok) / elapsed, 2) if elapsed else None,
        "statuses": dict(sorted(collections.Counter(r.status for r in results).items())),
        "errors": dict(collections.Counter(r.error for r in results if r.error)),
        "latency_s": {
            "p50": percentile(latencies, 50),
            "p95": percentile(latencies, 95),
            "p99": percentile(latencies, 99),
            "max": max(latencies, default=None),
        },
        "ok_latency_s": {
            "p50": percentile(ok_latencies, 50),
            "p95": percentile(ok_latencies, 95),
            "p99": percentile(ok_latencies, 99),
        },
        "queue_wait_ms": {
            "p50": percentile(queue, 50),
            "p95": percentile(queue, 95),
            "max": max(queue, default=None),
        },
        "processing_ms": {
            "p50": percentile(processing, 50),
            "p95": percentile(processing, 95),
            "mean": round(statistics.mean(processing)) if processing else None,
        },
    }
    for name in ("latency_s", "ok_latency_s"):
        report[name] = {k: round(v, 3) if v is not None else None for k, v in report[name].items()}
    if memory:
        report["memory"] = {
            "peak_total_rss_mb": round(memory.peak_total_kb / 1024),
            "peak_total_pss_mb": round(memory.peak_total_pss_kb / 1024),
            "peak_per_process_mb": sorted(
                (round(kb / 1024) for kb in memory.peak_per_process_kb.values()), reverse=True
            ),
        }
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="+", help="files to upload, used round-robin")
    parser.add_argument("--url", default="http://127.0.0.1:8000", help="server base URL")
    parser.add_argument("--key-env", default="UNITALK_API_KEY", help="env var with the API key")
    parser.add_argument("--concurrency", type=int, default=4, help="concurrent clients")
    parser.add_argument("--requests", type=int, default=40, help="total requests")
    parser.add_argument("--ramp-up", type=float, default=0.0, help="seconds to start all clients")
    parser.add_argument("--timeout", type=float, default=900.0, help="per-request timeout (s)")
    parser.add_argument("--profile", choices=sorted(PROFILES), default="unitalk")
    parser.add_argument("--strategy", choices=("hi_res", "auto", "fast", "ocr_only"))
    parser.add_argument("--languages", nargs="*", help="repeated languages fields")
    parser.add_argument("--field", action="append", default=[], help="extra NAME=VALUE field")
    parser.add_argument("--server-pid", type=int, help="local server PID: sample tree peak RSS")
    parser.add_argument("--json", action="store_true", help="print the report as one JSON line")
    args = parser.parse_args()

    refuse_hosted_api(args.url)
    key = os.environ.get(args.key_env, "").strip()
    if not key:
        sys.exit(f"Set {args.key_env} to an API key.")
    missing = [f for f in args.files if not Path(f).is_file()]
    if missing:
        sys.exit(f"Not a file: {', '.join(missing)}")
    if args.concurrency < 1 or args.requests < 1:
        sys.exit("--concurrency and --requests must be at least 1.")

    report = asyncio.run(run(args, key))
    print(json.dumps(report, indent=None if args.json else 2))


if __name__ == "__main__":
    main()
