#!/usr/bin/env python3
"""Render the public status site for status.example.invalid (site glue, Python 3.10 stdlib).

Reads the current-stack projections read-only, writes index.html, status.json
and projection.sqlite atomically. This is a projection, not an authority: a
missing or stale input renders as "unavailable" with the reason, and never
changes what the underlying components say.
"""
import argparse
import datetime as dt
import html
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time

SCHEMA = "constellation.status_site.v1"
ATTENTION_ONLY = "AG, Docket and observer liveness coverage is unavailable"
HEX64 = re.compile(r"^[0-9a-f]{64}$")

# Rule id -> (runbook document key, anchor); mirrors the evaluator registry.
RUNBOOKS = {
    "host-posture-unknown": ("cartography", "host-posture-unknown"),
    "host-disk": ("cartography", "host-disk"),
    "nq-no-fresh-acquisition": ("cartography", "nq-no-fresh-acquisition"),
    "service-down": ("cartography", "service-down"),
    "memory-pressure": ("monitor", "memory-pressure"),
    "nightshift-recurrence-missing": ("cartography", "nightshift-recurrence-missing"),
    "sqlite-health": ("monitor", "sqlite-health"),
    "evaluator-input-unavailable": ("monitor", "evaluator-input-unavailable"),
    "docket-unsettled": ("cartography", "docket-unsettled"),
    "ag-executor-unavailable": ("cartography", "ag-executor-unavailable"),
}
RUNBOOK_DOCS = {
    "cartography": "cartography:architecture/beta-observability/docs/RUNBOOKS.md",
    "monitor": "constellation-monitor:docs/ATTENTION.md",
}


# ---------------------------------------------------------------- helpers

def parse_ts(text):
    """RFC3339 -> unix seconds (float) or None."""
    if not isinstance(text, str):
        return None
    m = re.match(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(\.\d+)?(Z|[+-]\d\d:\d\d)$", text)
    if not m:
        return None
    frac = (m.group(2) or "")[:7]
    tz = "+00:00" if m.group(3) == "Z" else m.group(3)
    try:
        return dt.datetime.fromisoformat(m.group(1) + frac + tz).timestamp()
    except ValueError:
        return None


def iso(unix):
    if unix is None:
        return None
    return dt.datetime.fromtimestamp(unix, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def age(now, then):
    return None if then is None else max(0, int(now - then))


def human(sec):
    if sec is None:
        return "unknown"
    if sec < 120:
        return f"{sec} s"
    if sec < 7200:
        return f"{sec // 60} min"
    if sec < 172800:
        return f"{sec // 3600} h"
    return f"{sec // 86400} d"


def unavailable(reason):
    return {"available": False, "reason": str(reason)[:300]}


def read_json(path, limit=8 * 1024 * 1024):
    with open(path, "rb") as f:
        raw = f.read(limit + 1)
    if len(raw) > limit:
        raise ValueError("file larger than %d bytes" % limit)
    return json.loads(raw.decode("utf-8"))


def run(argv, timeout=15):
    """Run a command without a shell; return (rc, stdout, stderr) or raise."""
    p = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True,
                       timeout=timeout, text=True)
    return p.returncode, p.stdout, p.stderr


def guarded(fn, *a):
    try:
        return fn(*a)
    except Exception as e:  # an input must never crash the render
        return unavailable("%s: %s" % (type(e).__name__, e))


# ---------------------------------------------------------------- inputs

def load_posture(a, now):
    root = a.posture_root
    pointer = read_json(os.path.join(root, "CURRENT"), 65536)
    if pointer.get("schema") != "constellation.status_current_pointer.v1":
        return unavailable("CURRENT has unexpected schema %r" % pointer.get("schema"))
    aid = pointer.get("artifact_id", "")
    hexid = aid.split(":", 1)[1] if aid.startswith("sha256:") else ""
    if not HEX64.match(hexid):
        return unavailable("CURRENT artifact_id is not sha256:<64 hex>")
    obj = read_json(os.path.join(root, "objects", hexid + ".json"), 1024 * 1024)
    if obj.get("schema") != "constellation.status_artifact.v1":
        return unavailable("artifact has unexpected schema %r" % obj.get("schema"))
    if obj.get("site", a.site) != a.site:
        return unavailable("posture artifact site differs from configured site")
    if obj.get("refusal") or obj.get("accepted", True) is not True:
        return unavailable("posture refused: %s" % (obj.get("refusal") or "not accepted"))
    if obj.get("contradiction"):
        return unavailable("posture contradiction: %s" % obj["contradiction"])
    gen = obj.get("generated_at_unix_ms")
    fresh = obj.get("fresh_until_unix_ms")
    if type(gen) is not int or type(fresh) is not int or fresh < gen:
        return unavailable("artifact lacks generated_at/fresh_until")
    comps = []
    for c in obj.get("components") or []:
        comps.append({
            "id": c.get("id"), "state": c.get("state"), "mode": c.get("mode"),
            "reason": c.get("reason"), "display_name": c.get("display_name"),
            "detail": c.get("detail") if isinstance(c.get("detail"), (str, type(None))) else json.dumps(c["detail"])[:200],
        })
    future = gen > now * 1000
    is_fresh = not future and now * 1000 < fresh
    return {
        "available": True, "artifact_id": aid,
        "aggregate_state": obj.get("aggregate_state"),
        "generated_at": iso(gen / 1000), "fresh_until": iso(fresh / 1000),
        "age_seconds": age(now, gen / 1000), "fresh": is_fresh,
        "projection_id": obj.get("projection_id"),
        "projection_generation": obj.get("projection_generation"),
        "policy_digest": obj.get("policy_digest"),
        "components": comps,
        "stale_reason": ("status artifact generated_at is in the future (%s)" % iso(gen / 1000)) if future else
                        (None if is_fresh else "status artifact is past fresh_until (%s)" % iso(fresh / 1000)),
    }


def source_presentation(report, now, observed, max_age, name, field):
    """Qualify the producer's clock independently of collection and publication."""
    if report.get("refusal") or report.get("accepted", True) is not True:
        return "REFUSED", "%s refused: %s" % (name, report.get("refusal") or "not accepted")
    if report.get("contradiction"):
        return "CONTRADICTORY", "%s contradiction: %s" % (name, report["contradiction"])
    if observed is None:
        return "UNKNOWN", "%s has no source timestamp" % name
    if observed > now:
        return "CONTRADICTORY", "%s %s is in the future" % (name, field)
    expiry = parse_ts(report.get("fresh_until"))
    if "fresh_until" in report and (expiry is None or expiry < observed):
        return "CONTRADICTORY", "%s has invalid fresh_until" % name
    if now - observed > max_age or (expiry is not None and now >= expiry):
        return "STALE", "%s expired, last known at %s" % (name, report[field])
    return "CURRENT", None


def report_presentation(report, state, now, evaluated, max_age, expected_site):
    site = report.get("site")
    if not isinstance(site, str) or not site.strip():
        return "REFUSED", "evaluator report has no site"
    if site != expected_site:
        return "REFUSED", "evaluator report site differs from configured site"
    if not isinstance(state, dict) or not state.get("site"):
        return "REFUSED", "missing or invalid evaluator state site"
    if state.get("schema", "constellation.attention_state.v1") != "constellation.attention_state.v1":
        return "REFUSED", "unexpected evaluator state schema"
    if state.get("site") != site:
        return "REFUSED", "evaluator report and state have different sites"
    presentation, reason = source_presentation(report, now, evaluated, max_age,
                                               "evaluator report", "evaluated_at")
    if reason:
        return presentation, reason
    # Monitor stamps state and report with the same pass time (Unix seconds).
    updated = state.get("updated_at")
    if type(updated) is not int:
        return "UNKNOWN", "evaluator state lacks an integer updated_at"
    if updated > now:
        return "CONTRADICTORY", "evaluator state updated_at is in the future"
    if now - updated > max_age:
        try:
            last = iso(updated)
        except (OverflowError, OSError, ValueError):
            return "UNKNOWN", "evaluator state has invalid updated_at"
        return "STALE", "evaluator state expired, last known at %s" % last
    if updated != evaluated:
        return "CONTRADICTORY", "evaluator state updated_at differs from report evaluated_at"
    return "CURRENT", None


def last_attention_failures(report, state, evaluated):
    # Expiry alone permits history. A stale state from another pass does not.
    updated = state.get("updated_at")
    if type(updated) is not int or updated != evaluated:
        return
    conditions = report.get("conditions")
    if isinstance(conditions, list):
        for row in conditions:
            if isinstance(row, dict) and (row.get("active") or row.get("first_seen")):
                kind = "active" if row.get("active") else "pending"
                yield "evaluator has active or pending conditions (%s: %s)" % (kind, row.get("id") or "unnamed")
    deliveries = report.get("unresolved_deliveries")
    if isinstance(deliveries, list) and deliveries:
        yield "evaluator has unresolved deliveries (%d)" % len(deliveries)


def load_attention(a, now):
    d = a.attention_dir
    report = read_json(os.path.join(d, "report.json"))
    if report.get("schema") != "constellation.attention_report.v1":
        return unavailable("report.json has unexpected schema %r" % report.get("schema"))
    ev = parse_ts(report.get("evaluated_at"))
    try:
        state = read_json(os.path.join(d, "state.json"))
    except (OSError, ValueError):
        state = None  # Missing or unreadable state refuses the entire report below.
    presentation, reason = report_presentation(report, state, now, ev, a.report_max_age, a.site)
    result = {
        "available": True, "site": report.get("site"), "presentation": presentation,
        "evaluated_at": report.get("evaluated_at"), "age_seconds": age(now, ev),
        "current": presentation == "CURRENT", "stale_reason": reason,
    }
    if not result["current"]:
        # Only a matching, expired pass can contribute historical failures.
        if presentation == "STALE":
            failures = ["last known failing at %s: %s" % (report["evaluated_at"], item)
                        for item in last_attention_failures(report, state, ev)]
            if failures:
                result["last_known_failures"] = failures
        return {**result, "active": [], "pending": [], "inputs": [], "unresolved_deliveries": None}

    if not isinstance(report.get("conditions"), list):
        return unavailable("evaluator report lacks a valid conditions list")
    sources = [item.get("source") for item in report.get("inputs") or []
               if item.get("kind") == "nightshift"]
    result["nightshift_store_bound"] = sources == [a.nightshift_db]
    scond = state.get("conditions") or {}
    rules = {r.get("id"): r for r in report.get("rules") or []}
    active, pending = [], []
    for c in report.get("conditions") or []:
        rule = rules.get(c.get("rule")) or {}
        st = scond.get(c.get("id")) or {}
        rb = RUNBOOKS.get(c.get("rule"))
        item = {
            "id": c.get("id"), "rule": c.get("rule"),
            "severity": rule.get("class") or "unknown",
            "observation": c.get("observation"), "note": c.get("note"),
            "since": c.get("first_seen"),
            "last_seen": iso(st["last_seen"]) if isinstance(st.get("last_seen"), int) else None,
            "persisted_seconds": c.get("persisted_seconds"),
            "persistence_bound_seconds": c.get("persistence_bound_seconds"),
            "runbook": None if rb is None else {
                "document": RUNBOOK_DOCS[rb[0]], "anchor": rb[1],
                "url": _runbook_url(a, rb)},
        }
        if c.get("active"):
            active.append(item)
        elif c.get("first_seen"):
            pending.append(item)
    inputs = [{
        "label": i.get("label"), "kind": i.get("kind"), "status": i.get("status"),
        "error": i.get("error"),
        "identity": i.get("identity") if isinstance(i.get("identity"), dict) else {},
    } for i in report.get("inputs") or []]
    deliveries = report.get("unresolved_deliveries")
    until = ev + a.report_max_age
    if "fresh_until" in report:
        until = min(until, parse_ts(report["fresh_until"]))
    lifetime_error = None
    for item in inputs:
        identity = item['identity']
        generated = parse_ts(identity.get('generated_at'))
        fresh_until = parse_ts(identity.get('fresh_until'))
        if (('generated_at' in identity and (generated is None or generated > now)) or
                ('fresh_until' in identity and (fresh_until is None or
                    (generated is not None and fresh_until < generated))) or
                ('current' in identity and identity['current'] is not True)):
            lifetime_error = 'evaluator input %s has invalid or noncurrent lifetime evidence' % item['label']
        if fresh_until is not None:
            until = min(until, fresh_until)
            if now >= fresh_until:
                lifetime_error = 'evaluator input %s declared lifetime expired' % item['label']
    return {
        **result,
        "current_until": iso(until) if lifetime_error is None else None,
        "lifetime_issue": lifetime_error,
        "policy_digest": report.get("attention_policy_digest"),
        "registry": report.get("registry"), "dry_run": report.get("dry_run"),
        "exit_class": report.get("exit_class"), "exit_code": report.get("exit_code"),
        "active": active, "pending": pending, "inputs": inputs,
        "maintenance": report.get("maintenance") or {},
        "unresolved_deliveries": len(deliveries) if isinstance(deliveries, list) else None,
        "state_updated_at": iso(state["updated_at"]),
        "state_error": None,
    }


def _runbook_url(a, rb):
    base = a.runbook_url_cartography if rb[0] == "cartography" else a.runbook_url_monitor
    return (base + "#" + rb[1]) if base else None


TIMINGS = {}


def load_nq_status(a, now):
    nq = shutil.which("nq")
    if not nq:
        return unavailable("nq binary not found on PATH")
    t0 = time.monotonic()
    rc, out, err = run([nq, "--config", a.nq_config, "--json", "status", "export"], 60)
    TIMINGS["status_export_wall_seconds"] = round(time.monotonic() - t0, 3)
    TIMINGS["status_export_rc"] = rc
    if rc != 0:
        return unavailable("nq status export exited %d: %s" % (rc, err.strip()[:200]))
    doc = json.loads(out)
    if doc.get("schema") != "nq.status_snapshot.v3":
        return unavailable("status export schema is %r" % doc.get("schema"))
    watchers, store = [], {}
    for c in doc.get("components") or []:
        kind = c.get("kind")
        if kind == "database":
            val = ((c.get("detail") or {}).get("value")) or {}
            store = {"id": c.get("id"), "state": c.get("state"), "code": c.get("code"),
                     "schema_version": val.get("schema_version"),
                     "genesis": val.get("genesis") or val.get("store_genesis")}
        if kind != "instance":
            continue
        res = (((c.get("detail") or {}).get("result")) or {}).get("result") or {}
        evs = []
        for e in res.get("evaluations") or []:
            r = e.get("result") or {}
            st = r.get("state")
            observed = None
            ev0 = r.get("evidence") or []
            if ev0:
                observed = ev0[0].get("observed_at")
            observed = observed or e.get("evaluated_at")
            ts = parse_ts(observed)
            evs.append({
                "evaluation_id": e.get("evaluation_id"),
                "condition": r.get("condition"),
                "state": st if st in ("present", "explicitly_absent") else (st or "unknown"),
                "summary": r.get("summary"),
                "observed_at": observed, "observed_age_seconds": age(now, ts),
                "stale": ts is None or not 0 <= now - ts <= a.watcher_max_age,
                "detector_digest": (e.get("detector") or {}).get("digest"),
                "profile_digest": ((e.get("profile") or {}).get("profile_digest")),
                "report_digest": (ev0[0].get("report_digest") if ev0 else None),
            })
        watchers.append({"instance": c.get("id"), "state": c.get("state"),
                         "code": c.get("code"), "observed_at": c.get("observed_at"),
                         "outcome": res.get("outcome"), "report_status": res.get("report_status"),
                         "semantic_digest": res.get("semantic_digest"),
                         "evaluations": evs})
    return {"available": True, "generated_at": doc.get("generated_at"),
            "age_seconds": age(now, parse_ts(doc.get("generated_at"))),
            "evaluation_through_sequence": doc.get("evaluation_through_sequence"),
            "store": store, "watchers": watchers}


def load_saved_checks(a, now):
    doc = read_json(a.saved_checks)
    if doc.get("schema") != "nq-ops.saved-check-run.v1":
        return unavailable("latest.json has unexpected schema %r" % doc.get("schema"))
    gen = parse_ts(doc.get("generated_at"))
    g_age = age(now, gen)
    nq = shutil.which("nq")
    results = []
    for r in doc.get("results") or []:
        digest, dnote = None, None
        if nq and r.get("evaluation_id"):
            try:
                rc, out, err = run([nq, "--config", a.nq_config, "--json", "saved-check",
                                    "result", "--evaluation-id", r["evaluation_id"]], 20)
                if rc == 0:
                    digest = (((json.loads(out).get("detail") or {}).get("binding")) or {}).get("definition_digest")
                else:
                    dnote = "nq saved-check result exited %d" % rc
            except Exception as e:
                dnote = "%s: %s" % (type(e).__name__, e)
        elif not nq:
            dnote = "nq not on PATH"
        results.append({
            "evaluation_id": r.get("evaluation_id"), "reference": r.get("reference"),
            "target": r.get("target"), "source_observed_at": r.get("source_observed_at"),
            "outcome": r.get("outcome"), "refusal_reason": r.get("refusal_reason"),
            "rc": r.get("rc"), "definition_digest": digest, "digest_note": dnote})
    stale = gen is None or gen > now or g_age > a.saved_max_age
    return {"available": True, "run_id": doc.get("run_id"), "generated_at": doc.get("generated_at"),
            "age_seconds": g_age, "current": not stale,
            "stale_reason": ("saved-check run is %s old (limit %s)" % (human(g_age), human(a.saved_max_age))) if stale else None,
            "results": results}


def load_nightshift(a, now, attention):
    site = attention.get("site")
    if not attention.get("current"):
        return unavailable("no current evaluator site binding")
    if not attention.get("nightshift_store_bound"):
        return unavailable("Nightshift requires one matching evaluator store source")
    path = a.nightshift_db
    if not os.path.exists(path):
        return unavailable("store not found")
    con = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
    try:
        con.execute("PRAGMA query_only=1")
        con.execute("BEGIN")
        columns = {row[1] for row in con.execute("PRAGMA table_info(canonical_observation_cycles)")}
        if "site" in columns:
            scope, params = "site = ?", (site,)
        else:
            # Untagged rows inherit the dedicated store's verified site.
            scope = ("CASE WHEN json_valid(snapshot_json) THEN "
                     "COALESCE(json_extract(snapshot_json, '$.site'), ?) = ? ELSE 1 END")
            params = (site, site)

        def latest(predicate):
            return con.execute(
                "SELECT cycle_id, status, updated_at, snapshot_json FROM canonical_observation_cycles "
                f"WHERE {scope} AND {predicate} ORDER BY updated_at DESC, cycle_id LIMIT 1",
                params).fetchone()

        closed = latest("status='closed'")
        newest = latest("1")
        # A newer closed cycle does not settle a different cycle's recovery.
        unsettled = latest("status IN ('awaiting_ag_reconciliation', 'recovery_required')")
    finally:
        con.close()

    def attn(js):
        try:
            at = (json.loads(js) or {}).get("attention") or {}
            return {"class": at.get("class"), "reason_code": at.get("reason_code")}
        except Exception:
            return {"class": None, "reason_code": None}

    def cycle(row):
        if not row:
            return None
        cycle_id, status, updated, snapshot = row
        ts = parse_ts(updated)
        presentation, reason = source_presentation({"updated_at": updated}, now, ts,
                                                   a.nightshift_max_age, "Nightshift cycle", "updated_at")
        result = {"updated_at": updated, "current": presentation == "CURRENT", "presentation": presentation}
        if reason:
            result["reason"] = reason
        if presentation in ("CURRENT", "STALE"):
            result.update(cycle_id=cycle_id, status=status, age_seconds=age(now, ts), attention=attn(snapshot))
        return result

    out = {"available": True, "site": site, "last_closed": cycle(closed), "newest": cycle(newest)}
    if unsettled:
        out["unsettled"] = cycle(unsettled)
    out["max_age_seconds"] = a.nightshift_max_age
    return out


def load_builds(a, now):
    items = {}

    def ver(name, argv):
        exe = shutil.which(argv[0])
        if not exe:
            items[name] = unavailable("%s not found on PATH" % argv[0])
            return
        try:
            rc, out, err = run([exe] + argv[1:], 10)
            text = (out or err).strip()
            items[name] = {"available": rc == 0, "text": text[:600],
                           **({} if rc == 0 else {"reason": "exit %d" % rc})}
        except Exception as e:
            items[name] = unavailable("%s: %s" % (type(e).__name__, e))

    ver("nq", ["nq", "--version"])
    ver("constellation-host-posture", ["constellation-host-posture", "--build-info"])
    ver("nightshift", ["nightshift", "--version"])
    pkgs = {}
    dpkg = shutil.which("dpkg-query")
    if dpkg:
        for p in ("nq-ng", "constellation-host-posture", "constellation-nightshift"):
            try:
                rc, out, err = run([dpkg, "-W", "-f=${Version}", p], 10)
                pkgs[p] = {"available": True, "version": out.strip()} if rc == 0 and out.strip() \
                    else unavailable("not installed")
            except Exception as e:
                pkgs[p] = unavailable("%s: %s" % (type(e).__name__, e))
    else:
        for p in ("nq-ng", "constellation-host-posture", "constellation-nightshift"):
            pkgs[p] = unavailable("dpkg-query not found")
    return {"available": True, "binaries": items, "packages": pkgs}


def load_tls(a, now):
    if a.no_tls:
        return unavailable("TLS probe disabled")
    ossl = shutil.which("openssl")
    if not ossl:
        return unavailable("openssl not found")
    p = subprocess.run([ossl, "s_client", "-connect", a.tls_connect, "-servername", a.tls_host],
                       input="", capture_output=True, text=True, timeout=15)
    m = re.search(r"-----BEGIN CERTIFICATE-----.*?-----END CERTIFICATE-----", p.stdout, re.S)
    if not m:
        return unavailable("no certificate returned by %s" % a.tls_connect)
    q = subprocess.run([ossl, "x509", "-noout", "-enddate", "-subject", "-issuer"],
                       input=m.group(0), capture_output=True, text=True, timeout=10)
    fields = dict(l.split("=", 1) for l in q.stdout.splitlines() if "=" in l)
    end = fields.get("notAfter")
    try:
        exp = dt.datetime.strptime(end, "%b %d %H:%M:%S %Y %Z").replace(tzinfo=dt.timezone.utc).timestamp()
    except Exception:
        return unavailable("could not parse certificate notAfter %r" % end)
    return {"available": True, "host": a.tls_host, "not_after": iso(exp),
            "days_remaining": int((exp - now) // 86400),
            "issuer": fields.get("issuer", "").strip()[:200]}


# ---------------------------------------------------------------- assembly

def advisory_gaps(a, now, nqs, saved, builds, tls):
    gaps = []
    for name, item in (("NQ status", nqs), ("Saved checks", saved), ("Builds", builds), ("TLS", tls)):
        if not item.get("available"):
            gaps.append("%s unavailable: %s" % (name, item["reason"]))
    if nqs.get("available"):
        generated = parse_ts(nqs.get("generated_at"))
        if generated is None or not 0 <= now - generated <= a.watcher_max_age:
            gaps.append("NQ status snapshot is not current")
        if not nqs["watchers"] or not nqs["store"]:
            gaps.append("NQ status lacks watcher or database evidence")
        elif any(not w["evaluations"] or any(e["stale"] for e in w["evaluations"]) for w in nqs["watchers"]):
            gaps.append("NQ status has noncurrent evaluations")
    if saved.get("available"):
        observed = [parse_ts(r["source_observed_at"]) for r in saved["results"]]
        if not saved["current"] or not observed or any(
                ts is None or not 0 <= now - ts <= a.saved_max_age for ts in observed):
            gaps.append("Saved checks missing or noncurrent")
        elif any(r["refusal_reason"] or not r["definition_digest"] for r in saved["results"]):
            gaps.append("Saved checks have refusals or missing definitions")
    if builds.get("available"):
        missing = sorted({name for group in ("binaries", "packages")
                          for name, item in builds[group].items() if not item["available"]})
        if missing:
            gaps.append("Builds unavailable: " + ", ".join(missing))
    if tls.get("available") and tls["days_remaining"] < 0:
        gaps.append("TLS certificate expired")
    return gaps


def build_status(a, now):
    posture = guarded(load_posture, a, now)
    attention = guarded(load_attention, a, now)
    nqs = guarded(load_nq_status, a, now)
    saved = guarded(load_saved_checks, a, now)
    ns = guarded(load_nightshift, a, now, attention)
    unsettled = ns.get("unsettled")
    builds = guarded(load_builds, a, now)
    tls = guarded(load_tls, a, now)

    issues = []
    if not attention.get("available"):
        issues.append("evaluator report unavailable: " + attention["reason"])
    elif not attention["current"]:
        issues.append("%s: %s" % (attention["presentation"], attention["stale_reason"]))
        issues.extend(attention.get("last_known_failures", []))
    else:
        if attention.get('lifetime_issue'):
            issues.append(attention['lifetime_issue'])
        code = attention["exit_code"]
        if attention["exit_class"] != "clean" or type(code) is not int or code != 0:
            issues.append("evaluator exit_class=%s (exit_code=%s)" %
                          (attention["exit_class"], code))
        if attention["dry_run"] is not False:
            issues.append("evaluator report is a dry run or lacks a non-dry-run declaration")
        if attention["pending"]:
            issues.append("evaluator has pending conditions")
        if attention["unresolved_deliveries"] is None:
            issues.append("evaluator report lacks a valid unresolved_deliveries list")
        elif attention["unresolved_deliveries"]:
            issues.append("evaluator has unresolved deliveries")
        if not attention["inputs"]:
            issues.append("evaluator report has no input currentness evidence")
        for item in attention["inputs"]:
            if item["status"] != "ok":
                issues.append("evaluator input %s is %s" % (item["label"], item["status"]))
    if not posture.get("available"):
        issues.append("host posture unavailable: " + posture["reason"])
    else:
        if not posture["fresh"]:
            issues.append(posture["stale_reason"])
        if posture["aggregate_state"] != "healthy":
            issues.append("host posture aggregate is %s" % posture["aggregate_state"])

    closed = ns.get("last_closed")
    newest = ns.get("newest")
    finding = None
    if not ns.get("available"):
        issues.append("Nightshift unavailable: " + ns["reason"])
    elif not closed:
        issues.append("Nightshift has no closed cycle for this site")
    elif closed["presentation"] in ("CURRENT", "STALE"):
        judgment = closed["attention"]["class"]
        if judgment in ("attention_required", "escalation_requested"):
            message = "Nightshift cycle %s is %s" % (closed["cycle_id"], judgment)
            if closed["current"]:
                finding = message
            else:
                issues.append("last known failing at %s: %s" % (closed["updated_at"], message))
        elif closed["current"] and judgment != "display":
            issues.append("Nightshift closed cycle lacks a recognized attention class")
    # One cycle can occupy several slots. Report its clock problem once.
    for item in (closed, newest, unsettled):
        if item and not item["current"]:
            issue = "%s: %s" % (item["presentation"], item["reason"])
            if item["presentation"] == "STALE":
                issue += " (%s: %s)" % (item["cycle_id"], item["status"])
            if issue not in issues:
                issues.append(issue)
    if newest and newest["current"] and newest["status"] != "closed":
        issues.append("Nightshift newest cycle is %s" % newest["status"])

    # Independent active findings survive reduced observation confidence.
    if attention.get("available") and attention["current"] and attention["active"]:
        state, why = "attention", "%d active condition(s)" % len(attention["active"])
    elif unsettled and unsettled["current"]:
        state, why = "attention", "Nightshift cycle %s is %s" % (unsettled["cycle_id"], unsettled["status"])
    elif finding:
        state, why = "attention", finding
    elif issues:
        state, why = "unknown", "; ".join(issues)
    else:
        state, why = "attention_only_clear", ATTENTION_ONLY

    prov = {
        "status_artifact_id": posture.get("artifact_id") if posture.get("available") else None,
        "posture_generated_at": posture.get("generated_at") if posture.get("available") else None,
        "nq_snapshot_generated_at": nqs.get("generated_at") if nqs.get("available") else None,
        "nq_evaluation_through_sequence": nqs.get("evaluation_through_sequence") if nqs.get("available") else None,
        "nq_store": nqs.get("store") if nqs.get("available") else None,
        "nightshift_cycle_id": ((ns.get("last_closed") or {}).get("cycle_id")) if ns.get("available") else None,
        "attention_policy_digest": attention.get("policy_digest") if attention.get("available") else None,
        "saved_check_run_id": saved.get("run_id") if saved.get("available") else None,
        "saved_check_evaluations": [
            {"reference": r["reference"], "evaluation_id": r["evaluation_id"],
             "definition_digest": r["definition_digest"]}
            for r in (saved.get("results") or [])] if saved.get("available") else [],
        "unavailable": {k: v["reason"] for k, v in (
            ("host_posture", posture), ("attention_report", attention), ("nq_status", nqs),
            ("saved_checks", saved), ("nightshift", ns)) if not v.get("available")},
    }
    return {
        "schema": SCHEMA, "rendered_at": iso(now), "rendered_at_unix": int(now),
        "refresh_seconds": 300,
        "notice": "Projection, not authority: a stale or missing page is an interface failure, not a change in product truth.",
        "attention_state": {"state": state, "reason": why, "observation_issues": issues,
                            "advisories": advisory_gaps(a, now, nqs, saved, builds, tls)},
        "attention": {"report": attention, "host_posture": posture},
        "support": {"watchers": nqs, "saved_checks": saved, "nightshift": ns},
        "provenance": prov,
        "substrate": {"builds": builds, "tls": tls},
    }


REQUIRED = {
    "schema": str, "rendered_at": str, "rendered_at_unix": int, "attention_state": dict,
    "attention": dict, "support": dict, "provenance": dict, "substrate": dict,
}


def validate_status(doc):
    """Return a list of problems (empty when the document is well-formed)."""
    errs = []
    if not isinstance(doc, dict):
        return ["not an object"]
    for k, t in REQUIRED.items():
        if not isinstance(doc.get(k), t):
            errs.append("%s missing or not %s" % (k, t.__name__))
    if doc.get("schema") != SCHEMA:
        errs.append("schema is not " + SCHEMA)
    st = (doc.get("attention_state") or {}).get("state")
    if st not in ("attention_only_clear", "attention", "unknown"):
        errs.append("attention_state.state invalid: %r" % st)
    for path in (("attention", "report"), ("attention", "host_posture"),
                 ("support", "watchers"), ("support", "saved_checks"),
                 ("support", "nightshift"), ("substrate", "builds"), ("substrate", "tls")):
        node = (doc.get(path[0]) or {}).get(path[1])
        if not isinstance(node, dict) or not isinstance(node.get("available"), bool):
            errs.append("%s.%s lacks boolean 'available'" % path)
        elif not node["available"] and not node.get("reason"):
            errs.append("%s.%s unavailable without reason" % path)
    return errs


# ---------------------------------------------------------------- HTML

E = html.escape


def _na(node):
    return '<p class="na">unavailable: %s</p>' % E(node.get("reason", "unknown"))


def render_html(s):
    out = []
    w = out.append
    st = s["attention_state"]
    att = s["attention"]["report"]
    hp = s["attention"]["host_posture"]
    sup = s["support"]
    prov = s["provenance"]
    sub = s["substrate"]

    w("<!doctype html><html lang=en><head><meta charset=utf-8>"
      "<meta http-equiv=refresh content=300>"
      "<meta name=viewport content='width=device-width,initial-scale=1'>"
      "<title>Constellation status</title><style>"
      ":root{color-scheme:light dark;--bg:#fff;--fg:#1b1f23;--mut:#5b6670;--line:#d6dbe0;--ok:#116329;--warn:#9a6700;--bad:#b42318}"
      "@media(prefers-color-scheme:dark){:root{--bg:#14171a;--fg:#e4e7ea;--mut:#9aa5b0;--line:#2d343b;--ok:#56d364;--warn:#e3b341;--bad:#ff7b72}}"
      "body{margin:0 auto;max-width:60rem;padding:1rem 16px 3rem;background:var(--bg);color:var(--fg);font:15px/1.5 system-ui,sans-serif}"
      "h1{font-size:1.4rem;margin:.2rem 0}h2{font-size:1.1rem;margin:2rem 0 .4rem;border-bottom:1px solid var(--line)}"
      "h3{font-size:.95rem;margin:1rem 0 .3rem}table{border-collapse:collapse;width:100%;font-size:.88rem}"
      "td,th{text-align:left;padding:.25rem .5rem;border-bottom:1px solid var(--line);vertical-align:top;overflow-wrap:anywhere}"
      "code{font:.85em ui-monospace,monospace}.mut,.na{color:var(--mut)}.ok{color:var(--ok)}.warn{color:var(--warn)}.bad{color:var(--bad)}"
      ".banner{font-size:1.1rem;padding:.6rem .8rem;border:1px solid var(--line);border-left-width:5px}"
      ".tw{overflow-x:auto}"
      "</style></head><body>")
    w("<h1>Constellation status</h1>")
    w('<p class=mut>Rendered %s. Auto-refreshes every 5 min. This page is a projection of the '
      'underlying components, not an authority; if it is stale or a section is unavailable, that is an '
      'interface failure, not a change in product truth.</p>' % E(s["rendered_at"]))

    # Layer 1
    w("<h2 id=attention>1. Current attention</h2>")
    cls, text = {
        "attention_only_clear": ("warn", "Attention-only clear at render time. %s." % st["reason"]),
        "attention": ("bad", "Attention: %s." % st["reason"]),
        "unknown": ("warn", "Attention state unknown: %s." % st["reason"]),
    }[st["state"]]
    w('<p class="banner %s">%s</p>' % (cls, E(text)))
    if st.get("observation_issues") and st["state"] == "attention":
        w('<p class=warn>Observation confidence reduced: %s</p>' % E("; ".join(st["observation_issues"])))
    for advisory in st.get("advisories", []):
        w('<p class=warn>Advisory: %s</p>' % E(advisory))
    if att.get("available") and not att["current"]:
        w('<p class=warn>%s: %s</p>' % (E(att["presentation"]), E(att["stale_reason"])))
    elif att.get("available"):
        w('<p class=mut>Evaluator report for <code>%s</code> evaluated %s (%s ago)%s; %d condition(s) pending below their persistence bound.</p>' % (
            E(att["site"]), E(att["evaluated_at"] or "?"), E(human(att["age_seconds"])),
            ", dry run" if att["dry_run"] else "", len(att["pending"])))
        if att["active"]:
            w('<div class=tw><table><tr><th>Severity<th>Condition<th>Since<th>Runbook</tr>')
            for c in att["active"]:
                rb = c["runbook"]
                if rb and rb["url"]:
                    link = '<a href="%s">%s#%s</a>' % (E(rb["url"], True), E(rb["document"]), E(rb["anchor"]))
                elif rb:
                    link = "<code>%s#%s</code>" % (E(rb["document"]), E(rb["anchor"]))
                else:
                    link = '<span class=mut>none registered</span>'
                w("<tr><td class=bad>%s<td><code>%s</code><br><span class=mut>%s</span><td>%s<td>%s</tr>" % (
                    E(c["severity"]), E(c["id"] or ""), E(c["note"] or ""), E(c["since"] or "?"), link))
            w("</table></div>")
    else:
        w(_na(att))
    w("<h3>Host posture</h3>")
    if hp.get("available"):
        c2 = {"healthy": "ok", "degraded": "bad", "unknown": "warn"}.get(hp["aggregate_state"], "warn")
        w('<p>Aggregate: <strong class="%s">%s</strong>, generated %s (%s ago)%s.</p>' % (
            c2, E(str(hp["aggregate_state"])), E(hp["generated_at"]), E(human(hp["age_seconds"])),
            "" if hp["fresh"] else ' <span class=warn>(%s)</span>' % E(hp["stale_reason"])))
        if hp["components"]:
            w("<div class=tw><table><tr><th>Component<th>State<th>Mode<th>Note</tr>")
            for c in hp["components"]:
                note = c.get("reason") or c.get("display_name") or ""
                w("<tr><td><code>%s</code><td>%s<td>%s<td>%s</tr>" % (
                    E(str(c["id"])), E(str(c["state"])), E(str(c["mode"] or "")), E(str(note))))
            w("</table></div>")
    else:
        w(_na(hp))

    # Layer 2
    w("<h2 id=support>2. Support and disposition</h2><h3>Watchers (NQ instances)</h3>")
    wt = sup["watchers"]
    if wt.get("available"):
        w("<p class=mut>NQ snapshot generated %s (%s ago).</p>" % (E(wt["generated_at"] or "?"), E(human(wt["age_seconds"]))))
        w("<div class=tw><table><tr><th>Instance<th>Condition<th>Disposition<th>Observed<th>Summary</tr>")
        for i in wt["watchers"]:
            if not i["evaluations"]:
                w("<tr><td><code>%s</code><td colspan=4 class=mut>no evaluations (%s)</tr>" % (E(str(i["instance"])), E(str(i["code"]))))
            for e in i["evaluations"]:
                c3 = "bad" if e["state"] == "present" else ("warn" if e["stale"] or e["state"] != "explicitly_absent" else "ok")
                w("<tr><td><code>%s</code><td>%s<td class=%s>%s<td>%s (%s ago)%s<td>%s</tr>" % (
                    E(str(i["instance"])), E(str(e["condition"])), c3, E(str(e["state"]).replace("_", " ")),
                    E(str(e["observed_at"])), E(human(e["observed_age_seconds"])),
                    " <span class=warn>stale</span>" if e["stale"] else "", E(str(e["summary"] or ""))))
        w("</table></div>")
    else:
        w(_na(wt))
    w("<h3>Saved checks</h3>")
    sc = sup["saved_checks"]
    if sc.get("available"):
        w("<p class=mut>Run %s generated %s (%s ago)%s.</p>" % (
            E(str(sc["run_id"])), E(sc["generated_at"] or "?"), E(human(sc["age_seconds"])),
            "" if sc["current"] else "; <span class=warn>%s</span>" % E(sc["stale_reason"])))
        w("<div class=tw><table><tr><th>Check<th>Outcome<th>Source observed</tr>")
        for r in sc["results"]:
            c4 = {"passed": "ok", "failed": "bad"}.get(r["outcome"], "warn")
            extra = " (%s)" % r["refusal_reason"] if r["refusal_reason"] else ""
            w("<tr><td><code>%s</code><td class=%s>%s%s<td>%s</tr>" % (
                E(str(r["reference"])), c4, E(str(r["outcome"] or "no result")), E(extra), E(str(r["source_observed_at"]))))
        w("</table></div>")
    else:
        w(_na(sc))
    w("<h3>Nightshift observation cycles</h3>")
    ns = sup["nightshift"]
    if ns.get("available"):
        w("<p>Site: <code>%s</code></p>" % E(ns["site"]))
        lc = ns["last_closed"]
        if lc:
            when = ("%s ago (%s)" % (human(lc["age_seconds"]), lc["updated_at"]) if lc["current"]
                    else "%s: %s" % (lc["presentation"], lc["reason"]))
            if lc["presentation"] == "STALE":
                when += " (status %s)" % lc["status"]
            w('<p>Last closed cycle: %s' % E(when))
            if "attention" in lc:
                w("; attention class <code>%s</code> / <code>%s</code>" % (
                    E(str(lc["attention"]["class"])), E(str(lc["attention"]["reason_code"]))))
            w(".</p>")
        else:
            w("<p class=warn>No closed cycle recorded.</p>")
        nw = ns["newest"]
        if nw and nw["current"]:
            w("<p class=mut>Newest cycle: status %s, %s ago.</p>" % (E(nw["status"]), E(human(nw["age_seconds"]))))
    else:
        w(_na(ns))
    if att.get("current"):
        w("<h3>Evaluator inputs</h3><div class=tw><table><tr><th>Input<th>Kind<th>Currentness<th>Note</tr>")
        for i in att["inputs"]:
            c5 = "ok" if i["status"] == "ok" else "warn"
            w("<tr><td><code>%s</code><td>%s<td class=%s>%s<td>%s</tr>" % (
                E(str(i["label"])), E(str(i["kind"])), c5, E(str(i["status"]).replace("_", " ")), E(str(i["error"] or ""))))
        w("</table></div>")
        if att["unresolved_deliveries"]:
            w("<p class=warn>%d notification delivery(ies) unresolved.</p>" % att["unresolved_deliveries"])

    # Layer 3
    w("<h2 id=provenance>3. Evidence and provenance</h2><div class=tw><table>")

    def row(k, v):
        w("<tr><th>%s<td><code>%s</code></tr>" % (E(k), E(str(v)) if v is not None else "<span class=mut>unavailable</span>"))
    row("Status artifact id", prov["status_artifact_id"])
    row("Host posture generated_at", prov["posture_generated_at"])
    row("NQ snapshot generated_at", prov["nq_snapshot_generated_at"])
    row("NQ evaluation through sequence", prov["nq_evaluation_through_sequence"])
    store = prov["nq_store"]
    row("NQ store", None if store is None else "database %s: schema_version %s" % (store.get("state"), store.get("schema_version")))
    row("NQ store genesis", None if store is None else (store.get("genesis") or "not exposed by status export"))
    row("Nightshift last closed cycle id", prov["nightshift_cycle_id"])
    row("Attention policy digest", prov["attention_policy_digest"])
    row("Saved-check run id", prov["saved_check_run_id"])
    for r in prov["saved_check_evaluations"]:
        row("Saved check %s" % r["reference"], "%s | definition %s" % (r["evaluation_id"], r["definition_digest"] or "unavailable"))
    w("</table></div>")
    if prov["unavailable"]:
        w("<p class=warn>Unavailable inputs: %s.</p>" % E("; ".join("%s (%s)" % kv for kv in prov["unavailable"].items())))

    # Layer 4
    w("<h2 id=substrate>4. Raw substrate</h2><div class=tw><table>")
    b = sub["builds"]
    if b.get("available"):
        for name, v in b["binaries"].items():
            w("<tr><th>%s<td>%s</tr>" % (E(name), "<code>%s</code>" % E(v["text"]) if v.get("available") else '<span class=na>unavailable: %s</span>' % E(v.get("reason", ""))))
        for name, v in b["packages"].items():
            w("<tr><th>package %s<td>%s</tr>" % (E(name), "<code>%s</code>" % E(v["version"]) if v.get("available") else '<span class=na>unavailable: %s</span>' % E(v.get("reason", ""))))
    else:
        w("<tr><td>%s</tr>" % _na(b))
    t = sub["tls"]
    if t.get("available"):
        w("<tr><th>TLS %s<td>expires %s (%d days)</tr>" % (E(t["host"]), E(t["not_after"]), t["days_remaining"]))
    else:
        w("<tr><th>TLS<td>%s</tr>" % _na(t))
    w("<tr><th>Rendered at<td><code>%s</code></tr></table></div>" % E(s["rendered_at"]))
    w("<p class=mut>Machine-readable: <a href=status.json>status.json</a> (schema <code>%s</code>).</p>" % SCHEMA)
    w("</body></html>\n")
    return "".join(out)


# ---------------------------------------------------------------- projection

def build_projection(path, s, now):
    if os.path.exists(path):
        os.unlink(path)
    con = sqlite3.connect(path)
    try:
        con.executescript("""
        CREATE TABLE current_attention(condition_id TEXT, rule TEXT, severity TEXT, active INTEGER, since TEXT, last_seen TEXT, runbook TEXT, note TEXT, projected_at TEXT NOT NULL);
        CREATE TABLE watchers(instance TEXT, condition_name TEXT, state TEXT, observed_at TEXT, observed_age_seconds INTEGER, stale INTEGER, evaluation_id TEXT, summary TEXT, projected_at TEXT NOT NULL);
        CREATE TABLE saved_checks(reference TEXT, evaluation_id TEXT, outcome TEXT, refusal_reason TEXT, source_observed_at TEXT, definition_digest TEXT, run_generated_at TEXT, projected_at TEXT NOT NULL);
        CREATE TABLE nightshift_cycles(which TEXT, cycle_id TEXT, status TEXT, updated_at TEXT, age_seconds INTEGER, attention_class TEXT, attention_reason TEXT, projected_at TEXT NOT NULL);
        CREATE TABLE host_posture(artifact_id TEXT, aggregate_state TEXT, generated_at TEXT, fresh_until TEXT, fresh INTEGER, component_id TEXT, component_state TEXT, component_mode TEXT, projected_at TEXT NOT NULL);
        CREATE TABLE installed_builds(name TEXT, kind TEXT, version_text TEXT, available INTEGER, reason TEXT, projected_at TEXT NOT NULL);
        """)
        p = iso(now)
        att = s["attention"]["report"]
        if att.get("available"):
            for c in att["active"] + att["pending"]:
                rb = c["runbook"]
                con.execute("INSERT INTO current_attention VALUES(?,?,?,?,?,?,?,?,?)", (
                    c["id"], c["rule"], c["severity"], 1 if c in att["active"] else 0, c["since"],
                    c["last_seen"], rb and "%s#%s" % (rb["document"], rb["anchor"]), c["note"], p))
        wt = s["support"]["watchers"]
        if wt.get("available"):
            for i in wt["watchers"]:
                for e in i["evaluations"]:
                    con.execute("INSERT INTO watchers VALUES(?,?,?,?,?,?,?,?,?)", (
                        i["instance"], e["condition"], e["state"], e["observed_at"],
                        e["observed_age_seconds"], int(e["stale"]), e["evaluation_id"], e["summary"], p))
        sc = s["support"]["saved_checks"]
        if sc.get("available"):
            for r in sc["results"]:
                con.execute("INSERT INTO saved_checks VALUES(?,?,?,?,?,?,?,?)", (
                    r["reference"], r["evaluation_id"], r["outcome"], r["refusal_reason"],
                    r["source_observed_at"], r["definition_digest"], sc["generated_at"], p))
        ns = s["support"]["nightshift"]
        if ns.get("available"):
            lc = ns["last_closed"]
            if lc and "cycle_id" in lc:
                con.execute("INSERT INTO nightshift_cycles VALUES(?,?,?,?,?,?,?,?)", (
                    "last_closed", lc["cycle_id"], "closed", lc["updated_at"], lc["age_seconds"],
                    lc["attention"]["class"], lc["attention"]["reason_code"], p))
            nw = ns["newest"]
            if nw and "cycle_id" in nw:
                con.execute("INSERT INTO nightshift_cycles VALUES(?,?,?,?,?,?,?,?)", (
                    "newest", nw["cycle_id"], nw["status"], nw["updated_at"], nw["age_seconds"],
                    nw["attention"]["class"], nw["attention"]["reason_code"], p))
        hp = s["attention"]["host_posture"]
        if hp.get("available"):
            for c in hp["components"] or [{"id": None, "state": None, "mode": None}]:
                con.execute("INSERT INTO host_posture VALUES(?,?,?,?,?,?,?,?,?)", (
                    hp["artifact_id"], hp["aggregate_state"], hp["generated_at"], hp["fresh_until"],
                    int(hp["fresh"]), c["id"], c["state"], c["mode"], p))
        b = s["substrate"]["builds"]
        if b.get("available"):
            for n, v in b["binaries"].items():
                con.execute("INSERT INTO installed_builds VALUES(?,?,?,?,?,?)", (
                    n, "binary", v.get("text"), int(bool(v.get("available"))), v.get("reason"), p))
            for n, v in b["packages"].items():
                con.execute("INSERT INTO installed_builds VALUES(?,?,?,?,?,?)", (
                    n, "package", v.get("version"), int(bool(v.get("available"))), v.get("reason"), p))
        con.commit()
    finally:
        con.close()
    os.chmod(path, 0o644)


def write_atomic(dirpath, name, data, mode=0o644):
    fd, tmp = tempfile.mkstemp(prefix="." + name + ".", dir=dirpath)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, os.path.join(dirpath, name))
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--site", action="append", help="single configured evaluator site")
    ap.add_argument("--out", default="/var/www/constellation-status")
    ap.add_argument("--posture-root", default="/var/lib/constellation-host-posture/status")
    ap.add_argument("--nq-config", default="/etc/nq/nqd-ops.toml")
    ap.add_argument("--saved-checks", default="/var/lib/nq-ops-results/latest.json")
    ap.add_argument("--attention-dir", default="/var/lib/constellation-attention",
                    help="directory holding report.json and state.json (the evaluator's state_path directory)")
    ap.add_argument("--nightshift-db", default="/var/lib/constellation-nightshift-observation/nightshift.sqlite")
    ap.add_argument("--tls-host", default="status.example.invalid")
    ap.add_argument("--tls-connect", default="127.0.0.1:443")
    ap.add_argument("--no-tls", action="store_true")
    ap.add_argument("--runbook-url-cartography", default="")
    ap.add_argument("--runbook-url-monitor", default="")
    ap.add_argument("--report-max-age", type=int, default=900)
    ap.add_argument("--saved-max-age", type=int, default=1800)
    ap.add_argument("--watcher-max-age", type=int, default=600)
    ap.add_argument("--nightshift-max-age", type=int, default=3600)
    ap.add_argument("--now", default=None, help="RFC3339 override (tests)")
    a = ap.parse_args(argv)
    if not a.site or len(a.site) != 1 or not a.site[0].strip():
        ap.error("status rendering requires exactly one explicit --site")
    a.site = a.site[0]
    now = parse_ts(a.now) if a.now else dt.datetime.now(dt.timezone.utc).timestamp()
    if now is None:
        ap.error("--now is not RFC3339")

    status = build_status(a, now)
    os.makedirs(a.out, exist_ok=True)
    TIMINGS["render_started_at"] = iso(time.time())
    tmpdb = os.path.join(a.out, ".projection.sqlite.%d" % os.getpid())
    try:
        build_projection(tmpdb, status, now)
        os.replace(tmpdb, os.path.join(a.out, "projection.sqlite"))
    except Exception as e:  # projection failure must not block the page
        if os.path.exists(tmpdb):
            os.unlink(tmpdb)
        status["projection_error"] = "%s: %s" % (type(e).__name__, e)
    write_atomic(a.out, "status.json", (json.dumps(status, indent=1, sort_keys=True) + "\n").encode())
    TIMINGS["rendered_at"] = iso(time.time()); TIMINGS["schema"] = "constellation.status_site_render_timings.v1"
    write_atomic(a.out, "render-timings.json", (json.dumps(TIMINGS, sort_keys=True) + "\n").encode())
    write_atomic(a.out, "index.html", render_html(status).encode())
    return 0


if __name__ == "__main__":
    sys.exit(main())
