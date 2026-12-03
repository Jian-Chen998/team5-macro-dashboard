#!/usr/bin/env python3
"""Convert other teams' outputs into the dashboard's CSV format. Standard library only.

    python adapters/convert.py team2 <dashboard_result.json> -o inputs/allocation.csv
    python adapters/convert.py team3 <run_dir> -o inputs/funds.csv

Team 2 input follows docs/team5_interface.md (dashboard-result/1).
Team 3 input follows docs/OUTPUT_CONTRACT.md (version 1.3 or later). The benchmark
comparison (the Benchmark model, and benchmark_id, active_return, tracking_error,
information_ratio and n_obs_relative in performance.csv) is read when present, from 1.5 on,
as are the Sharpe ratio's interval (sharpe_ci_low, sharpe_ci_high) and series.csv.
Team 2's efficient frontier (the `frontier` block) is read when the result has one.

No model logic lives here. Values pass through unchanged, except Team 3's correlation
for bond funds, which the contract defines as sign(beta) * sqrt(r2).

Nothing is written until the whole input passes these checks: one run and one release;
no repeated asset, record or row IDs; units as Team 2 declares them, and numbers within
LIMITS, which catch values given in percent instead of decimals; numbers written in full
and finite; and every coefficient of each successful fit. Team 3's series.csv and
run_manifest.json may be absent; when the manifest is there, the files must match its run,
release and row counts. The output replaces any earlier file in one step, next to a
manifest (<output name>.manifest.json) with the input files' SHA-256, the run and release,
this converter's SHA-256 and commit, and the run details the team recorded.
"""
import argparse
import csv
import hashlib
import io
import json
import math
import os
import re
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path

HEADER = ["date", "entity", "metric", "value", "unit", "release_id", "data_status", "validated"]
ALLOWED_STATUS = {"real", "synthetic", "placeholder", "mixed", "hypothetical"}
EQUITY_MODELS = ("CAPM", "FF3", "Carhart4")
BOND_MODEL = "EquityBeta"
BENCH_MODEL = "Benchmark"
# The terms each of Team 3's models estimates. A fit with status ok must have every one.
MODEL_TERMS = {"CAPM": ("alpha", "mkt_rf"), "FF3": ("alpha", "mkt_rf", "smb", "hml"),
               "Carhart4": ("alpha", "mkt_rf", "smb", "hml", "mom"), BOND_MODEL: ("alpha", "mkt_rf"),
               BENCH_MODEL: ("alpha", "benchmark")}
# performance.csv columns against the benchmark proxy (contract 1.5, section 10), with the dashboard unit
RELATIVE = (("benchmark_id", "text"), ("active_return", "decimal"), ("tracking_error", "decimal"),
            ("information_ratio", "ratio"), ("n_obs_relative", "count"))
# Used when --windows is not given; windows missing from the run are skipped. "common" is
# Team 3's common estimation window (2017-06..2026-06), the same months for every fund.
DEFAULT_WINDOWS = ("full", "common", "t36_now", "t36_1y")
SHARPE_CI = (("sharpe_ci_low", "ratio"), ("sharpe_ci_high", "ratio"))
# Columns each Team 3 file must have, checked even when the file has no rows.
FIT_COLUMNS = ("entity_id", "model", "window_id", "status", "status_reason", "r2", "nobs", "end_period",
               "data_status", "proxy_obs", "release_id")
COEF_COLUMNS = ("entity_id", "model", "window_id", "term", "estimate", "t_stat")
PERF_COLUMNS = ("entity_id", "window_id", "status", "end_period", "ann_return", "ann_vol", "sharpe",
                "data_status", "release_id")
SERIES_COLUMNS = ("entity_id", "model", "window_id", "period", "excess_return", "fitted")
TEAM3_FILES = ("fit_stats.csv", "coefficients.csv", "performance.csv", "series.csv")
# Units Team 2 may declare (suite.units, and unit in each scenario change) for the fields read here.
# Any other unit, such as percent, stops the conversion: the dashboard expects decimals.
TEAM2_UNITS = {"weights": {"decimal"},
               "expected_return": {"decimal", "annual_decimal", "annual_arithmetic_decimal"},
               "volatility": {"decimal", "annual_decimal"},
               "volatility_contributions": {"decimal", "annual_decimal"},
               "risk_shares": {"fraction"},
               "delta": {"decimal", "annual_decimal", "decimal_difference"}}
CHANGE_UNITS = {"decimal", "annual_decimal", "decimal_difference", "decimal_weight"}
NUMERIC_UNITS = {"decimal", "decimal_monthly", "fraction", "beta", "t", "ratio", "count"}
# Wide limits for numbers in decimals, matched on the end of the metric name. A number outside its
# limits is almost surely in percent (or another unit), so the conversion stops. Ratios, betas and
# t statistics have no limit, only the finite-number check.
LIMITS = ((".weight", -1.5, 1.5), (".expected_return", -1.0, 1.0), (".volatility", 0.0, 1.0),
          (".vol_contribution", -1.0, 1.0), (".risk_share", -2.0, 2.0),
          (".alpha.estimate", -0.05, 0.05), (".series.excess_return", -1.0, 1.0), (".series.fitted", -1.0, 1.0),
          (".perf.ann_return", -1.0, 1.0), (".perf.active_return", -1.0, 1.0),
          (".perf.ann_vol", 0.0, 1.0), (".perf.tracking_error", 0.0, 1.0),
          (".r2", -0.01, 1.000001), (".correlation", -1.0, 1.0))
# A number written in full: digits with an optional sign, point and exponent. No spaces, no words
# such as inf or nan, nothing after the number ("0.10oops").
NUMBER = re.compile(r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")


class ConvertError(Exception):
    """The input does not match the documented format."""


def _status(value, where):
    if value not in ALLOWED_STATUS:
        raise ConvertError(f"{where}: unknown data_status {value!r}")
    return value


def _flag(validated):
    return "TRUE" if validated else "FALSE"


def _text(value):
    return "" if value is None else str(value)


def _is_number(value):
    """A finite JSON number (true and false do not count)."""
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _finite(value, where):
    """The value as a float if it is a finite number written in full; otherwise an error."""
    ok = NUMBER.fullmatch(value) is not None if isinstance(value, str) else _is_number(value)
    number = float(value) if ok else math.nan
    if not math.isfinite(number):    # also "1e999", which reads as infinity
        raise ConvertError(f"{where}: {value!r} is not a finite number")
    return number


def _unique(values, what):
    seen, repeated = set(), []
    for value in values:
        if value in seen and value not in repeated:
            repeated.append(value)
        seen.add(value)
    if repeated:
        raise ConvertError(f"{what} repeated: {repeated[:5]}")


def _values_of(obj, key):
    """Every value stored under key anywhere in a JSON document."""
    found, stack = [], [obj]
    while stack:
        item = stack.pop()
        if isinstance(item, dict):
            if key in item:
                found.append(item[key])
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)
    return found


def _describe_changes(changes, names=None):
    parts = []
    for c in changes or []:
        asset = (names or {}).get(c.get("asset_id", ""), c.get("asset_id", ""))
        if c.get("field") == "expected_returns" and _is_number(c.get("delta")):
            parts.append(f"{asset} expected return {c['delta'] * 100:+.2f} pp")
        elif c.get("field") == "upper_bounds" and _is_number(c.get("new")):
            parts.append(f"{asset} cap {c['new'] * 100:.2f}%")
        else:
            parts.append(f"{asset} {c.get('field', 'change')}")
    return "; ".join(parts)


def _check_rows(rows, who):
    """The last check before anything is written: there are rows, they share one release, no row
    appears twice, and every number is finite, written in full and within its LIMITS."""
    if not rows:
        raise ConvertError(f"{who}: nothing to convert")
    releases = sorted({row[5] for row in rows})
    if len(releases) != 1 or not releases[0]:
        raise ConvertError(f"{who}: the rows must share one release_id; found {releases}")
    seen = set()
    for date, entity, metric, value, unit, *_ in rows:
        if (date, entity, metric) in seen:
            raise ConvertError(f"{who}: {entity} {metric} {date} appears twice")
        seen.add((date, entity, metric))
        if unit not in NUMERIC_UNITS:
            continue
        number = _finite(value, f"{who}: {entity} {metric}")
        if unit == "count" and (number < 0 or number != int(number)):
            raise ConvertError(f"{who}: {entity} {metric} is {value!r}, not a count")
        for suffix, low, high in LIMITS:
            if metric.endswith(suffix):
                if not low <= number <= high:
                    raise ConvertError(f"{who}: {entity} {metric} is {value!r}, outside {low} to {high}. "
                                       f"It should be in {unit}; is it in percent?")
                break


def _check_team2(result, suite, source, asset_ids, records):
    """Team 2 checks before any row is made: unique IDs, one release, declared units, record shapes."""
    if not isinstance(asset_ids, list) or not asset_ids or not all(isinstance(a, str) and a for a in asset_ids):
        raise ConvertError("Team 2: suite.asset_ids must be a list of asset IDs")
    _unique(asset_ids, "Team 2: asset_id")
    if not all(isinstance(r, dict) and isinstance(r.get("record_id"), str) and r["record_id"] for r in records):
        raise ConvertError("Team 2: every record needs a record_id")
    _unique([r["record_id"] for r in records], "Team 2: record_id")
    if not source.get("release_id"):
        raise ConvertError("Team 2: source.release_id is missing")
    releases = sorted({str(v) for v in _values_of(result, "release_id") if v is not None})
    if len(releases) > 1:
        raise ConvertError(f"Team 2: the result mixes releases {releases}; convert one run at a time")
    units = suite.get("units")
    if units is not None and not isinstance(units, dict):
        raise ConvertError("Team 2: suite.units must be an object")
    for field, allowed in TEAM2_UNITS.items():
        if units and field in units and units[field] not in allowed:
            raise ConvertError(f"Team 2: suite.units gives {field} in {units[field]!r}; "
                               f"the dashboard needs {' or '.join(sorted(allowed))}")
    for record in records:
        rec = record["record_id"]
        metrics, changes = record.get("metrics"), record.get("changes")
        if metrics is not None and not isinstance(metrics, dict):
            raise ConvertError(f"Team 2: {rec}.metrics must be an object")
        if not isinstance(record.get("metadata") or {}, dict):
            raise ConvertError(f"Team 2: {rec}.metadata must be an object")
        if (metrics or {}).get("asset_ids") not in (None, asset_ids):
            raise ConvertError(f"Team 2: {rec} lists its assets in a different order or set than suite.asset_ids")
        if record.get("status") == "success" and (record.get("weights") is None or not metrics
                                                  or metrics.get("expected_return") is None
                                                  or metrics.get("volatility") is None):
            raise ConvertError(f"Team 2: {rec} succeeded but has no weights, expected return or volatility")
        if changes is not None and not (isinstance(changes, list) and all(isinstance(c, dict) for c in changes)):
            raise ConvertError(f"Team 2: {rec}.changes must be a list of objects")
        for change in changes or []:
            if change.get("unit") is not None and change["unit"] not in CHANGE_UNITS:
                raise ConvertError(f"Team 2: a change in {rec} is in {change['unit']!r}; the dashboard needs decimals")
            for field in ("old", "new", "delta"):
                if change.get(field) is not None and not _is_number(change[field]):
                    raise ConvertError(f"Team 2: a change in {rec} has {field} {change[field]!r}, not a finite number")


def convert_team2(result, validated=False, info=None):
    """dashboard-result/1 -> rows. Calculation fields are decimals, so nothing is rescaled.
    If info is a dict, it receives the run details for the manifest."""
    if not isinstance(result, dict) or result.get("schema_version") != "dashboard-result/1":
        raise ConvertError("Team 2: expected schema_version dashboard-result/1")
    if result.get("status") not in ("success", "partial_failure"):
        raise ConvertError(f"Team 2: result status is {result.get('status')!r}, nothing to show")
    try:
        suite, source = result["suite"], result["source"]
        asset_ids = suite["asset_ids"]
        records = [suite["reference"], suite["baseline_solution"], *suite["scenarios"]]
        release = source.get("release_id")
        source_status = _status(source["data_status"], "Team 2 source")
    except (KeyError, TypeError, AttributeError) as exc:
        raise ConvertError(f"Team 2: missing or malformed field {exc}") from exc
    _check_team2(result, suite, source, asset_ids, records)

    # Readable asset names come from Team 2's own source metadata (the label of each asset class).
    names = {a["asset_id"]: a["jpm_label"] for a in source.get("assets") or []
             if isinstance(a, dict) and a.get("asset_id") in asset_ids and a.get("jpm_label")}
    rows = [["", f"alloc/{asset}", "name", label, "text", _text(release), source_status, _flag(validated)]
            for asset, label in names.items()]
    for record in records:
        rec = record["record_id"]
        role = record.get("role")
        # Dates stay blank unless the record has its own. A CME date is never used for the reference.
        date = ""
        status = source_status
        if role == "source_reference":
            meta = record.get("metadata") or {}
            date = _text(meta.get("as_of"))
            status = _status(meta.get("data_status", source_status), "Team 2 reference")
        elif role == "scenario_target":
            status = _status(record.get("data_status", "hypothetical"), "Team 2 scenario")

        def add(entity, metric, value, unit):
            if value is not None:   # missing stays missing, never zero
                if unit != "text" and not _is_number(value):
                    raise ConvertError(f"Team 2: {rec}.{metric} for {entity} is {value!r}, not a finite number")
                rows.append([date, entity, f"{rec}.{metric}", value, unit, _text(release), status, _flag(validated)])

        add("alloc/portfolio", "status", record.get("status"), "text")
        if role == "scenario_target":
            add("alloc/portfolio", "change", _describe_changes(record.get("changes"), names) or None, "text")
        metrics = record.get("metrics") or {}
        add("alloc/portfolio", "expected_return", metrics.get("expected_return"), "decimal")
        add("alloc/portfolio", "volatility", metrics.get("volatility"), "decimal")
        vectors = (("weight", record.get("weights"), "decimal"),
                   ("vol_contribution", metrics.get("volatility_contributions"), "decimal"),
                   ("risk_share", metrics.get("risk_shares"), "fraction"))
        for name, vector, unit in vectors:
            if vector is None:
                continue
            if not isinstance(vector, list) or len(vector) != len(asset_ids):
                raise ConvertError(f"Team 2: {rec}.{name} does not match asset_ids")
            for asset, value in zip(asset_ids, vector):
                add(f"alloc/{asset}", name, value, unit)
    rows += _frontier_rows(result.get("frontier"), release, source_status, validated)
    _check_rows(rows, "Team 2")
    if info is not None:
        info.update(run_id=result.get("result_id"), release_id=release,
                    upstream={"result_id": result.get("result_id"), "status": result.get("status"),
                              "validation_status": result.get("validation_status"),
                              "provenance": suite.get("provenance"), "units": suite.get("units")})
    return rows


def _frontier_rows(frontier, release, status, validated):
    """Team 2's frontier scan under the baseline assumptions. Failed points keep their status
    and have no numbers, so the drawn line breaks there (team5_interface.md)."""
    if not isinstance(frontier, dict):
        return []
    gmv, points = frontier.get("gmv") or {}, frontier.get("points") or []
    if not isinstance(gmv, dict) or not isinstance(points, list) or not all(isinstance(p, dict) for p in points):
        raise ConvertError("Team 2: frontier.gmv must be an object and frontier.points a list of objects")
    rows = []

    def add(metric, value, unit):
        if value is not None:
            if unit != "text" and not _is_number(value):
                raise ConvertError(f"Team 2: frontier {metric} is {value!r}, not a finite number")
            rows.append(["", "alloc/frontier", metric, value, unit, _text(release), status, _flag(validated)])

    add("scan.status", frontier.get("status"), "text")
    if gmv.get("status") == "success":
        add("gmv.expected_return", gmv.get("expected_return"), "decimal")
        add("gmv.volatility", gmv.get("volatility"), "decimal")
    for i, point in enumerate(points, 1):
        key = f"p{i:02d}"
        add(f"{key}.status", point.get("status"), "text")
        if point.get("status") == "success":
            add(f"{key}.expected_return", point.get("expected_return"), "decimal")
            add(f"{key}.volatility", point.get("volatility"), "decimal")
    return rows


def _read_csv(path, columns):
    """A run file's rows. Its header must have the columns even when there are no rows."""
    if not path.is_file():
        raise ConvertError(f"Team 3: {path.name} not found in the run folder")
    with path.open(newline="", encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        header = reader.fieldnames
    if not header:
        raise ConvertError(f"Team 3: {path.name} is empty; even with no rows it needs its header")
    missing = sorted(set(columns) - set(header))
    if missing:
        raise ConvertError(f"Team 3: {path.name} has no column {missing}; contract 1.3 or later is required")
    for number, row in enumerate(rows, 1):
        if None in row or None in row.values():
            raise ConvertError(f"Team 3: {path.name} row {number} does not have one value for each column")
    return rows


def _team3_run(run_dir, tables):
    """One run and one release in all files. When the run has run_manifest.json, the files must match
    its run, release and row counts. Returns (run_id, release_id, manifest or None)."""
    releases = sorted({r["release_id"] for name in ("fit_stats.csv", "performance.csv") for r in tables[name]})
    if len(releases) != 1 or not releases[0]:
        raise ConvertError(f"Team 3: fit_stats.csv and performance.csv must have one release_id; found {releases}")
    runs = sorted({r["run_id"] for rows in tables.values() for r in rows if "run_id" in r})
    if len(runs) > 1 or "" in runs:
        raise ConvertError(f"Team 3: the files come from different runs {runs}; use one run folder as Team 3 wrote it")
    run_id, manifest = (runs[0] if runs else None), None
    path = run_dir / "run_manifest.json"
    if path.is_file():
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ConvertError(f"Team 3: run_manifest.json cannot be read ({exc})") from exc
        if not isinstance(manifest, dict):
            raise ConvertError("Team 3: run_manifest.json must be an object")
        listed_run = manifest.get("run_id")
        if listed_run is not None and run_id is not None and listed_run != run_id:
            raise ConvertError(f"Team 3: the files are from run {run_id}, but run_manifest.json is from {listed_run}")
        run_id = run_id or listed_run
        release = manifest.get("release")
        listed_release = release.get("release_id") if isinstance(release, dict) else None
        if listed_release is not None and listed_release != releases[0]:
            raise ConvertError(f"Team 3: the files use release {releases[0]}, "
                               f"but run_manifest.json says {listed_release}")
        outputs = manifest.get("outputs") if isinstance(manifest.get("outputs"), dict) else {}
        for name in TEAM3_FILES:
            listed = outputs.get(name)
            if not isinstance(listed, dict) or "rows" not in listed:
                continue
            if name not in tables:
                raise ConvertError(f"Team 3: run_manifest.json lists {name}, but the run folder does not have it")
            if len(tables[name]) != listed["rows"]:
                raise ConvertError(f"Team 3: {name} has {len(tables[name])} rows, but run_manifest.json says "
                                   f"{listed['rows']}; are the files from the same run?")
    return run_id, releases[0], manifest


def _manifest_summary(manifest):
    """What the converted file keeps of Team 3's run manifest: the run, engine, release and row
    counts, without local folder paths."""
    keep = ("run_id", "created_at_utc", "engine", "fingerprint_sha256", "release", "outputs",
            "status_counts", "data_status_counts")
    summary = {k: manifest[k] for k in keep if k in manifest}
    if isinstance(summary.get("release"), dict):
        summary["release"] = {k: v for k, v in summary["release"].items() if k != "path"}
    return summary


def _correlation(beta, r2):
    """Contract section 6: sign(beta) * sqrt(r2). r2 can be a tiny negative from rounding."""
    b, r = float(beta), max(float(r2), 0.0)
    return math.copysign(math.sqrt(r), b)


def convert_team3(run_dir, windows=None, model="Carhart4", validated=False, info=None):
    """Team 3 run folder -> rows, one window at a time (contract: always filter on window_id).
    windows=None takes DEFAULT_WINDOWS that the run has; named windows must all be present.
    If info is a dict, it receives the run details for the manifest."""
    if model not in EQUITY_MODELS:
        raise ConvertError(f"Team 3: model must be one of {EQUITY_MODELS}")
    run_dir = Path(run_dir)
    fit = _read_csv(run_dir / "fit_stats.csv", FIT_COLUMNS)
    coef = _read_csv(run_dir / "coefficients.csv", COEF_COLUMNS)
    perf = _read_csv(run_dir / "performance.csv", PERF_COLUMNS)
    series = _read_csv(run_dir / "series.csv", SERIES_COLUMNS) if (run_dir / "series.csv").is_file() else None
    if not fit:
        raise ConvertError("Team 3: fit_stats.csv has no rows")
    tables = {"fit_stats.csv": fit, "coefficients.csv": coef, "performance.csv": perf}
    if series is not None:
        tables["series.csv"] = series
    run_id, release, manifest = _team3_run(run_dir, tables)
    _unique([(r["entity_id"], r["model"], r["window_id"]) for r in fit], "Team 3: fit_stats.csv row")
    _unique([(r["entity_id"], r["window_id"]) for r in perf], "Team 3: performance.csv row")
    _unique([(r["entity_id"], r["model"], r["window_id"], r["period"]) for r in series or []], "Team 3: series.csv row")
    present = {r["window_id"] for r in fit}
    if windows is None:
        windows = tuple(w for w in DEFAULT_WINDOWS if w in present)
        if not windows:
            raise ConvertError(f"Team 3: none of the default windows {DEFAULT_WINDOWS} is in this run")
    absent = [w for w in windows if w not in present]
    if absent:
        raise ConvertError(f"Team 3: window {absent} is not in this run (found {sorted(present)})")
    # Every fund and window shown must have both its fits and its performance row.
    fit_cover = {(r["entity_id"], r["window_id"]) for r in fit if r["window_id"] in windows}
    perf_cover = {(r["entity_id"], r["window_id"]) for r in perf if r["window_id"] in windows}
    if fit_cover != perf_cover:
        raise ConvertError(f"Team 3: fit_stats.csv and performance.csv cover different funds or windows "
                           f"(only in fit_stats: {sorted(fit_cover - perf_cover)[:3]}; only in performance: "
                           f"{sorted(perf_cover - fit_cover)[:3]}); are they from the same run?")

    estimates = {}
    for r in coef:
        key = (r["entity_id"], r["model"], r["window_id"], r["term"])
        if key in estimates:
            raise ConvertError(f"Team 3: duplicate coefficient {key}")
        estimates[key] = r
    # A successful fit has every term of its model, each with a finite estimate and t statistic, and an r2.
    for r in fit:
        terms = MODEL_TERMS.get(r["model"])
        if r["status"] != "ok" or terms is None:
            continue
        key = (r["entity_id"], r["model"], r["window_id"])
        missing = [t for t in terms if (*key, t) not in estimates]
        if missing:
            raise ConvertError(f"Team 3: fit {key} has status ok but no coefficient {missing}")
        for t in terms:
            _finite(estimates[(*key, t)]["estimate"], f"Team 3: {key} {t} estimate")
            _finite(estimates[(*key, t)]["t_stat"], f"Team 3: {key} {t} t_stat")
        _finite(r["r2"], f"Team 3: {key} r2")

    rows, fitted_ok = [], {}
    for r in fit:
        win, name = r["window_id"], r["model"]
        if win not in windows or name not in (model, BOND_MODEL, BENCH_MODEL) or r["status"] == "not_applicable":
            continue
        key = (r["entity_id"], name, win)
        status = _status(r["data_status"], f"Team 3 {key}")
        entity = f"fund/{r['entity_id']}"
        prefix = f"{win}.{name}"

        def add(metric, value, unit):
            if value not in ("", None):
                rows.append([r["end_period"], entity, f"{prefix}.{metric}", value, unit, r["release_id"],
                             status, _flag(validated)])

        add("status", r["status"], "text")
        add("status_reason", r["status_reason"], "text")
        add("nobs", r["nobs"], "count")
        add("proxy_obs", r["proxy_obs"], "count")
        add("benchmark_id", r.get("benchmark_id", ""), "text")
        if r["status"] != "ok":
            continue    # no estimates exist; report as no result, not as a weak result
        if name != BENCH_MODEL:
            fitted_ok[key] = (status, r["release_id"])
        add("r2", r["r2"], "fraction")
        terms = [t for (e, m, w, t) in estimates if (e, m, w) == key]
        for term in terms:
            if name == BOND_MODEL and term == "alpha":
                continue    # contract section 6: EquityBeta's alpha must not be reported
            c = estimates[(*key, term)]
            add(f"{term}.estimate", c["estimate"], "decimal_monthly" if term == "alpha" else "beta")
            add(f"{term}.t_stat", c["t_stat"], "t")
        if name == BOND_MODEL and (*key, "mkt_rf") in estimates and r["r2"]:
            add("correlation", _correlation(estimates[(*key, "mkt_rf")]["estimate"], r["r2"]), "fraction")

    for r in perf:
        if r["window_id"] not in windows:
            continue
        key = (r["entity_id"], r["window_id"])
        status = _status(r["data_status"], f"Team 3 performance {key}")
        # Relative columns are optional (contract 1.5+); blank stays blank, as Team 3 leaves them
        # blank without a proxy or when the proxy's history is shorter than min_obs.
        for metric, unit in (("status", "text"), ("ann_return", "decimal"), ("ann_vol", "decimal"), ("sharpe", "ratio"),
                             *SHARPE_CI, *RELATIVE):
            if r.get(metric, "") != "":
                rows.append([r["end_period"], f"fund/{r['entity_id']}", f"{r['window_id']}.perf.{metric}", r[metric],
                             unit, r["release_id"], status, _flag(validated)])
    rows += _series_rows(series, windows, fitted_ok, validated)
    _check_rows(rows, "Team 3")
    if info is not None:
        info.update(run_id=run_id, release_id=release, windows=list(windows),
                    upstream=_manifest_summary(manifest) if manifest else None)
    return rows


def _series_rows(series, windows, fitted_ok, validated):
    """series.csv (contract section 9): monthly excess return and the model's fitted value, for the
    fits shown above. Only windows configured with series: true have rows (full and common)."""
    rows = []
    for r in series or []:
        key = (r["entity_id"], r["model"], r["window_id"])
        if r["window_id"] not in windows or key not in fitted_ok:
            continue
        status, release = fitted_ok[key]
        for metric in ("excess_return", "fitted"):
            if r[metric] != "":
                rows.append([r["period"], f"fund/{r['entity_id']}", f"{r['window_id']}.series.{metric}", r[metric],
                             "decimal_monthly", release, status, _flag(validated)])
    return rows


def render_rows(rows):
    """The CSV text the dashboard reads."""
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerow(HEADER)
    writer.writerows(rows)
    return buffer.getvalue()


def _write_files(files):
    """Write each (path, text) to a temporary file beside it, then move them into place. A failure
    leaves any earlier files as they were, so there is never a partly written output."""
    temps = []
    try:
        for path, text in files:
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)
            handle, temp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
            temps.append(temp)
            with os.fdopen(handle, "w", newline="", encoding="utf-8") as f:
                f.write(text)
        for temp, (path, _) in zip(temps, files):
            os.replace(temp, path)
    finally:
        for temp in temps:
            if os.path.exists(temp):
                os.unlink(temp)


def write_rows(rows, out):
    _write_files([(out, render_rows(rows))])


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _converter_version():
    """This file's SHA-256, and its git commit when it runs from a checkout."""
    here = Path(__file__).resolve()
    version = {"file": "adapters/convert.py", "sha256": _sha256(here.read_bytes()), "git_commit": None,
               "changed_since_commit": None}
    try:
        head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=here.parent, capture_output=True, text=True, timeout=10)
        if head.returncode == 0:
            version["git_commit"] = head.stdout.strip()
            changed = subprocess.run(["git", "status", "--porcelain", "--", here.name], cwd=here.parent,
                                     capture_output=True, text=True, timeout=10)
            if changed.returncode == 0:
                version["changed_since_commit"] = bool(changed.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    return version


def manifest_path(out):
    out = Path(out)
    return out.with_name(f"{out.stem}.manifest.json")


def build_manifest(team, inputs, rows, text, out, validated, info):
    """The run manifest kept beside the converted file: where every value came from."""
    return {
        "manifest": "team5-converted/1",
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "team": team,
        "run_id": info.get("run_id"),
        "release_id": info.get("release_id"),
        "options": {k: info[k] for k in ("windows", "model") if k in info},
        "team4_validated": validated,
        "converter": _converter_version(),
        "inputs": [{"file": p.name, "bytes": p.stat().st_size, "sha256": _sha256(p.read_bytes())} for p in inputs],
        "output": {"file": Path(out).name, "rows": len(rows), "sha256": _sha256(text.encode("utf-8")),
                   "data_status": sorted({r[6] for r in rows})},
        "upstream": info.get("upstream"),
    }


def _no_constant(name):
    raise ConvertError(f"Team 2: the file has {name}, which is not a number")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="team", required=True)
    t2 = sub.add_parser("team2", help="Team 2 dashboard_result.json")
    t2.add_argument("source")
    t3 = sub.add_parser("team3", help="Team 3 run folder")
    t3.add_argument("source")
    t3.add_argument("--windows", default=None,
                    help="comma-separated window_id values (default: those of %s in the run)" % ",".join(DEFAULT_WINDOWS))
    t3.add_argument("--model", default="Carhart4", choices=EQUITY_MODELS, help="model shown for equity funds")
    for p in (t2, t3):
        p.add_argument("-o", "--output", required=True)
        p.add_argument("--team4-validated", action="store_true",
                       help="only after Team 4 has checked this exact file")
    args = parser.parse_args(argv)
    info = {}
    try:
        source = Path(args.source)
        if args.team == "team2":
            result = json.loads(source.read_text(encoding="utf-8"), parse_constant=_no_constant)
            rows = convert_team2(result, args.team4_validated, info)
            inputs = [source]
        else:
            windows = tuple(w for w in args.windows.split(",") if w) if args.windows else None
            rows = convert_team3(source, windows, args.model, args.team4_validated, info)
            info["model"] = args.model
            inputs = [source / n for n in (*TEAM3_FILES, "run_manifest.json") if (source / n).is_file()]
        text = render_rows(rows)
        manifest = build_manifest(args.team, inputs, rows, text, args.output, args.team4_validated, info)
        _write_files([(args.output, text), (manifest_path(args.output), json.dumps(manifest, indent=2) + "\n")])
    except (ConvertError, OSError, ValueError, csv.Error) as exc:
        parser.exit(1, f"error: {exc}\n")
    statuses = sorted({r[6] for r in rows})
    print(f"wrote {len(rows)} rows to {args.output} and its manifest; data_status: {', '.join(statuses)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
