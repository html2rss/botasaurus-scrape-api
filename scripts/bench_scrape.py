#!/usr/bin/env python3
"""Time POST /scrape: in-process happy path, or a Docker replay over a URL set.

Default mode times the in-process app. ``--replay`` runs the built image over
``scripts/replay_urls.txt`` and reports per-phase p50/p95 from ``scrape_finished``.
"""

import argparse
import json
import statistics
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path

REPLAY_PHASES = (
    "duration_ms",
    "queue_ms",
    "http_tier_ms",
    "boot_ms",
    "navigate_ms",
    "wait_ms",
    "bypass_ms",
    "harvest_ms",
)
REPLAY_CALLER = "replay"
REPLAY_CAVEAT = (
    "CAVEAT: local egress differs from production; challenge outcomes and wall "
    "times may not match production. Compare only before/after on the same machine."
)
DEFAULT_URLS = Path(__file__).with_name("replay_urls.txt")
SHM_AND_LIMITS = (
    "--init",
    "--shm-size=1gb",
    "--read-only",
    "--cap-drop",
    "ALL",
    "--security-opt",
    "no-new-privileges:true",
    "--tmpfs",
    "/tmp:size=512m",
    "--tmpfs",
    "/home/appuser:size=128m,uid=1000,gid=1000,mode=700",
    "--memory",
    "2g",
)


def percentile(values: list[float], pct: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, round((pct / 100) * (len(ordered) - 1))))
    return ordered[index]


def read_urls(path: Path) -> list[str]:
    lines = (line.strip() for line in path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def parse_scrape_finished(lines: Iterable[str]) -> Iterator[dict]:
    """Yield ``scrape_finished`` events from JSON log lines; skip everything else."""
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if event.get("event_name") == "scrape_finished":
            yield event


def phase_stats(events: list[dict], field: str) -> dict[str, float]:
    """p50/p95 of ``field``; a phase absent from an event took no time there."""
    values = [float(e.get(field) or 0) for e in events]
    return {"p50": percentile(values, 50), "p95": percentile(values, 95)}


def summarize(events: list[dict]) -> dict:
    """Overall and per-host p50/p95 per phase, plus outcome/tier/warm_hit counts."""

    def block(group: list[dict]) -> dict:
        counts = defaultdict(lambda: defaultdict(int))
        for e in group:
            counts["outcomes"][str(e.get("outcome"))] += 1
            counts["tiers"][str(e.get("tier"))] += 1
            counts["warm_hit"][str(e.get("warm_hit"))] += 1
        return {
            "n": len(group),
            **{f: phase_stats(group, f) for f in REPLAY_PHASES},
            **{k: dict(v) for k, v in counts.items()},
        }

    by_host = defaultdict(list)
    for e in events:
        by_host[str(e.get("host"))].append(e)
    return {
        "overall": block(events),
        "hosts": {h: block(g) for h, g in sorted(by_host.items())},
    }


def format_table(label: str, summary: dict) -> str:
    cols = (
        "duration_ms",
        "queue_ms",
        "http_tier_ms",
        "boot_ms",
        "navigate_ms",
        "wait_ms",
        "bypass_ms",
        "harvest_ms",
    )
    short = ("dur", "queue", "http", "boot", "nav", "wait", "bypass", "harvest")
    head = f"{'[' + label + '] host':<28}{'n':>3} " + " ".join(
        f"{c:>13}" for c in short
    )
    rows = [head, f"{'':<32}" + " ".join(f"{'p50/p95':>13}" for _ in short)]
    entries = [("OVERALL", summary["overall"]), *summary["hosts"].items()]
    for name, b in entries:
        cells = " ".join(f"{b[c]['p50']:>6.0f}/{b[c]['p95']:<6.0f}" for c in cols)
        rows.append(f"{name[:27]:<28}{b['n']:>3} {cells}")
    o = summary["overall"]
    rows.append(f"outcomes={o['outcomes']} tiers={o['tiers']} warm_hit={o['warm_hit']}")
    return "\n".join(rows)


def _docker(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=check
    )


def _post_scrape(base: str, url: str, extra: dict, timeout: float) -> int:
    body = json.dumps({"url": url, "caller": REPLAY_CALLER, **extra}).encode()
    request = urllib.request.Request(
        f"{base}/scrape", body, {"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code


def _wait(predicate, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.5)
    return False


class Container:
    """One run of the built image, like ``make serve`` plus JSON logs on a host port."""

    def __init__(self, image: str, port: int, prewarm: bool) -> None:
        self.name = f"botasaurus-replay-{port}"
        self.base = f"http://127.0.0.1:{port}"
        _docker("rm", "-f", self.name, check=False)
        _docker(
            "run", "-d", "--name", self.name, "-p", f"{port}:4010", *SHM_AND_LIMITS,
            "-e", "LOG_FORMAT=json", "-e", f"SCRAPE_PREWARM={str(prewarm).lower()}",
            image,
        )  # fmt: skip

    def logs(self) -> list[str]:
        done = _docker("logs", self.name, check=False)
        return (done.stdout + done.stderr).splitlines()

    def healthy(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.base}/health", timeout=2) as r:
                return r.status == 200
        except OSError:
            return False

    def close(self) -> None:
        _docker("rm", "-f", self.name, check=False)


def run_replay(args: argparse.Namespace) -> int:
    urls = read_urls(Path(args.urls))
    result: dict = {
        "caveat": REPLAY_CAVEAT,
        "image": args.image,
        "rounds": args.rounds,
        "urls": urls,
        "variants": {},
    }
    print(REPLAY_CAVEAT)
    for variant in args.variants:
        box = Container(args.image, args.port, prewarm=variant == "warm")
        try:
            if not _wait(box.healthy, 60):
                print(f"[{variant}] service not healthy", file=sys.stderr)
                return 1
            statuses = [
                _post_scrape(box.base, url, {"execution_mode": "auto"}, args.timeout)
                for _ in range(args.rounds)
                for url in urls
            ]
            events = [
                e for e in parse_scrape_finished(box.logs())
                if e.get("caller") == REPLAY_CALLER
            ]  # fmt: skip
        finally:
            box.close()
        summary = summarize(events)
        summary["http_statuses"] = {
            str(code): statuses.count(code) for code in sorted(set(statuses))
        }
        summary["requests"] = len(statuses)
        result["variants"][variant] = summary
        print(format_table(variant, summary))
        print(
            f"http_statuses={summary['http_statuses']} requests={len(statuses)} logged={len(events)}"
        )
    if args.summary:
        Path(args.summary).write_text(json.dumps(result, indent=2, sort_keys=True))
        print(f"summary written to {args.summary}")
    return 0


def run_header_probe(args: argparse.Namespace) -> int:
    """Browser-tier request with a header Chromium rejects: expect 200-ish, no 504."""
    box = Container(args.image, args.port, prewarm=False)
    try:
        if not _wait(box.healthy, 60):
            print("service not healthy", file=sys.stderr)
            return 1
        extra = {
            "execution_mode": "browser",
            "headers": {"Accept-Encoding": "gzip;q=abc"},
        }
        status = _post_scrape(box.base, args.url, extra, args.timeout)
        rejected = [line for line in box.logs() if "scoped_headers_rejected" in line]
    finally:
        box.close()
    print(
        f"header_probe status={status} scoped_headers_rejected_events={len(rejected)}"
    )
    return 0 if status != 504 and rejected else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Bench POST /scrape via TestClient")
    parser.add_argument("--runs", type=int, default=5, help="Number of timed runs")
    parser.add_argument(
        "--url",
        default="https://example.com",
        help="Target URL for the scrape payload",
    )
    parser.add_argument(
        "--execution-mode",
        choices=("request", "browser", "auto"),
        default="request",
        help=(
            "Scrape execution_mode. Use browser with SCRAPE_PREWARM=true in Docker "
            "(--shm-size=1gb --init) to compare cold vs warm boot_ms from scrape_boot logs."
        ),
    )
    parser.add_argument(
        "--replay", action="store_true", help="Docker replay over --urls"
    )
    parser.add_argument(
        "--header-probe", action="store_true", help="Docker: reject-header probe"
    )
    parser.add_argument(
        "--urls", default=str(DEFAULT_URLS), help="Replay URL list file"
    )
    parser.add_argument(
        "--rounds", type=int, default=3, help="Replay passes over the set"
    )
    parser.add_argument(
        "--variants", nargs="+", choices=("cold", "warm"), default=["cold", "warm"]
    )
    parser.add_argument("--summary", help="Write replay summary JSON here")
    parser.add_argument(
        "--image", default="botasaurus-api", help="Docker image to replay"
    )
    parser.add_argument(
        "--port", type=int, default=4011, help="Host port for the replay container"
    )
    parser.add_argument(
        "--timeout", type=float, default=120, help="Per-request timeout (s)"
    )
    args = parser.parse_args(argv)

    if args.replay:
        return run_replay(args)
    if args.header_probe:
        return run_header_probe(args)

    from fastapi.testclient import TestClient

    from app.main import create_app

    app = create_app()
    durations_ms: list[float] = []
    render_ms_values: list[int] = []

    with TestClient(app) as client:
        for _ in range(args.runs):
            started = time.perf_counter()
            response = client.post(
                "/scrape",
                json={"url": args.url, "execution_mode": args.execution_mode},
            )
            elapsed_ms = (time.perf_counter() - started) * 1000
            durations_ms.append(elapsed_ms)
            if response.status_code == 200:
                body = response.json()
                render_ms_values.append(
                    int(body.get("diagnostics", {}).get("render_ms", 0))
                )

    p50 = percentile(durations_ms, 50)
    p95 = percentile(durations_ms, 95)
    print(
        f"bench_runs={args.runs} execution_mode={args.execution_mode} "
        f"wall_ms_p50={p50:.1f} wall_ms_p95={p95:.1f}"
    )
    if render_ms_values:
        print(
            "render_ms_p50="
            f"{statistics.median(render_ms_values):.0f} "
            f"render_ms_max={max(render_ms_values)}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
