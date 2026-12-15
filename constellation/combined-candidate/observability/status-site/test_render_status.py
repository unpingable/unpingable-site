"""Render the candidate with a current empty report and real Nightshift rows."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest


RENDERER = Path(__file__).with_name("render_status.py")
NOW = "2026-12-14T18:00:00Z"
OBSERVED = "2026-12-14T17:59:30Z"


class ActionCoverage(unittest.TestCase):
    def render(self, status, observed=OBSERVED, rows=None, state_site=None, max_age=600, **report_changes):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            report = {
                "schema": "constellation.attention_report.v1", "evaluated_at": OBSERVED,
                "site": "test-site", "conditions": [], "inputs": [], "dry_run": False,
                "exit_class": "clean", "exit_code": 0, "unresolved_deliveries": [],
            }
            db = root / "nightshift.sqlite"
            report["inputs"] = [{"kind": "nightshift", "source": str(db), "status": "ok"}]
            if "input_label" in report_changes:
                report["inputs"][0]["label"] = report_changes.pop("input_label")
            report.update(report_changes)
            (root / "objects").mkdir()
            (root / "CURRENT").write_text(json.dumps(dict(
                schema="constellation.status_current_pointer.v1", artifact_id="sha256:" + "a" * 64)))
            (root / "objects" / ("a" * 64 + ".json")).write_text(json.dumps(dict(
                schema="constellation.status_artifact.v1", aggregate_state="healthy",
                generated_at_unix_ms=1797271199000, fresh_until_unix_ms=1797271260000)))
            snap = json.dumps({"attention": {"class": "display"}})
            (root / "report.json").write_text(json.dumps(report))
            evaluated = datetime.fromisoformat((report["evaluated_at"] or OBSERVED).replace("Z", "+00:00"))
            state = {"site": state_site or report["site"], "updated_at": int(evaluated.timestamp())}
            (root / "state.json").write_text(json.dumps(state))
            if rows:
                with sqlite3.connect(db) as con:
                    con.execute("CREATE TABLE canonical_observation_cycles "
                                "(site TEXT, cycle_id TEXT, status TEXT, updated_at TEXT, snapshot_json TEXT)")
                    con.executemany("INSERT INTO canonical_observation_cycles VALUES (?, ?, ?, ?, ?)",
                                    [(*row, snap) for row in rows])
            elif status:
                with sqlite3.connect(db) as con:
                    con.execute("CREATE TABLE canonical_observation_cycles "
                                "(cycle_id TEXT, status TEXT, updated_at TEXT, snapshot_json TEXT)")
                    con.execute("INSERT INTO canonical_observation_cycles VALUES (?, ?, ?, ?)",
                                ("cycle-1", status, observed, snap))
            out = root / "out"
            subprocess.run([sys.executable, str(RENDERER), "--site", report["site"], "--out", str(out), "--now", NOW, "--no-tls",
                            "--attention-dir", str(root), "--nightshift-db", str(db), "--report-max-age", str(max_age),
                            "--posture-root", str(root), "--saved-checks", str(root / "checks")],
                           check=True, capture_output=True, env={"PATH": "/nonexistent"})
            return json.loads((out / "status.json").read_text()), (out / "index.html").read_text()

    def test_unsettled_nightshift_is_attention(self):
        for status in ("awaiting_ag_reconciliation", "recovery_required"):
            with self.subTest(status=status):
                doc, html = self.render(status)
                self.assertEqual(doc["attention"]["report"]["active"], [])
                self.assertEqual(doc["attention_state"]["state"], "attention")
                self.assertIn(status, html)

    def test_clear_report_without_ag_and_docket_has_only_attention_coverage(self):
        for status in (None, "closed"):
            with self.subTest(status=status):
                doc, html = self.render(status)
                self.assertEqual(doc["attention_state"]["state"], "attention_only_clear" if status else "unknown")
                if status:
                    self.assertIn("AG, Docket", html)
                self.assertNotIn("All clear", html)

    def test_attention_report_currentness_vectors(self):
        # Campaign source: /data/git/.lanes/constellation-audit-20261214/contracts/currentness-vectors.json
        # SHA-256: dd9fc61176b1abd36edd86981632fb7a95457d47a40d20f49b959bd156fb2c16
        vectors = json.loads(RENDERER.with_name("currentness-vectors.json").read_text())
        now = datetime.fromisoformat(NOW.replace("Z", "+00:00"))
        for case in vectors["cases"]:
            inputs, expected = case["in"], case["expect"]
            with self.subTest(case=case["id"]):
                age = inputs["source_age_s"]
                evaluated = None if age is None else (now - timedelta(seconds=age)).isoformat()
                show = expected["may_show_payload"] is True
                active = inputs["judgment"] == "failing" or not show
                changes = dict(evaluated_at=evaluated, accepted=inputs["accepted"],
                               refusal=inputs["refusal"], contradiction=inputs["contradiction"],
                               conditions=[{"id": "active-marker", "active": active},
                                           {"id": "pending-marker", "first_seen": (evaluated or "unknown") if active else None}],
                               input_label="input-marker")
                doc, html = self.render("closed", max_age=inputs["max_age_s"], **changes)
                report = doc["attention"]["report"]
                for key, marker, visible in [("active", "active-marker", active and show),
                                             ("pending", "pending-marker", active and show),
                                             ("inputs", "input-marker", show)]:
                    self.assertEqual(bool(report[key]), visible, key)
                    historical = expected["may_show_payload"] == "last-known-only" and key != "inputs"
                    history = report.get("last_known_failures", [])
                    self.assertEqual(any(marker in item for item in history), historical)
                    self.assertEqual(marker in json.dumps(doc), visible or historical)
                    self.assertEqual(marker in html, historical or (visible and key != "pending"))
                self.assertEqual(report["presentation"], expected["presentation"])
                self.assertEqual(report["current"], show)
                if not show:
                    self.assertIn(report["stale_reason"], html)
                    self.assertNotIn("condition(s) pending", html)
                    reason = inputs["refusal"] or inputs["contradiction"]
                    if reason:
                        self.assertIn(reason, report["stale_reason"])
                    if expected["may_show_payload"] == "last-known-only":
                        self.assertIn("last known at " + evaluated, html)
                expected_state = ("attention_only_clear" if expected["may_show_healthy"] else
                                  "attention" if show else "unknown")
                self.assertEqual(doc["attention_state"]["state"], expected_state)
                self.assertNotIn("All clear", html)

    def test_site_vectors_isolate_nightshift_cycles(self):
        vectors = json.loads(RENDERER.with_name("currentness-vectors.json").read_text())
        for case in vectors["sites"]["vector"]:
            b_time = OBSERVED if case["B"]["fresh"] else "2026-12-14T15:00:00Z"
            rows = [("A", "A-closed", "closed", OBSERVED),
                    ("B", "B-closed", "closed", OBSERVED),
                    ("B", "B-open", "recovery_required", b_time)]
            for site, expected in case["expect"].items():
                with self.subTest(site=site, expected=expected):
                    doc, html = self.render(None, rows=rows, site=site)
                    ns = doc["support"]["nightshift"]
                    self.assertEqual(ns["site"], site)
                    self.assertIn("Site: <code>" + site + "</code>", html)
                    self.assertEqual(ns["last_closed"]["cycle_id"], site + "-closed")
                    self.assertTrue(ns["newest"]["cycle_id"].startswith(site + "-"))
                    self.assertEqual(doc["attention_state"]["state"], {
                        "clear": "attention_only_clear", "stale": "unknown", "failing": "attention",
                    }[expected])
                    self.assertEqual("unsettled" in ns, expected != "clear")
                    self.assertNotIn("B-" if site == "A" else "A-", json.dumps(ns))

    def test_report_expiry_is_exclusive(self):
        doc, html = self.render("closed", fresh_until=NOW,
                                conditions=[{"id": "expired-active", "active": True}])
        report = doc["attention"]["report"]
        self.assertEqual(report["presentation"], "STALE")
        self.assertFalse(report["active"])
        self.assertNotIn("Evaluator inputs", html)

    def test_unbound_nightshift_store_is_refused(self):
        doc, html = self.render("recovery_required", inputs=[{"kind": "nightshift", "source": "/other"}])
        self.assertFalse(doc["support"]["nightshift"]["available"])
        self.assertNotIn("recovery_required", html)

    def test_report_state_site_mismatch_refuses_payload(self):
        doc, html = self.render("closed", state_site="other",
                                conditions=[{"id": "foreign-active", "active": True}])
        self.assertEqual(doc["attention"]["report"]["presentation"], "REFUSED")
        self.assertNotIn("foreign-active", json.dumps(doc) + html)

    def test_stale_or_future_nightshift_recovery_is_unknown(self):
        for observed in ("2026-12-14T15:00:00Z", "2026-12-14T20:00:00Z"):
            with self.subTest(observed=observed):
                doc, html = self.render("recovery_required", observed=observed)
                self.assertEqual(doc["attention_state"]["state"], "unknown")
                expected = "STALE" if observed < NOW else "CONTRADICTORY"
                self.assertEqual(doc["support"]["nightshift"]["unsettled"]["presentation"], expected)
                self.assertIn(expected, html)
