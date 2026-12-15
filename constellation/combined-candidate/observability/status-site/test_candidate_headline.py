"""Run the renderer with one missing or noncurrent input at a time."""
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest


SCRIPT = Path(__file__).with_name("render_status.py")
FIXTURES = SCRIPT.parent
NOW = "2026-12-14T18:00:00Z"
OLD = "2026-12-14T12:00:00Z"
FUTURE = "2026-12-14T19:00:00Z"
NOW_SECONDS = 1797271200


def render(tmp_path, fault=None, *, site="east", prepared=False, report_changes=None, state=None, now=NOW):
    now_seconds = int(datetime.fromisoformat(now.replace("Z", "+00:00")).timestamp())
    out = tmp_path / "out"
    db = tmp_path / "nightshift.sqlite"
    source = {"kind": "nightshift", "label": "cycles", "status": "ok", "source": str(db)}
    report = dict(schema="constellation.attention_report.v1", site=site, evaluated_at=now,
                  conditions=[], inputs=[source], dry_run=False, exit_class="clean", exit_code=0,
                  unresolved_deliveries=[])
    report.update(report_changes or {})
    if fault == "missing deliveries":
        del report["unresolved_deliveries"]
    if fault == "missing conditions":
        del report["conditions"]
    if fault == "old report":
        report["evaluated_at"] = OLD
    if fault == "expired input":
        source["identity"] = {"fresh_until": now}
    if fault == "refused input":
        source["status"] = "refused"
    if fault == "missing input":
        report["inputs"] = []
    if fault == "pending":
        report["conditions"] = [dict(id="p", first_seen=now, active=False)]
    if fault == "wrong path":
        source["source"] += ".other"
    if fault == "duplicate":
        report["inputs"].append(source)
    if fault == "wrong site":
        report["site"] = "west"
    if fault != "report":
        (tmp_path / "report.json").write_text(json.dumps(report))
    if fault != "state":
        if state is None:
            state = {"updated_at": now_seconds}
        (tmp_path / "state.json").write_text(json.dumps({"site": report["site"], **state}))
    if fault != "posture":
        pointer = dict(schema="constellation.status_current_pointer.v1", artifact_id="sha256:" + "a" * 64)
        (tmp_path / "CURRENT").write_text(json.dumps(pointer))
        (tmp_path / "objects").mkdir(exist_ok=True)
        now_ms = now_seconds * 1000
        artifact = dict(schema="constellation.status_artifact.v1", aggregate_state="healthy",
                        generated_at_unix_ms=now_ms + (1000 if fault == "future posture" else -1000),
                        fresh_until_unix_ms=now_ms + (0 if fault == "old posture" else 60000))
        if fault == "refused posture":
            artifact.update(accepted=False, refusal="subject_mismatch")
        if fault == "wrong posture":
            artifact.update(site="west")
        (tmp_path / "objects" / ("a" * 64 + ".json")).write_text(json.dumps(artifact))
    if fault == "old saved source":
        checks = dict(schema="nq-ops.saved-check-run.v1", generated_at=NOW,
                      results=[dict(reference="r", source_observed_at=OLD, outcome="passed")])
        (tmp_path / "absent").write_text(json.dumps(checks))
    if fault == "read error":
        db.write_bytes(b"unreadable SQLite")
    elif not prepared and fault != "store":
        with sqlite3.connect(db) as con:
            con.execute("CREATE TABLE canonical_observation_cycles "
                        "(cycle_id TEXT, status TEXT, updated_at TEXT, snapshot_json TEXT)")
            if fault != "empty":
                ts = {"old cycle": OLD, "future cycle": FUTURE}.get(fault, now)
                snap = {"attention": {"class": "attention_required" if fault == "finding" else "display"}}
                con.execute("INSERT INTO canonical_observation_cycles VALUES ('c1','closed',?,?)",
                            (ts, json.dumps(snap)))
    subprocess.run([sys.executable, str(SCRIPT), "--site", site, "--out", str(out), "--now", now, "--no-tls",
                    "--attention-dir", str(tmp_path), "--posture-root", str(tmp_path),
                    "--saved-checks", str(tmp_path / "absent"), "--nightshift-db", str(db)],
                   env={"PATH": "/nonexistent"}, check=True, capture_output=True)
    return json.loads((out / "status.json").read_text())["attention_state"], (out / "index.html").read_text()


@pytest.mark.parametrize("fault,reason", [
    ("missing conditions", "conditions"), ("refused posture", "subject_mismatch"),
    ("wrong posture", "site"), ("refused input", "refused"), ("missing input", "input"),
    ("pending", "pending"), ("missing deliveries", "unresolved_deliveries"),
    ("store", "Nightshift"), ("empty", "Nightshift"), ("read error", "Nightshift"),
    ("wrong path", "Nightshift"), ("duplicate", "Nightshift"), ("old cycle", "Nightshift"),
    ("future cycle", "Nightshift"), ("state", "state"), ("wrong site", "site"),
    ("report", "report"), ("old report", "report"), ("expired input", "input"),
    ("posture", "posture"), ("old posture", "fresh_until"), ("future posture", "future"),
])
def test_gap_prevents_clear(tmp_path, fault, reason):
    headline, html = render(tmp_path, fault)
    assert headline["state"] == "unknown"
    assert reason in headline["reason"]
    assert reason in html.split("2. Support")[0]


@pytest.mark.parametrize("deliveries,count,expected", [
    (None, None, "unknown"), ({}, None, "unknown"), ("", None, "unknown"),
    (False, None, "unknown"), ({"id": "bad"}, None, "unknown"),
    ([{"outcome": "unknown"}], 1, "unknown"), ([], 0, "attention_only_clear"),
])
def test_delivery_evidence(tmp_path, deliveries, count, expected):
    headline, html = render(tmp_path, report_changes={"unresolved_deliveries": deliveries})
    assert headline["state"] == expected
    report = json.loads((tmp_path / "out/status.json").read_text())["attention"]["report"]
    assert report["unresolved_deliveries"] == count
    if expected == "unknown":
        assert "unresolved" in headline["reason"]
        assert "unresolved" in html.split("2. Support")[0]


@pytest.mark.parametrize("code", [False, 0.0, "0", None, 3])
def test_exit_code_requires_integer_zero(tmp_path, code):
    headline, html = render(tmp_path, report_changes={"exit_code": code})
    assert headline["state"] == "unknown"
    assert "exit_code" in headline["reason"]
    assert "exit_code" in html.split("2. Support")[0]


@pytest.mark.parametrize("state,presentation", [
    ({}, "UNKNOWN"), ({"updated_at": None}, "UNKNOWN"),
    ({"updated_at": False}, "UNKNOWN"), ({"updated_at": float(NOW_SECONDS)}, "UNKNOWN"),
    ({"updated_at": str(NOW_SECONDS)}, "UNKNOWN"),
    ({"updated_at": NOW_SECONDS - 86400}, "STALE"),
    ({"updated_at": NOW_SECONDS + 1}, "CONTRADICTORY"),
    ({"updated_at": NOW_SECONDS - 1}, "CONTRADICTORY"),
])
def test_state_must_be_current_and_match_report(tmp_path, state, presentation):
    headline, html = render(tmp_path, state=state)
    assert headline["state"] == "unknown"
    report = json.loads((tmp_path / "out/status.json").read_text())["attention"]["report"]
    assert report["presentation"] == presentation
    assert "state" in report["stale_reason"]
    assert report["stale_reason"] in html
    assert not report["inputs"] and "nightshift_store_bound" not in report


@pytest.mark.parametrize("status", ["closed", "recovery_required", "awaiting_ag_reconciliation"])
def test_future_cycle_is_contradictory(tmp_path, status):
    with sqlite3.connect(tmp_path / "nightshift.sqlite") as con:
        con.execute("CREATE TABLE canonical_observation_cycles "
                    "(cycle_id TEXT, status TEXT, updated_at TEXT, snapshot_json TEXT)")
        snap = json.dumps({"attention": {"class": "display"}})
        con.execute("INSERT INTO canonical_observation_cycles VALUES ('previous','closed',?,?)", (NOW, snap))
        con.execute("INSERT INTO canonical_observation_cycles VALUES ('future',?,?,?)", (status, FUTURE, snap))
    headline, html = render(tmp_path, prepared=True)
    assert headline["state"] == "unknown"
    assert "CONTRADICTORY" in headline["reason"] and "updated_at is in the future" in headline["reason"]
    assert headline["reason"] in html and "older than" not in html
    cycles = json.loads((tmp_path / "out/status.json").read_text())["support"]["nightshift"]
    for key in ("newest", "last_closed" if status == "closed" else "unsettled"):
        assert cycles[key]["presentation"] == "CONTRADICTORY"
        assert not cycles[key]["current"]
        assert "attention" not in cycles[key] and "status" not in cycles[key]
    with sqlite3.connect(tmp_path / "out/projection.sqlite") as con:
        assert not con.execute("SELECT * FROM nightshift_cycles WHERE cycle_id='future'").fetchall()


@pytest.mark.parametrize("state", [
    {"site": "other", "updated_at": NOW_SECONDS},
    {"schema": "unrelated", "updated_at": NOW_SECONDS},
    {"updated_at": NOW_SECONDS - 1}, {"updated_at": float(NOW_SECONDS)},
])
def test_expired_report_needs_matching_state_for_history(tmp_path, state):
    report = dict(fresh_until=NOW, conditions=[dict(id="foreign-active", active=True)],
                  unresolved_deliveries=[dict(id="delivery")])
    headline, html = render(tmp_path, report_changes=report, state=state)
    raw = (tmp_path / "out/status.json").read_text()
    assert headline["state"] == "unknown"
    assert "foreign-active" not in raw + html and "last_known_failures" not in raw


def test_expired_findings_are_only_historical(tmp_path):
    report = dict(fresh_until=NOW, conditions=[dict(id="disk-full", active=True, note="private-note"),
                                              dict(id="queue", first_seen=NOW), dict(id="clear")],
                  unresolved_deliveries=[dict(id="private-delivery")])
    headline, html = render(tmp_path, report_changes=report)
    raw = (tmp_path / "out/status.json").read_text()
    row = json.loads(raw)["attention"]["report"]
    assert headline["state"] == "unknown" and row["presentation"] == "STALE"
    assert not row["active"] and not row["pending"] and not row["inputs"]
    assert row["unresolved_deliveries"] is None
    for detail in ("active: disk-full", "pending: queue", "unresolved deliveries (1)"):
        assert any("last known failing at " + NOW in item and detail in item for item in row["last_known_failures"])
        assert detail in html.split("2. Support")[0]
    assert "private-note" not in raw + html and "private-delivery" not in raw + html
    with sqlite3.connect(tmp_path / "out/projection.sqlite") as con:
        assert not con.execute("SELECT * FROM current_attention").fetchall()


@pytest.mark.parametrize("judgment", ["attention_required", "escalation_requested"])
def test_closed_cycle_finding_survives_expiry_until_healthy_successor(tmp_path, judgment):
    db = tmp_path / "nightshift.sqlite"
    with sqlite3.connect(db) as con:
        con.execute("CREATE TABLE canonical_observation_cycles "
                    "(cycle_id TEXT, status TEXT, updated_at TEXT, snapshot_json TEXT)")
        snapshot = json.dumps({"attention": {"class": judgment}})
        con.execute("INSERT INTO canonical_observation_cycles VALUES ('failing','closed',?,?)",
                    (NOW, snapshot))

    headline, _ = render(tmp_path, prepared=True)
    finding = f"Nightshift cycle failing is {judgment}"
    assert headline["state"] == "attention"
    assert headline["reason"] == finding

    later = "2026-12-14T20:00:00Z"
    headline, html = render(tmp_path, prepared=True, now=later)
    cycles = json.loads((tmp_path / "out/status.json").read_text())["support"]["nightshift"]
    assert cycles["last_closed"]["presentation"] == "STALE"
    assert cycles["last_closed"]["updated_at"] == NOW
    assert headline["state"] == "unknown"
    assert "STALE" in headline["reason"]
    historical = f"last known failing at {NOW}: {finding}"
    assert historical in headline["observation_issues"]
    assert historical in html.split("2. Support")[0]

    with sqlite3.connect(db) as con:
        snapshot = json.dumps({"attention": {"class": "display"}})
        con.execute("INSERT INTO canonical_observation_cycles VALUES ('healthy','closed',?,?)",
                    (later, snapshot))
    headline, html = render(tmp_path, prepared=True, now=later)
    cycles = json.loads((tmp_path / "out/status.json").read_text())["support"]["nightshift"]
    assert cycles["last_closed"]["cycle_id"] == "healthy"
    assert cycles["last_closed"]["presentation"] == "CURRENT"
    assert headline["state"] == "attention_only_clear"
    assert historical not in headline["observation_issues"] and historical not in html


def test_stale_cycle_html_shows_last_known_time_and_status(tmp_path):
    headline, html = render(tmp_path, "old cycle")
    assert headline["state"] == "unknown"
    cycle = html.split("Nightshift observation cycles", 1)[1].split(".</p>", 1)[0]
    assert "STALE" in cycle
    assert f"last known at {OLD}" in cycle
    assert "status closed" in cycle


def test_closed_cycle_can_still_require_attention(tmp_path):
    headline, html = render(tmp_path, "finding")
    assert headline["state"] == "attention"
    assert "attention_required" in headline["reason"]


def test_clean_required_inputs_with_advisories_beside_headline(tmp_path):
    headline, html = render(tmp_path)
    assert headline["state"] == "attention_only_clear"
    banner = html.split('id=attention>')[1].split("Evaluator report for")[0]
    for label in ("NQ status", "Saved checks", "Builds", "TLS"):
        assert label in banner
        assert label in " ".join(headline["advisories"])


@pytest.mark.parametrize("state", ["missing", "empty", "blank", "unreadable", "invalid"])
def test_state_is_mandatory_for_payload(tmp_path, state):
    marker = "foreign-condition"
    report = dict(schema="constellation.attention_report.v1", site="east", evaluated_at=NOW,
                  conditions=[dict(id=marker, active=True)], inputs=[dict(label="foreign-input")])
    (tmp_path / "report.json").write_text(json.dumps(report))
    path = tmp_path / "state.json"
    if state == "unreadable":
        path.mkdir()
    elif state != "missing":
        path.write_text({"empty": "{}", "blank": "", "invalid": "[]"}[state])
    out = tmp_path / "out"
    subprocess.run([sys.executable, str(SCRIPT), "--site", "east", "--out", str(out), "--now", NOW, "--no-tls",
                    "--attention-dir", str(tmp_path), "--posture-root", str(tmp_path),
                    "--saved-checks", str(tmp_path / "absent"), "--nightshift-db", str(tmp_path / "db")],
                   env={"PATH": "/nonexistent"}, check=True, capture_output=True)
    raw = (out / "status.json").read_text()
    doc = json.loads(raw)
    assert doc["attention"]["report"]["presentation"] == "REFUSED"
    assert doc["attention_state"]["state"] == "unknown"
    for payload in (raw, (out / "index.html").read_text()):
        assert marker not in payload and "foreign-input" not in payload


def test_renderer_refuses_missing_site(tmp_path):
    result = subprocess.run([sys.executable, str(SCRIPT), "--no-tls", "--out", str(tmp_path),
                             "--attention-dir", str(tmp_path), "--posture-root", str(tmp_path),
                             "--saved-checks", str(tmp_path / "absent"), "--nightshift-db", str(tmp_path / "db")],
                            env={"PATH": "/nonexistent"}, capture_output=True)
    assert result.returncode != 0 and b"--site" in result.stderr
    assert not (tmp_path / "status.json").exists()


@pytest.mark.parametrize("production", [True, False], ids=["canonical", "projection"])
@pytest.mark.parametrize("untagged", [True, False])
def test_site_vectors_without_site_column(tmp_path, production, untagged):
    vectors = json.loads((FIXTURES / "currentness-vectors.json").read_text())
    for index, case in enumerate(vectors["sites"]["vector"]):
        for site, expected in case["expect"].items():
            root = tmp_path / str(index) / site
            root.mkdir(parents=True)
            db = root / "nightshift.sqlite"
            with sqlite3.connect(db) as con:
                if production:
                    con.executescript((FIXTURES / "nightshift-schema.sql").read_text())
                    con.execute("PRAGMA foreign_keys=ON")
                else:
                    con.execute("CREATE TABLE canonical_observation_cycles "
                                "(cycle_id TEXT, status TEXT, updated_at TEXT, snapshot_json TEXT)")

                def insert(owner, name, status, timestamp):
                    snapshot = {"attention": {"class": "display"}}
                    if owner is not None:
                        snapshot["site"] = owner
                    if production:
                        con.execute("INSERT INTO canonical_recurrence_slots VALUES (?,?,?,'{}','d',?)",
                                    (name, name, status, timestamp))
                        con.execute("INSERT INTO canonical_observation_cycles VALUES (?,?,1,?,'d',?,?)",
                                    (name, name, status, json.dumps(snapshot), timestamp))
                    else:
                        con.execute("INSERT INTO canonical_observation_cycles VALUES (?,?,?,?)",
                                    (name, status, timestamp, json.dumps(snapshot)))

                # One store per site. Only the local rows may lack identity.
                owner = None if untagged else site
                insert(owner, site + "-closed", "closed", "2026-12-14T17:59:00Z")
                insert("B" if site == "A" else "A", "foreign-closed", "closed", NOW)
                insert("B" if site == "A" else "A", "foreign-open", "recovery_required", NOW)
                if site == "B":
                    insert(owner, "B-open", "recovery_required",
                           "2026-12-14T17:59:30Z" if case["B"]["fresh"] else OLD)

            headline, html = render(root, site=site, prepared=True)
            doc = json.loads((root / "out/status.json").read_text())
            ns = doc["support"]["nightshift"]
            assert doc["attention"]["report"]["nightshift_store_bound"]
            assert ns["site"] == site
            assert ns["last_closed"]["cycle_id"] == site + "-closed"
            assert ns["newest"]["cycle_id"] == ("B-open" if expected == "failing" else site + "-closed")
            assert ("unsettled" in ns) == (site == "B")
            assert "foreign-" not in json.dumps(doc) + html
            assert headline["state"] == {"clear": "attention_only_clear", "stale": "unknown",
                                         "failing": "attention"}[expected]


def test_fresh_saved_run_with_old_source_warns_beside_headline(tmp_path):
    headline, html = render(tmp_path, "old saved source")
    assert headline["state"] == "attention_only_clear"
    assert "Saved checks missing or noncurrent" in headline["advisories"]
    assert "Saved checks missing or noncurrent" in html.split("Evaluator report for")[0]
