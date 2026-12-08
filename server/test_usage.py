#!/usr/bin/env python3
"""Deterministic unit & integration tests for UsageAggregator and HTTP server."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.request import urlopen

from server import make_handler
from usage_aggregator import SPEC_VERSION, SnapshotStore, UsageAggregator, format_tokens, format_usd, short_model_name


class UsageAggregatorTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)

        # 1. Rates JSON
        self.rates_path = root / "usage-model-rates.json"
        self.rates_path.write_text(
            json.dumps(
                {
                    "document": {
                        "gemini/gemini-4-neon": {
                            "input_cost_per_token": 3e-6,
                            "output_cost_per_token": 1.5e-5,
                            "cache_read_input_token_cost": 1.5e-7,
                        },
                        "claude-opus-5-5": {
                            "input_cost_per_token": 4e-6,
                            "output_cost_per_token": 2e-5,
                            "cache_read_input_token_cost": 2e-7,
                            "cache_creation_input_token_cost": 5e-6,
                        },
                        "gpt-6-luna": {
                            "input_cost_per_token": 1e-7,
                            "output_cost_per_token": 5e-7,
                            "cache_read_input_token_cost": 1e-8,
                        },
                        "coralbricks/deepseek-v4.1-flash": {
                            "input_cost_per_token": 3e-7,
                            "output_cost_per_token": 1e-6,
                            "cache_read_input_token_cost": 3e-8,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )

        # 2. T3 statev2.sqlite (Antigravity turn)
        self.t3_db = root / "statev2.sqlite"
        con = sqlite3.connect(self.t3_db)
        con.executescript(
            """
            CREATE TABLE orchestration_v2_projection_provider_threads (
                provider_thread_id TEXT PRIMARY KEY,
                provider TEXT
            );
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT PRIMARY KEY,
                payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_run_attempts (
                attempt_id TEXT PRIMARY KEY,
                run_id TEXT
            );
            CREATE TABLE orchestration_v2_projection_provider_turns (
                provider_turn_id TEXT PRIMARY KEY,
                provider_thread_id TEXT,
                run_attempt_id TEXT,
                started_at TEXT,
                completed_at TEXT,
                payload_json TEXT
            );
            """
        )
        con.execute("INSERT INTO orchestration_v2_projection_provider_threads VALUES ('pth1', 'antigravity')")
        con.execute("INSERT INTO orchestration_v2_projection_runs VALUES ('run1', ?)", (json.dumps({"modelSelection": {"model": "gemini-4-neon"}}),))
        con.execute("INSERT INTO orchestration_v2_projection_run_attempts VALUES ('att1', 'run1')")
        # 1,000,000 input (900k cached -> 100k uncached), 100,000 output -> $0.30 + $0.135 + $1.50 = $1.935
        con.execute(
            "INSERT INTO orchestration_v2_projection_provider_turns VALUES ('pt1', 'pth1', 'att1', '2026-12-08T10:00:00Z', '2026-12-08T10:01:00Z', ?)",
            (
                json.dumps(
                    {
                        "turnTokenUsage": {
                            "inputTokens": 1_000_000,
                            "cachedInputTokens": 900_000,
                            "cacheCreationTokens": 0,
                            "outputTokens": 100_000,
                            "reasoningTokens": 20_000,
                        }
                    }
                ),
            ),
        )
        con.commit()
        con.close()

        # 3. Claude jsonl (with streaming duplicate for same msgId:reqId!)
        self.claude_dir = root / "claude_projects" / "proj1"
        self.claude_dir.mkdir(parents=True)
        claude_lines = [
            {
                "timestamp": "2026-12-08T09:00:00Z",
                "requestId": "req1",
                "message": {
                    "id": "msg1",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 0, "output_tokens": 10},
                },
            },
            # Final chunk for same msg1:req1 should replace earlier chunk!
            {
                "timestamp": "2026-12-08T09:00:05Z",
                "requestId": "req1",
                "message": {
                    "id": "msg1",
                    "role": "assistant",
                    "model": "claude-opus-5-5",
                    "usage": {"input_tokens": 1000, "cache_read_input_tokens": 10000, "cache_creation_input_tokens": 0, "output_tokens": 500},
                },
            },
        ]
        (self.claude_dir / "s1.jsonl").write_text("\n".join(json.dumps(x) for x in claude_lines), encoding="utf-8")

        # 4. Codex jsonl (cumulative + duplicate snapshot ignored!)
        self.codex_dir = root / "codex_sessions"
        self.codex_dir.mkdir(parents=True)
        codex_lines = [
            {"timestamp": "2026-12-08T08:00:00Z", "type": "turn_context", "payload": {"model": "gpt-6-luna"}},
            {
                "timestamp": "2026-12-08T08:01:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 8000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 200,
                            "reasoning_output_tokens": 50,
                            "total_tokens": 10200,
                        }
                    },
                },
            },
            # Duplicate snapshot with same total_tokens=10200 must be ignored
            {
                "timestamp": "2026-12-08T08:01:02Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 10000,
                            "cached_input_tokens": 8000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 200,
                            "reasoning_output_tokens": 50,
                            "total_tokens": 10200,
                        }
                    },
                },
            },
            # Next turn delta: +5000 input (+4000 cached), +100 output
            {
                "timestamp": "2026-12-08T08:02:00Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "info": {
                        "total_token_usage": {
                            "input_tokens": 15000,
                            "cached_input_tokens": 12000,
                            "cache_write_input_tokens": 0,
                            "output_tokens": 300,
                            "reasoning_output_tokens": 80,
                            "total_tokens": 15300,
                        }
                    },
                },
            },
        ]
        (self.codex_dir / "c1.jsonl").write_text("\n".join(json.dumps(x) for x in codex_lines), encoding="utf-8")

        # 5. OpenCode db (session_message)
        self.opencode_db = root / "opencode.db"
        ocon = sqlite3.connect(self.opencode_db)
        ocon.execute("CREATE TABLE session_message (id TEXT, time_created INTEGER, data TEXT)")
        ts_today_ms = int(datetime(2026, 12, 8, 7, 0, tzinfo=timezone.utc).timestamp() * 1000)
        ocon.execute(
            "INSERT INTO session_message VALUES ('m1', ?, ?)",
            (
                ts_today_ms,
                json.dumps(
                    {
                        "model": {"id": "deepseek-v4.1-flash", "providerID": "opencode-go"},
                        "cost": 0,
                        "tokens": {"input": 10000, "output": 500, "reasoning": 500, "cache": {"read": 100000, "write": 0}},
                    }
                ),
            ),
        )
        ocon.commit()
        ocon.close()

        # 6. T3 Caches (quotas)
        self.caches_dir = root / "caches"
        self.caches_dir.mkdir(parents=True)
        (self.caches_dir / "claudeAgent.json").write_text(
            json.dumps(
                {
                    "usageLimits": {
                        "checkedAt": "2026-12-08T11:45:00Z",
                        "windows": [
                            {"id": "five_hour", "kind": "session", "label": "Session", "windowDurationMins": 300, "usedPercent": 10, "resetsAt": "2026-12-08T14:00:00Z"},
                            {"id": "seven_day", "kind": "weekly", "label": "Weekly", "windowDurationMins": 10080, "usedPercent": 40, "resetsAt": "2026-12-10T10:00:00Z"},
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )
        (self.caches_dir / "codex.json").write_text(
            json.dumps(
                {
                    "usageLimits": {
                        "checkedAt": "2026-12-08T11:45:00Z",
                        "windows": [
                            {"id": "primary", "kind": "monthly", "label": "Monthly", "windowDurationMins": 43200, "usedPercent": 59, "resetsAt": "2026-12-16T10:00:00Z"},
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )
        (self.caches_dir / "opencode.json").write_text(
            json.dumps(
                {
                    "usageLimits": {
                        "checkedAt": "2026-12-08T11:45:00Z",
                        "windows": [
                            {"id": "go_rolling", "kind": "session", "label": "Go · Session", "windowDurationMins": 300, "usedPercent": 0, "resetsAt": "2026-12-08T15:00:00Z"},
                            {"id": "go_monthly", "kind": "monthly", "label": "Go · Monthly", "windowDurationMins": 43200, "usedPercent": 38, "resetsAt": "2026-12-14T10:00:00Z"},
                        ],
                    }
                }
            ),
            encoding="utf-8",
        )
        (self.caches_dir / "antigravity.json").write_text(json.dumps({"status": "ready"}), encoding="utf-8")

        self.agg = UsageAggregator(
            paths={
                "t3_state_db": self.t3_db,
                "t3_rates_json": self.rates_path,
                "t3_caches_dir": self.caches_dir,
                "claude_projects_dir": root / "claude_projects",
                "codex_sessions_dir": self.codex_dir,
                "opencode_db": self.opencode_db,
            },
            cache_ttl_sec=0.0,
            agy_runner=lambda: None,
        )

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_helpers(self) -> None:
        self.assertEqual(format_tokens(1_250_000), "1.2M")
        self.assertEqual(format_usd(283.4), "$283")
        self.assertEqual(short_model_name("claude-opus-5-5"), "Opus 5.5")
        self.assertEqual(short_model_name("gpt-6-luna"), "GPT-6 Luna")
        self.assertEqual(short_model_name("opencode-go/deepseek-v4.1-flash"), "DeepSeek V4.1 Flash")

    def test_all_four_providers_accuracy_and_dedup(self) -> None:
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        snap = self.agg.get_snapshot("today", now_dt=now)
        by_id = {p["id"]: p for p in snap["providers"]}

        # Antigravity: 100k*3e-6 + 900k*1.5e-7 + 100k*1.5e-5 = 0.3 + 0.135 + 1.5 = 1.935
        ag = by_id["antigravity"]
        self.assertEqual(ag["tokens"], 1_100_000)
        self.assertAlmostEqual(ag["cost_usd"], 1.935, places=4)
        self.assertFalse(ag["quota"]["available"])

        # Claude dedup: 1 turn, 1000 uncached + 10000 cached + 500 output = 11500 tokens
        # cost: 1000*4e-6 + 10000*2e-7 + 500*2e-5 = 0.004 + 0.002 + 0.01 = 0.016
        cl = by_id["claude"]
        self.assertEqual(cl["turns"], 1)
        self.assertEqual(cl["tokens"], 11_500)
        self.assertAlmostEqual(cl["cost_usd"], 0.016, places=4)
        self.assertTrue(cl["quota"]["available"])

        # Codex cumulative delta (duplicate ignored): total = 15000 in (12k cached, 3k uncached) + 300 out = 15300
        cx = by_id["codex"]
        self.assertEqual(cx["turns"], 2)
        self.assertEqual(cx["tokens"], 15_300)

        # OpenCode: 10k in + 100k cached + (500+500) out = 111000
        # cost: 10k*3e-7 + 100k*3e-8 + 1000*1e-6 = 0.003 + 0.003 + 0.001 = 0.007
        oc = by_id["opencode"]
        self.assertEqual(oc["tokens"], 111_000)
        self.assertAlmostEqual(oc["cost_usd"], 0.007, places=4)

        # Widget rows: Antigravity has NO bar; quota providers prioritize tightest window
        rows = {r["id"]: r for r in snap["widget_rows"]}
        self.assertEqual(snap["spec_version"], SPEC_VERSION)
        self.assertFalse(snap["partial"])
        self.assertFalse(rows["antigravity"]["has_bar"])
        self.assertIsNone(rows["antigravity"]["bar_percent"])
        self.assertEqual(rows["antigravity"]["bar_mode"], "none")
        self.assertTrue(rows["claude"]["has_bar"])
        self.assertEqual(rows["claude"]["bar_percent"], 60)
        self.assertTrue(rows["claude"]["quota_text"].startswith("60% 7d"))
        self.assertEqual(rows["codex"]["bar_percent"], 41)
        self.assertEqual(rows["opencode"]["bar_percent"], 62)
        self.assertTrue(rows["opencode"]["quota_text"].startswith("62% Mes"))

    def test_stale_quota_and_unavailable_source(self) -> None:
        # 3 hours after checkedAt (10:00Z -> 13:00Z) should mark quotas stale (>1h)
        later = datetime(2026, 12, 8, 13, 30, tzinfo=timezone.utc)
        broken_agg = UsageAggregator(
            paths={
                "t3_state_db": Path(self.tmp.name) / "missing_state.sqlite",
                "t3_rates_json": self.rates_path,
                "t3_caches_dir": self.caches_dir,
                "claude_projects_dir": Path(self.tmp.name) / "claude_projects",
                "codex_sessions_dir": self.codex_dir,
                "opencode_db": self.opencode_db,
            },
            cache_ttl_sec=0.0,
            agy_runner=lambda: None,
        )
        snap = broken_agg.get_snapshot("today", now_dt=later)
        self.assertTrue(snap["partial"])
        self.assertEqual(snap["totals"]["label"], "Total conocido")
        self.assertIn("Antigravity", snap["unavailable_sources"])

        rows = {r["id"]: r for r in snap["widget_rows"]}
        # Missing Antigravity DB must be unavailable (N/D), never $0.00
        self.assertEqual(rows["antigravity"]["state"], "unavailable")
        self.assertEqual(rows["antigravity"]["cost_text"], "N/D")
        self.assertFalse(rows["antigravity"]["has_bar"])
        # Stale Claude quota must be flagged stale with age warning (11:45Z -> 13:30Z = 1h45m -> 1h)
        self.assertEqual(rows["claude"]["state"], "stale")
        self.assertIn("⚠ hace 1h", rows["claude"]["quota_text"])

    def test_antigravity_cli_quota_integration(self) -> None:
        sample_agy = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.858, "reset_time": "2026-12-12T23:25:35Z"},
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.947, "reset_time": "2026-12-08T15:32:19Z"},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 1.0, "reset_time": "1970-01-01T00:00:00Z"},
                            ],
                        },
                    ]
                },
            },
        }
        agg_with_cli = UsageAggregator(
            paths={
                "t3_state_db": self.t3_db,
                "t3_rates_json": self.rates_path,
                "t3_caches_dir": self.caches_dir,
                "claude_projects_dir": Path(self.tmp.name) / "claude_projects",
                "codex_sessions_dir": self.codex_dir,
                "opencode_db": self.opencode_db,
            },
            cache_ttl_sec=0.0,
            agy_runner=lambda: sample_agy,
        )
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
        snap = agg_with_cli.get_snapshot("today", now_dt=now)
        ag_prov = {p["id"]: p for p in snap["providers"]}["antigravity"]
        self.assertTrue(ag_prov["quota"]["available"])
        self.assertEqual(ag_prov["quota"]["state"], "fresh")
        self.assertEqual(len(ag_prov["quota"]["windows"]), 3)
        # Untouched 1970 epoch reset_time must become empty resets_in, not "ahora"
        w_3p = [w for w in ag_prov["quota"]["windows"] if w["id"] == "3p-weekly"][0]
        self.assertIsNone(w_3p["resets_at"])
        self.assertEqual(w_3p["resets_in"], "")

        ag_row = {r["id"]: r for r in snap["widget_rows"]}["antigravity"]
        self.assertTrue(ag_row["has_bar"])
        self.assertEqual(ag_row["bar_mode"], "quota_remaining")
        self.assertEqual(ag_row["bar_percent"], 86)
        self.assertTrue(ag_row["quota_text"].startswith("86% 7d"))
        self.assertIn("95% 5h", ag_row["quota_text"])

    def test_snapshot_store_atomic_and_http_server(self) -> None:
        snap_file = Path(self.tmp.name) / "snapshot.json"
        store = SnapshotStore(self.agg, refresh_interval_sec=300.0, snapshot_file=snap_file)
        store.start()
        fake_apk = Path(self.tmp.name) / "ai-usage-widget.apk"
        fake_apk.write_bytes(b"PK\x03\x04fakeapk")
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(store, fake_apk))
        port = httpd.server_address[1]
        th = threading.Thread(target=httpd.serve_forever, daemon=True)
        th.start()
        try:
            self.assertTrue(snap_file.exists())
            self.assertEqual(snap_file.stat().st_mode & 0o777, 0o600)

            with urlopen(f"http://127.0.0.1:{port}/api/health") as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read())
                self.assertTrue(health["ok"])
                self.assertEqual(health["spec_version"], SPEC_VERSION)
                self.assertTrue(health["apk_available"])

            with urlopen(f"http://127.0.0.1:{port}/api/usage?range=30d") as resp:
                self.assertEqual(resp.status, 200)
                data = json.loads(resp.read())
                self.assertEqual(len(data["widget_rows"]), 4)
                self.assertGreater(data["totals"]["tokens"], 0)

            with urlopen(f"http://127.0.0.1:{port}/") as resp:
                self.assertEqual(resp.status, 200)
                html = resp.read().decode("utf-8")
                self.assertIn("AI Usage", html)

            with urlopen(f"http://127.0.0.1:{port}/download/ai-usage-widget.apk") as resp:
                self.assertEqual(resp.status, 200)
                self.assertEqual(resp.read(), b"PK\x03\x04fakeapk")
        finally:
            store.stop()
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
