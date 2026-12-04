"""Team 5 macro engines: the eight risk signals of the Sep 22, 2026 strategy memo.

Two steps:

  python engines/macro_engines.py fetch --raw <folder>
      Downloads the public source files into <folder> and writes <folder>/macro_monthly.csv
      in Team 1's long format (period, series_id, value, source_id). Daily series become
      monthly averages, as Team 1's own FRED loader does. The current, unfinished month is
      left out.

  python engines/macro_engines.py build --macro <folder>/macro_monthly.csv -o <out folder>
      Computes the eight engines and writes one dashboard CSV per engine,
      <out folder>/<entity>.csv, in the dashboard's format
      (date, entity, metric, value, unit, release_id, data_status, validated).
      Load them with "Load data files" on the dashboard. It also writes
      <out folder>/signals.manifest.json: each source file's retrieval time, hash and last
      date, each signal's last month and month-to-date cutoff, the engine's hash and git
      commit, the run ID, and a fingerprint of code plus inputs. Rows are validated=TRUE
      only with --approval naming that exact fingerprint.

  Add --team1-release <release folder> to build to take stock market returns (momentum)
  from Team 1's factors_monthly.csv instead of the public French file. The release's
  MANIFEST.json must say validation_passed: true. Its release_id and data_status are
  carried into the momentum rows.

Units follow Team 1's conventions: rates, spreads and returns are decimals (0.025 = 2.5%),
the VIX is an index level, Z-scores are in standard deviations. Missing values stay
missing: nothing is filled forward or set to zero. Every row is validated=FALSE until
Team 4 has checked it.

Each engine, its source and its Z-score window are set in ENGINES below. See
engines/README.md for the reasoning behind each choice.
"""
import argparse
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import platform
import re
import subprocess
import sys
import urllib.request
import zipfile
from pathlib import Path

import pandas as pd

FRED_URL = "https://fred.stlouisfed.org/graph/fredgraph.csv?id={}"
SHILLER_PAGE = "https://shillerdata.com/"
FRENCH_URL = "https://mba.tuck.dartmouth.edu/pages/faculty/ken.french/ftp/F-F_Research_Data_Factors_CSV.zip"

# FRED series: id -> (source_id, how a month is formed)
FRED_SERIES = {
    "DGS10": "fred",         # 10-year Treasury yield, percent, daily
    "DGS2": "fred",          # 2-year Treasury yield, percent, daily
    "DFII10": "fred",        # 10-year TIPS yield, percent, daily
    "CPIAUCSL": "fred",      # headline CPI, index, monthly
    "CPILFESL": "fred",      # core CPI, index, monthly
    "VIXCLS": "fred",        # Cboe VIX, index, daily
    "THREEFYTP10": "fred",   # Kim-Wright 10-year term premium, percent, daily
    "BAA10Y": "fred",        # Moody's Baa yield minus 10-year Treasury, percent, daily
    "BAMLH0A0HYM2": "fred",  # ICE BofA US High Yield OAS, percent, daily (FRED keeps 3 years)
    "BAMLC0A0CM": "fred",    # ICE BofA US Corporate (IG) OAS, percent, daily (FRED keeps 3 years)
}
PERCENT_SERIES = {"DGS10", "DGS2", "DFII10", "THREEFYTP10", "BAA10Y", "BAMLH0A0HYM2", "BAMLC0A0CM"}

# Engine settings. window: months in the rolling Z-score window. downside: use the memo's
# downside semi-deviation instead of the usual standard deviation.
ENGINES = {
    "real_rate":    {"unit": "decimal", "window": 36,  "downside": False},
    "breakeven":    {"unit": "decimal", "window": 120, "downside": False},
    "term_premium": {"unit": "decimal", "window": 120, "downside": False},
    "erp":          {"unit": "decimal", "window": 120, "downside": False},
    "volatility":   {"unit": "index",   "window": 120, "downside": True},
    "momentum":     {"unit": "decimal", "window": 120, "downside": False},
    "yield_curve":  {"unit": "decimal", "window": 120, "downside": False},
    "credit":       {"unit": "decimal", "window": 120, "downside": False},
}
MIN_COVERAGE = 0.8  # share of a Z-score window's months that must have data
MIN_MTD_DAYS = 5    # trading days needed before a month-to-date reading is shown
# macro_mtd.csv keeps this month's daily values, so each signal can cut its inputs at one common date.
MTD_COLUMNS = ["period", "series_id", "date", "value", "source_id"]
HEADER = ["date", "entity", "metric", "value", "unit", "release_id", "data_status", "validated"]


class EngineError(Exception):
    pass


# ---------------------------------------------------------------------------
# Fetch: public sources -> macro_monthly.csv (Team 1 long format)
# ---------------------------------------------------------------------------
def _get(url, tries=3):
    for k in range(tries):
        try:
            with urllib.request.urlopen(url, timeout=120) as r:
                return r.read()
        except OSError as e:
            if k == tries - 1:
                raise EngineError(f"download failed: {url} ({e})")


def _period(ts):
    return f"{ts.year:04d}-{ts.month:02d}"


def _sha256(data):
    return hashlib.sha256(data).hexdigest()


def _now_utc():
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fred_coverage(text):
    """First and last dated observation in a FRED file, and how many there are."""
    df = pd.read_csv(io.StringIO(text))
    v = pd.to_numeric(df[df.columns[1]], errors="coerce")
    d = pd.to_datetime(df[df.columns[0]])[v.notna()]
    if d.empty:
        return {"first": None, "last": None, "count": 0}
    return {"first": d.min().strftime("%Y-%m-%d"), "last": d.max().strftime("%Y-%m-%d"), "count": int(len(d))}


def frame_coverage(frame):
    """The same for monthly rows (period, series_id, ...), one entry per series."""
    return {sid: {"first": g.period.min(), "last": g.period.max(), "count": int(len(g))}
            for sid, g in frame.groupby("series_id")}


def parse_fred(text, series_id):
    """FRED graph CSV -> monthly rows. Daily values are averaged within each month."""
    df = pd.read_csv(io.StringIO(text))
    date_col, val_col = df.columns[0], df.columns[1]
    df[val_col] = pd.to_numeric(df[val_col], errors="coerce")  # FRED writes "." for gaps
    df = df.dropna(subset=[val_col])
    df["period"] = pd.to_datetime(df[date_col]).dt.to_period("M").astype(str)
    g = df.groupby("period", as_index=False)[val_col].mean()
    g.columns = ["period", "value"]
    if series_id in PERCENT_SERIES:
        g["value"] = g["value"] / 100.0
    g["series_id"] = series_id
    g["source_id"] = "fred"
    return g[["period", "series_id", "value", "source_id"]]


def shiller_link(page_html):
    m = re.search(r'href="([^"]*/ie_data\.xls[^"]*)"', page_html)
    if not m:
        raise EngineError("could not find the ie_data.xls link on shillerdata.com")
    url = m.group(1)
    return "https:" + url if url.startswith("//") else url


DAILY_SERIES = {"DGS10", "DGS2", "DFII10", "VIXCLS", "THREEFYTP10", "BAA10Y", "BAMLH0A0HYM2", "BAMLC0A0CM"}


def parse_fred_mtd(text, series_id, current):
    """The daily values so far in the current, unfinished month, one row per day, in decimals for
    percent series. They stay daily until a signal combines them (see provisional_rows)."""
    df = pd.read_csv(io.StringIO(text))
    date_col, val_col = df.columns[0], df.columns[1]
    df[val_col] = pd.to_numeric(df[val_col], errors="coerce")
    df = df.dropna(subset=[val_col])
    d = pd.to_datetime(df[date_col])
    cur = d.dt.to_period("M").astype(str) == current
    scale = 100.0 if series_id in PERCENT_SERIES else 1.0
    return [[current, series_id, t.strftime("%Y-%m-%d"), float(v) / scale, "fred"]
            for t, v in zip(d[cur], df.loc[cur, val_col])]


def shiller_period(x):
    """Shiller writes months as decimals: 2026.01 is January and 2026.1 is October."""
    year = int(math.floor(x + 1e-9))
    month = int(round((x - year) * 100))
    if not 1 <= month <= 12:
        raise EngineError(f"Shiller file: bad date {x!r}")
    return f"{year:04d}-{month:02d}"


def parse_shiller(path):
    """Shiller ie_data.xls -> monthly CAPE rows. Dates are written as 2026.1 for October."""
    d = pd.read_excel(path, sheet_name="Data", header=None, engine="xlrd")
    hdr = next((i for i in range(min(len(d), 30)) if str(d.iat[i, 0]).strip() == "Date"), None)
    if hdr is None:
        raise EngineError("Shiller file: header row with 'Date' not found")
    cols = [str(c).strip() for c in d.iloc[hdr]]
    if "CAPE" not in cols:
        raise EngineError("Shiller file: no CAPE column")
    j = cols.index("CAPE")
    out = []
    for i in range(hdr + 1, len(d)):
        raw = d.iat[i, 0]
        try:
            x = float(raw)
        except (TypeError, ValueError):
            continue
        if math.isnan(x):
            continue
        v = pd.to_numeric(d.iat[i, j], errors="coerce")
        if pd.notna(v):
            out.append([shiller_period(x), "SHILLER_CAPE", float(v), "shiller_ie_data"])
    return pd.DataFrame(out, columns=["period", "series_id", "value", "source_id"])


def parse_french(zbytes):
    """French F-F_Research_Data_Factors -> monthly Mkt-RF and RF in decimals (monthly block only)."""
    with zipfile.ZipFile(io.BytesIO(zbytes)) as z:
        name = next(n for n in z.namelist() if n.lower().endswith(".csv"))
        text = z.read(name).decode("latin-1")
    out, header_seen = [], False
    for line in text.splitlines():
        cells = [c.strip() for c in line.split(",")]
        if not header_seen:
            header_seen = len(cells) > 1 and cells[1].lower() == "mkt-rf"
            if header_seen:
                cols = cells
            continue
        if not cells[0]:
            break  # the annual block follows a blank line
        if not re.fullmatch(r"\d{6}", cells[0]):
            break
        period = f"{cells[0][:4]}-{cells[0][4:]}"
        row = dict(zip(cols[1:], cells[1:]))
        for src, sid in (("Mkt-RF", "FF_MKT_RF"), ("RF", "FF_RF")):
            v = float(row[src])
            if v > -99.99:
                # Tagged by the file actually read: Fama-French three factors (F-F_Research_Data_Factors).
                out.append([period, sid, v / 100.0, "french_ff3_factors"])
    if not out:
        raise EngineError("French file: no monthly rows found")
    return pd.DataFrame(out, columns=["period", "series_id", "value", "source_id"])


def fetch(raw_dir, today=None):
    raw = Path(raw_dir)
    raw.mkdir(parents=True, exist_ok=True)
    today = today or dt.date.today()
    current = f"{today.year:04d}-{today.month:02d}"
    frames, mtd = [], []
    # Each raw file as downloaded (bytes unchanged), when it was retrieved, its hash and what it covers.
    files, series = {}, {}

    def keep(name, data, url):
        (raw / name).write_bytes(data)
        files[name] = {"url": url, "retrieved_at_utc": _now_utc(), "sha256": _sha256(data), "bytes": len(data)}

    for sid in FRED_SERIES:
        data = _get(FRED_URL.format(sid))
        keep(f"fred_{sid}.csv", data, FRED_URL.format(sid))
        text = data.decode("utf-8")
        frames.append(parse_fred(text, sid))
        series[sid] = {"file": f"fred_{sid}.csv", "frequency": "daily" if sid in DAILY_SERIES else "monthly",
                       **fred_coverage(text)}
        print(f"  FRED {sid}: {len(frames[-1])} months")
        if sid in DAILY_SERIES:
            mtd.extend(parse_fred_mtd(text, sid, current))
    link = shiller_link(_get(SHILLER_PAGE).decode("utf-8", "replace"))
    xls = raw / "shiller_ie_data.xls"
    keep(xls.name, _get(link), link)
    frames.append(parse_shiller(xls))
    for sid, cov in frame_coverage(frames[-1]).items():
        series[sid] = {"file": xls.name, "frequency": "monthly", **cov}
    print(f"  Shiller CAPE: {len(frames[-1])} months")
    zb = _get(FRENCH_URL)
    keep("french_factors.zip", zb, FRENCH_URL)
    frames.append(parse_french(zb))
    for sid, cov in frame_coverage(frames[-1]).items():
        series[sid] = {"file": "french_factors.zip", "frequency": "monthly", **cov}
    print(f"  French market factors: {frames[-1].period.nunique()} months")
    out = pd.concat(frames, ignore_index=True)
    out = out[out.period < current]  # the current month is not finished
    for sid, cov in frame_coverage(out).items():
        series[sid]["last_full_month"] = cov["last"]
    path = raw / "macro_monthly.csv"
    out.sort_values(["series_id", "period"]).to_csv(path, index=False)
    pd.DataFrame(mtd, columns=MTD_COLUMNS).to_csv(raw / "macro_mtd.csv", index=False)
    info = {"pulled_on": today.isoformat(), "release_id": f"public_{today.isoformat()}",
            "sources": {"fred": list(FRED_SERIES), "shiller": link, "french": FRENCH_URL},
            "files": files, "series": series,
            "note": "Monthly averages of daily series; the current month is left out of "
                    "macro_monthly.csv. macro_mtd.csv holds its daily values so far."}
    (raw / "pull_info.json").write_text(json.dumps(info, indent=1), encoding="utf-8")
    print(f"wrote {path} ({len(out):,} rows), release id {info['release_id']}")
    return path


# ---------------------------------------------------------------------------
# Build: macro_monthly.csv -> eight engines -> dashboard CSVs
# ---------------------------------------------------------------------------
def monthly_index(start, end):
    return pd.period_range(start, end, freq="M").astype(str)


def zscore(s, window, downside=False):
    """Rolling Z-score of each month against the `window` months ending with it.

    The standard version divides by the usual standard deviation (population, ddof=0).
    The downside version follows the memo: sqrt( (1/N) * sum over X_i < mean of (X_i - mean)^2 ),
    with N the number of months in the window that have data. A month gets a score only when
    it has a value itself and at least MIN_COVERAGE of the window's months have data; missing
    months are skipped, never filled. (BLS published no CPI for October 2025, for example.)

    The window is calendar months: months before the series starts count as missing, so the
    first months of a series can be scored once 80% of their window has data (96 of 120 or 29 of
    36). Sums are exact (math.fsum) around the mean. A constant window has no spread, so it gives
    no score, and nothing non-finite is ever returned.
    """
    vals = s.to_numpy(dtype=float)
    out = [float("nan")] * len(vals)
    need = coverage_needed(window)
    for i in range(len(vals)):
        if not math.isfinite(vals[i]):
            continue
        w = window_values(vals, i, window)
        if len(w) < need or max(w) == min(w):
            continue
        n = len(w)
        mu = math.fsum(w) / n
        dev = [v - mu for v in w]
        if downside:
            sd = math.sqrt(math.fsum(d * d for d in dev if d < 0) / n)   # divisor n: all months (memo)
        else:
            sd = math.sqrt(math.fsum(d * d for d in dev) / n)
        if sd > 0 and math.isfinite(sd):
            z = (vals[i] - mu) / sd
            if math.isfinite(z):
                out[i] = z
    return pd.Series(out, index=s.index)


def coverage_needed(window):
    """Months with data a window needs: 80%, rounded up (96 of 120, 29 of 36)."""
    return math.ceil(round(MIN_COVERAGE * window, 9))


def window_values(vals, i, window):
    """The finite values of the `window` calendar months ending with month i."""
    return [v for v in vals[max(0, i - window + 1):i + 1] if math.isfinite(v)]


def load_macro(path):
    df = pd.read_csv(path, dtype={"period": str, "series_id": str})
    need = {"period", "series_id", "value"}
    if not need <= set(df.columns):
        raise EngineError(f"{path}: needs columns {sorted(need)}")
    if df.duplicated(["period", "series_id"]).any():
        raise EngineError(f"{path}: duplicate (period, series_id) rows")
    wide = df.pivot(index="period", columns="series_id", values="value").sort_index()
    wide = wide.reindex(monthly_index(wide.index.min(), wide.index.max()))
    return wide


def team1_market(release):
    """US market total return (mkt_rf + rf) from a Team 1 release's factors_monthly.csv."""
    rel = Path(release)
    man = json.loads((rel / "MANIFEST.json").read_text(encoding="utf-8"))
    if man.get("validation_passed") is not True:
        raise EngineError(f"{rel}: MANIFEST.json does not say validation_passed: true")
    f = pd.read_csv(rel / "factors_monthly.csv", dtype={"period": str})
    us = f[f.factor_set == "ff3_mom"].set_index("period").sort_index()
    statuses = sorted(us["data_status"].dropna().unique()) if "data_status" in us else ["real"]
    status = statuses[0] if len(statuses) == 1 else "mixed"
    ret = (us["mkt_rf"] + us["rf"]).reindex(monthly_index(us.index.min(), us.index.max()))
    return ret, man["release_id"], status


def engine_levels(w, market=None):
    """Monthly level of each engine, plus extra metrics. Returns {entity: {metric: Series}}."""
    g = lambda c: w[c] if c in w else pd.Series(float("nan"), index=w.index)
    infl = g("CPIAUCSL") / g("CPIAUCSL").shift(12) - 1
    core = g("CPILFESL") / g("CPILFESL").shift(12) - 1
    mkt = market if market is not None else g("FF_MKT_RF") + g("FF_RF")
    mkt = mkt.reindex(w.index.union(mkt.index)).sort_index()
    growth = (1 + mkt)
    r12 = growth.rolling(12, min_periods=12).apply(lambda x: x.prod(), raw=True) - 1
    r3 = growth.rolling(3, min_periods=3).apply(lambda x: x.prod(), raw=True) - 1
    roll = mkt.rolling(12, min_periods=12)
    vol = roll.std(ddof=1) * math.sqrt(12)
    # Ratios divide only by a finite, positive volatility: 12 equal monthly returns have none.
    vol = vol.where((roll.max() != roll.min()) & (vol > 0) & vol.map(math.isfinite))
    out = {
        "real_rate": {"level": g("DGS10") - infl, "level_core": g("DGS10") - core},
        "breakeven": {"level": g("DGS10") - g("DFII10")},
        "term_premium": {"level": g("THREEFYTP10")},
        "erp": {"level": 1.0 / g("SHILLER_CAPE") - g("DGS10")},
        "volatility": {"level": g("VIXCLS")},
        "momentum": {"level": r12, "risk_adjusted_12m": r12 / vol, "risk_adjusted_3m": r3 / (vol * math.sqrt(3 / 12))},
        "yield_curve": {"level": g("DGS10") - g("DGS2"),
                        # each leg's 3-month move tells the curve's regime (bull/bear, steepening/flattening)
                        "chg_3m_10y": g("DGS10") - g("DGS10").shift(3), "chg_3m_2y": g("DGS2") - g("DGS2").shift(3)},
        "credit": {"level": g("BAA10Y"), "hy_oas": g("BAMLH0A0HYM2"), "ig_oas": g("BAMLC0A0CM")},
    }
    return out


# The Z-score is computed on this metric (the level, unless named here).
SCORE_ON = {"momentum": "risk_adjusted_12m"}
EXTRA_UNITS = {"level_core": "decimal", "risk_adjusted_12m": "ratio", "risk_adjusted_3m": "ratio",
               "hy_oas": "decimal", "ig_oas": "decimal", "chg_1m": None, "percentile": "fraction",
               "chg_3m_10y": "decimal", "chg_3m_2y": "decimal"}


def percentile(s, window):
    """Share of the window's months with data at or below this one. Same window rules as zscore."""
    vals = s.to_numpy(dtype=float)
    out = [float("nan")] * len(vals)
    need = coverage_needed(window)
    for i in range(len(vals)):
        if not math.isfinite(vals[i]):
            continue
        w = window_values(vals, i, window)
        if len(w) >= need:
            out[i] = sum(1 for v in w if v <= vals[i]) / len(w)
    return pd.Series(out, index=s.index)


# ICE BofA data has its own terms of use, so the public files leave these metrics out.
NOT_PUBLIC = {"hy_oas", "ig_oas"}


def finite_text(v, where):
    """A value as written to the files. An infinite value is an error, never output."""
    v = float(v)
    if not math.isfinite(v):
        raise EngineError(f"{where}: {v} is not a finite number")
    return f"{v:.6g}"


def build(macro_path, release_id, team1_release=None, public=False, mtd_path=None):
    w = load_macro(macro_path)
    mtd = load_mtd(mtd_path) if mtd_path else None
    market, m_release, m_status = None, release_id, "real"
    if team1_release:
        market, m_release, m_status = team1_market(team1_release)
    levels = engine_levels(w, market)
    files = {}
    for ent, cfg in ENGINES.items():
        mets = levels[ent]
        lv = mets["level"].dropna()
        if lv.empty:
            files[ent] = []
            continue
        idx = mets["level"].index
        base = mets[SCORE_ON.get(ent, "level")]
        cols = {
            "level": mets["level"],
            "z_score": zscore(base, cfg["window"], cfg["downside"]),
            "chg_3m": mets["level"] - mets["level"].shift(3),
            "chg_1y": mets["level"] - mets["level"].shift(12),
        }
        if cfg["downside"]:
            cols["z_score_standard"] = zscore(base, cfg["window"], False)
        if ent == "yield_curve":
            cols["chg_1m"] = mets["level"] - mets["level"].shift(1)
        # Share of the window's months at or below this one, on the same series and window as the score.
        cols["percentile"] = percentile(base, cfg["window"])
        for k, s in mets.items():
            if k != "level" and not (public and k in NOT_PUBLIC):
                cols[k] = s
        rel, status = (m_release, m_status) if ent == "momentum" else (release_id, "real")
        rows = []
        for p in idx:
            if p < lv.index.min() or p > lv.index.max():
                continue
            for metric, s in cols.items():
                v = s.get(p, float("nan"))
                if pd.isna(v):
                    continue
                unit = "sd" if metric.startswith("z_score") else (EXTRA_UNITS.get(metric) or cfg["unit"])
                rows.append([p, ent, metric, finite_text(v, f"{ent} {metric} {p}"), unit, rel, status, "FALSE"])
        if mtd is not None and ent in PROVISIONAL:
            rows += provisional_rows(ent, cfg, mets["level"], w, mtd, rel)
        files[ent] = rows
    return files


# Month-to-date readings, only for signals whose inputs are all daily. ERP pairs the
# month-to-date 10-year yield with the latest monthly CAPE.
PROVISIONAL = {
    "breakeven":    (("DGS10", "DFII10"), lambda v, w: v["DGS10"] - v["DFII10"]),
    "term_premium": (("THREEFYTP10",),    lambda v, w: v["THREEFYTP10"]),
    "erp":          (("DGS10",),          lambda v, w: 1.0 / w["SHILLER_CAPE"].dropna().iloc[-1] - v["DGS10"]),
    "volatility":   (("VIXCLS",),         lambda v, w: v["VIXCLS"]),
    "yield_curve":  (("DGS10", "DGS2"),   lambda v, w: v["DGS10"] - v["DGS2"]),
    "credit":       (("BAA10Y",),         lambda v, w: v["BAA10Y"]),
}


def load_mtd(path):
    """macro_mtd.csv -> {series_id: its daily rows this month, by date}."""
    df = pd.read_csv(path, dtype={"period": str, "series_id": str, "date": str})
    if df.empty:
        return {}
    if not set(MTD_COLUMNS) <= set(df.columns):
        raise EngineError(f"{path}: needs columns {MTD_COLUMNS}, one row per day (run fetch again)")
    if df.period.nunique() != 1:
        raise EngineError(f"{path}: month-to-date rows must all be for one month")
    if df.duplicated(["series_id", "date"]).any():
        raise EngineError(f"{path}: duplicate (series_id, date) rows")
    if not df.value.map(lambda v: math.isfinite(float(v))).all():
        raise EngineError(f"{path}: every value must be a finite number")
    return {sid: g.sort_values("date").reset_index(drop=True) for sid, g in df.groupby("series_id")}


def mtd_cut(mtd, inputs):
    """One cutoff for all of a signal's inputs: the earliest last day among them. Each input keeps
    only its days up to the cutoff, so a reading dated with the cutoff uses no later data."""
    cutoff = min(mtd[s].date.max() for s in inputs)
    return cutoff, {s: mtd[s][mtd[s].date <= cutoff] for s in inputs}


def provisional_rows(ent, cfg, level, w, mtd, release):
    """Rows for this month so far, dated with the common cutoff of the signal's inputs (YYYY-MM-DD).

    Every input is cut at that date before averaging (mtd_cut), so the mean of each input, the
    trading-day count and the curve's 3-month moves all stop at the date shown. The reading is
    scored like a month: against the window of months ending with this one, with this month's
    value taken from the month-to-date average. `mtd_days` (the fewest trading days among the
    inputs) marks the reading as provisional on the dashboard."""
    inputs, f = PROVISIONAL[ent]
    if not all(s in mtd for s in inputs):
        return []
    through, cut = mtd_cut(mtd, inputs)
    days = min(len(cut[s]) for s in inputs)
    if days < MIN_MTD_DAYS:
        return []
    period = mtd[inputs[0]].period.iloc[0]
    if not level.dropna().empty and period <= level.dropna().index.max():
        raise EngineError(f"month-to-date period {period} is not after the last full month")
    if ent == "erp" and ("SHILLER_CAPE" not in w or w["SHILLER_CAPE"].dropna().empty):
        return []
    means = {s: math.fsum(cut[s].value) / len(cut[s]) for s in inputs}
    value = f(means, w)
    s = level.reindex(monthly_index(level.index.min(), period))
    s.loc[period] = value
    i = len(s) - 1
    cols = {"level": value,
            "z_score": zscore(s, cfg["window"], cfg["downside"]).iloc[i],
            "chg_3m": value - s.iloc[i - 3] if i >= 3 else float("nan"),
            "chg_1y": value - s.iloc[i - 12] if i >= 12 else float("nan")}
    if cfg["downside"]:
        cols["z_score_standard"] = zscore(s, cfg["window"], False).iloc[i]
    cols["percentile"] = percentile(s, cfg["window"]).iloc[i]
    if ent == "yield_curve":
        back = str(pd.Period(period, "M") - 3)
        for sid, metric in (("DGS10", "chg_3m_10y"), ("DGS2", "chg_3m_2y")):
            past = w[sid].get(back, float("nan")) if sid in w else float("nan")
            cols[metric] = means[sid] - past
    cols["mtd_days"] = days
    rows = []
    for metric, v in cols.items():
        if pd.isna(v):
            continue
        unit = "sd" if metric.startswith("z_score") else ("days" if metric == "mtd_days" else (EXTRA_UNITS.get(metric) or cfg["unit"]))
        rows.append([through, ent, metric, finite_text(v, f"{ent} {metric} {through}"), unit, release, "real", "FALSE"])
    return rows


# ---------------------------------------------------------------------------
# Manifest: where the numbers came from and what built them
# ---------------------------------------------------------------------------
MANIFEST_NAME = "signals.manifest.json"
# The series each signal reads, for the source dates in the manifest.
SIGNAL_INPUTS = {
    "real_rate":    ("DGS10", "CPIAUCSL", "CPILFESL"),
    "breakeven":    ("DGS10", "DFII10"),
    "term_premium": ("THREEFYTP10",),
    "erp":          ("SHILLER_CAPE", "DGS10"),
    "volatility":   ("VIXCLS",),
    "momentum":     ("FF_MKT_RF", "FF_RF"),
    "yield_curve":  ("DGS10", "DGS2"),
    "credit":       ("BAA10Y", "BAMLH0A0HYM2", "BAMLC0A0CM"),
}
NOT_PUBLIC_SERIES = {"BAMLH0A0HYM2", "BAMLC0A0CM"}


def render(rows):
    """The bytes of one signal file, exactly as written."""
    buf = io.StringIO()
    wr = csv.writer(buf, lineterminator="\n")
    wr.writerow(HEADER)
    wr.writerows(rows)
    return buf.getvalue().encode("utf-8")


def _git(*args):
    try:
        r = subprocess.run(["git", *args], cwd=Path(__file__).resolve().parent, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.strip() if r.returncode == 0 else None


def code_info():
    """The code that built the files: the engine file's own hash, the git commit, and whether
    the engine differs from that commit."""
    here = Path(__file__).resolve()
    commit = _git("rev-parse", "HEAD")
    changed = _git("status", "--porcelain", "--", here.name)
    return {"engine": here.name, "engine_sha256": _sha256(here.read_bytes()), "git_commit": commit,
            "changed_since_commit": None if commit is None or changed is None else bool(changed),
            "python": platform.python_version(), "pandas": pd.__version__}


def run_info():
    """The GitHub Actions run that built the files, or 'local'."""
    rid = os.environ.get("GITHUB_RUN_ID")
    if not rid:
        return {"run_id": "local"}
    return {"run_id": rid, "run_attempt": os.environ.get("GITHUB_RUN_ATTEMPT"),
            "repository": os.environ.get("GITHUB_REPOSITORY"), "workflow": os.environ.get("GITHUB_WORKFLOW"),
            "event": os.environ.get("GITHUB_EVENT_NAME")}


def _file_info(path):
    data = Path(path).read_bytes()
    return {"name": Path(path).name, "sha256": _sha256(data), "bytes": len(data)}


def fingerprint_of(code, inputs, release_id, public):
    """One hash of everything that decides the numbers: engine code, input files, release and options.
    A Team 4 approval names this hash, so changed code or data cannot carry an old approval."""
    key = {"engine_sha256": code["engine_sha256"], "release_id": release_id, "public": bool(public),
           "inputs": {k: (v["sha256"] if v else None) for k, v in sorted(inputs.items())}}
    return _sha256(json.dumps(key, sort_keys=True).encode("utf-8"))


def signal_info(files, w, mtd, public, team1):
    """Per signal: rows, dates, the last month of each input, and the month-to-date reading if any."""
    out = {}
    for ent, rows in files.items():
        full = sorted({r[0] for r in rows if len(r[0]) == 7})
        prov = sorted({r[0] for r in rows if len(r[0]) == 10})
        ins = [s for s in SIGNAL_INPUTS[ent] if not (public and s in NOT_PUBLIC_SERIES)]
        info = {"file": f"{ent}.csv", "rows": len(rows), "first_month": full[0] if full else None,
                "last_full_month": full[-1] if full else None}
        if ent == "momentum" and team1:
            info["inputs"] = f"Team 1 release {team1['release_id']} (factors_monthly.csv, ff3_mom)"
        else:
            info["inputs_last_month"] = {s: (w[s].dropna().index.max() if s in w and w[s].notna().any() else None)
                                         for s in ins}
        if prov:
            days = next(r[3] for r in rows if r[0] == prov[-1] and r[2] == "mtd_days")
            cutoff, cut = mtd_cut(mtd, PROVISIONAL[ent][0])
            info["provisional"] = {"date": cutoff, "mtd_days": int(float(days)),
                                   "inputs_through": {s: c.date.max() for s, c in cut.items()},
                                   "inputs_days": {s: len(c) for s, c in cut.items()},
                                   "left_out_after_cutoff": {s: int((mtd[s].date > cutoff).sum()) for s in cut}}
        else:
            info["provisional"] = None
        if ent == "erp" and "SHILLER_CAPE" in w and w["SHILLER_CAPE"].notna().any():
            # A month-to-date ERP pairs this month's 10-year yield with the latest monthly CAPE.
            info["cape_month"] = w["SHILLER_CAPE"].dropna().index.max()
        out[ent] = info
    return out


def read_approval(path, fingerprint):
    """A Team 4 approval file: {"fingerprint", "approved_by", "approved_on"}. It applies only to
    the build with exactly that fingerprint."""
    a = json.loads(Path(path).read_text(encoding="utf-8"))
    return {"file": Path(path).name, "approved_by": a.get("approved_by"), "approved_on": a.get("approved_on"),
            "fingerprint": a.get("fingerprint"), "matches": a.get("fingerprint") == fingerprint}


def manifest(files, macro_path, release_id, team1_release=None, public=False, mtd_path=None, approval_path=None):
    """Build details for the signal files: sources and their dates, code, run, inputs and approval.
    File names only, never local folders. Output hashes are added by write()."""
    code = code_info()
    inputs = {"macro_monthly": _file_info(macro_path), "macro_mtd": _file_info(mtd_path) if mtd_path else None}
    team1 = None
    if team1_release:
        rel = Path(team1_release)
        team1 = {"release_id": json.loads((rel / "MANIFEST.json").read_text(encoding="utf-8"))["release_id"]}
        inputs["team1_manifest"] = _file_info(rel / "MANIFEST.json")
        inputs["team1_factors"] = _file_info(rel / "factors_monthly.csv")
    pull_path = Path(macro_path).with_name("pull_info.json")
    pull = json.loads(pull_path.read_text(encoding="utf-8")) if pull_path.exists() else None
    fp = fingerprint_of(code, inputs, release_id, public)
    approval = read_approval(approval_path, fp) if approval_path else None
    w = load_macro(macro_path)
    mtd = load_mtd(mtd_path) if mtd_path else {}
    return {"format": "team5-signals/1", "release_id": release_id, "build_id": fp[:12], "fingerprint": fp,
            "built_at_utc": _now_utc(), "code": code, "run": run_info(),
            "options": {"public": bool(public), "month_to_date": bool(mtd_path),
                        "team1_release": team1["release_id"] if team1 else None},
            "inputs": inputs, "pull": pull, "signals": signal_info(files, w, mtd, public, team1),
            "approval": approval, "validated": bool(approval and approval["matches"])}


def apply_approval(files, man):
    """Rows are validated only when the approval names this exact build."""
    flag = "TRUE" if man["validated"] else "FALSE"
    for rows in files.values():
        for r in rows:
            r[7] = flag


def write(files, out_dir, man=None):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for ent, rows in files.items():
        data = render(rows)
        (out / f"{ent}.csv").write_bytes(data)
        if man is not None:
            man["signals"][ent]["sha256"] = _sha256(data)
        last = max((r[0] for r in rows), default="none")
        z = [r for r in rows if r[0] == last and r[2] == "z_score"]
        print(f"  {ent:13s} {len(rows):6,d} rows, latest {last}, z = {z[0][3] if z else 'n/a'}")
    if man is not None:
        (out / MANIFEST_NAME).write_bytes((json.dumps(man, indent=1) + "\n").encode("utf-8"))
        print(f"  {MANIFEST_NAME}: build {man['build_id']}, validated {str(man['validated']).lower()}")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    f = sub.add_parser("fetch", help="download public sources into a folder")
    f.add_argument("--raw", required=True, help="folder for the downloaded files and macro_monthly.csv")
    b = sub.add_parser("build", help="compute the eight engines")
    b.add_argument("--macro", required=True, help="macro_monthly.csv from fetch (or from Team 1)")
    b.add_argument("--release-id", help="release id for the rows; default: from pull_info.json next to --macro")
    b.add_argument("--team1-release", help="Team 1 release folder; momentum then uses its factors_monthly.csv")
    b.add_argument("--public", action="store_true",
                   help="leave out the ICE BofA spreads (hy_oas, ig_oas), for files on the public page")
    b.add_argument("--mtd", help="month-to-date file; default: macro_mtd.csv next to --macro, if it exists")
    b.add_argument("--no-mtd", action="store_true", help="full months only, no month-to-date readings")
    b.add_argument("--approval", help="Team 4 approval file; rows are validated only if it names this build's fingerprint")
    b.add_argument("-o", "--output", required=True, help=f"folder for <entity>.csv files and {MANIFEST_NAME}")
    a = ap.parse_args(argv)
    try:
        if a.cmd == "fetch":
            fetch(a.raw)
        else:
            rid = a.release_id
            if not rid:
                info = Path(a.macro).with_name("pull_info.json")
                if not info.exists():
                    raise EngineError("give --release-id, or keep pull_info.json next to the macro file")
                rid = json.loads(info.read_text(encoding="utf-8"))["release_id"]
            mtd = a.mtd or Path(a.macro).with_name("macro_mtd.csv")
            mtd = mtd if (a.mtd or Path(mtd).exists()) and not a.no_mtd else None
            files = build(a.macro, rid, a.team1_release, a.public, mtd)
            man = manifest(files, a.macro, rid, a.team1_release, a.public, mtd, a.approval)
            if man["approval"] and not man["validated"]:
                print(f"warning: {a.approval} approves build {str(man['approval']['fingerprint'])[:12]}, not this "
                      f"build {man['build_id']}; rows stay validated=FALSE", file=sys.stderr)
            apply_approval(files, man)
            write(files, a.output, man)
    except EngineError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
