"""Lightweight guard that the scrape bench harness completes."""

import importlib
import os
import subprocess
import sys
import unittest
from pathlib import Path
from typing import Any


class BenchRegressionTests(unittest.TestCase):
    def test_bench_script_completes_under_generous_ceiling(self):
        repo_root = Path(__file__).resolve().parents[1]
        script = repo_root / "scripts" / "bench_scrape.py"
        env = {**os.environ, "PYTHONPATH": str(repo_root)}
        completed = subprocess.run(
            [sys.executable, str(script), "--runs", "2"],
            cwd=repo_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("wall_ms_p50=", completed.stdout)


class ReplayParsingTests(unittest.TestCase):
    def test_summarize_reports_percentiles_per_host_and_overall(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
        bench_scrape: Any = importlib.import_module("bench_scrape")

        lines = [
            "not json",
            '{"event_name":"other","host":"a"}',
            '{"event_name":"scrape_finished","host":"a","duration_ms":100,"boot_ms":40,"outcome":"ok","tier":"browser","warm_hit":true}',
            '{"event_name":"scrape_finished","host":"a","duration_ms":300,"outcome":"ok","tier":"http","warm_hit":false}',
        ]
        events = list(bench_scrape.parse_scrape_finished(lines))
        summary = bench_scrape.summarize(events)
        self.assertEqual(summary["overall"]["n"], 2)
        self.assertEqual(summary["hosts"]["a"]["duration_ms"]["p95"], 300)
        self.assertEqual(summary["overall"]["boot_ms"]["p95"], 40)
        self.assertEqual(summary["overall"]["boot_ms"]["n_present"], 1)
        self.assertEqual(summary["overall"]["duration_ms"]["n_present"], 2)
        self.assertEqual(summary["overall"]["bypass_ms"]["n_present"], 0)
        self.assertIsNone(summary["overall"]["bypass_ms"]["p50"])
        table = bench_scrape.format_table("t", summary)
        self.assertIn("n_present overall", table)
        self.assertEqual(summary["overall"]["outcomes"], {"ok": 2})
