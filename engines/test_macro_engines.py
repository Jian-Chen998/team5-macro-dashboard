"""Tests for engines/macro_engines.py. Run: python engines/test_macro_engines.py (needs pandas)."""
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent))
import macro_engines as me  # noqa: E402


def months(start, n):
    return list(pd.period_range(start, periods=n, freq="M").astype(str))


class ZScore(unittest.TestCase):
    def test_standard_matches_hand_calculation(self):
        s = pd.Series([1.0, 2.0, 3.0, 4.0, 10.0])
        z = me.zscore(s, 5)
        mu = 4.0
        sd = math.sqrt(sum((v - mu) ** 2 for v in s) / 5)
        self.assertAlmostEqual(z.iloc[-1], (10.0 - mu) / sd)
        # Calendar window from the first month (Team 4 item 4): 4 of 5 months is 80%, so month 4 is scored
        # on the months it has; months 1-3 have too few.
        self.assertTrue(z.iloc[:3].isna().all())
        sd4 = math.sqrt(sum((v - 2.5) ** 2 for v in (1.0, 2.0, 3.0, 4.0)) / 4)
        self.assertAlmostEqual(z.iloc[3], (4.0 - 2.5) / sd4)

    def test_downside_uses_months_below_the_mean_over_all_months(self):
        s = pd.Series([1.0, 2.0, 3.0, 4.0, 10.0])
        z = me.zscore(s, 5, downside=True)
        dn = math.sqrt(((1 - 4) ** 2 + (2 - 4) ** 2 + (3 - 4) ** 2) / 5)
        self.assertAlmostEqual(z.iloc[-1], (10.0 - 4.0) / dn)

    def test_missing_months_are_skipped_not_filled(self):
        vals = [float(i) for i in range(10)]
        vals[3] = float("nan")  # one gap in a 10-month window: 90% coverage, still scored
        z = me.zscore(pd.Series(vals), 10)
        w = [v for v in vals if not math.isnan(v)]
        mu = sum(w) / len(w)
        sd = math.sqrt(sum((v - mu) ** 2 for v in w) / len(w))
        self.assertAlmostEqual(z.iloc[-1], (9.0 - mu) / sd)

    def test_too_many_gaps_or_missing_month_gives_no_score(self):
        vals = [float(i) for i in range(10)]
        for k in (1, 2, 3):
            vals[k] = float("nan")  # 70% coverage, below the 80% floor
        self.assertTrue(math.isnan(me.zscore(pd.Series(vals), 10).iloc[-1]))
        vals = [float(i) for i in range(10)] + [float("nan")]
        self.assertTrue(math.isnan(me.zscore(pd.Series(vals), 10).iloc[-1]))


class Parsers(unittest.TestCase):
    def test_fred_monthly_average_in_decimals(self):
        text = "observation_date,DGS10\n2026-01-02,4.00\n2026-01-05,.\n2026-01-06,4.20\n2026-02-02,5.00\n"
        g = me.parse_fred(text, "DGS10")
        self.assertEqual(list(g.period), ["2026-01", "2026-02"])
        self.assertAlmostEqual(g.value.iloc[0], 0.041)
        self.assertAlmostEqual(g.value.iloc[1], 0.05)

    def test_fred_index_series_keep_their_units(self):
        g = me.parse_fred("observation_date,VIXCLS\n2026-01-02,14.0\n2026-01-03,16.0\n", "VIXCLS")
        self.assertAlmostEqual(g.value.iloc[0], 15.0)

    def test_shiller_dates(self):
        self.assertEqual(me.shiller_period(2026.01), "2026-01")
        self.assertEqual(me.shiller_period(2026.1), "2026-10")
        self.assertEqual(me.shiller_period(2026.12), "2026-12")

    def test_french_monthly_block_only_in_decimals(self):
        body = ("This file was created ...\n\n,Mkt-RF,SMB,HML,RF\n"
                "202601,   1.50,  0.1, 0.2,  0.40\n202602,-99.99,  0.1, 0.2,  0.41\n\n"
                " Annual Factors: January-December \n,Mkt-RF,SMB,HML,RF\n2025,  20.00, 1, 1, 4.0\n")
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("F-F_Research_Data_Factors.csv", body)
        g = me.parse_french(buf.getvalue())
        got = {(r.period, r.series_id): r.value for r in g.itertuples()}
        self.assertAlmostEqual(got[("2026-01", "FF_MKT_RF")], 0.015)
        self.assertAlmostEqual(got[("2026-02", "FF_RF")], 0.0041)
        self.assertNotIn(("2026-02", "FF_MKT_RF"), got)  # -99.99 means missing
        self.assertFalse(any(p.startswith("2025") for p, _ in got))

    def test_shiller_link(self):
        html = '<a href="//img1.example.com/x/ie_data.xls?ver=1">ie_data.xls</a>'
        self.assertEqual(me.shiller_link(html), "https://img1.example.com/x/ie_data.xls?ver=1")


def write_macro(path, n=150, cpi_gap=None):
    rows = []
    ps = months("2014-01", n)
    for i, p in enumerate(ps):
        rows.append([p, "DGS10", 0.03 + 0.0001 * i, "fred"])
        rows.append([p, "DGS2", 0.02, "fred"])
        rows.append([p, "DFII10", 0.01, "fred"])
        if p != cpi_gap:
            rows.append([p, "CPIAUCSL", 100 * 1.002 ** i, "fred"])
        rows.append([p, "VIXCLS", 15 + (i % 7), "fred"])
        rows.append([p, "THREEFYTP10", 0.005, "fred"])
        rows.append([p, "BAA10Y", 0.015 + 0.0002 * (i % 5), "fred"])
        rows.append([p, "SHILLER_CAPE", 30.0, "shiller_ie_data"])
        rows.append([p, "FF_MKT_RF", 0.01 * ((i % 5) - 1), "french_ff3_factors"])
        rows.append([p, "FF_RF", 0.002, "french_ff3_factors"])
    pd.DataFrame(rows, columns=["period", "series_id", "value", "source_id"]).to_csv(path, index=False)
    return ps


def write_daily(path, period, dates, values):
    """macro_mtd.csv: one row per series and day, each series constant over the days."""
    rows = [[period, sid, d, v, "fred"] for sid, v in values.items() for d in dates]
    pd.DataFrame(rows, columns=me.MTD_COLUMNS).to_csv(path, index=False)


class EdgeCases(unittest.TestCase):
    """Team 4 item 4: windows from the first month, constant windows, momentum on constant returns."""

    def series(self, n):
        return pd.Series([0.01 * ((k * 7) % 11) for k in range(n)], index=months("2000-01", n))

    def test_coverage_counts_calendar_months_from_the_series_start(self):
        for window, ok, short in ((120, 96, 95), (36, 29, 28)):
            self.assertTrue(math.isfinite(me.zscore(self.series(ok), window).iloc[-1]), (window, ok))
            self.assertTrue(math.isfinite(me.percentile(self.series(ok), window).iloc[-1]), (window, ok))
            self.assertEqual(me.zscore(self.series(ok), window).notna().sum(), 1, (window, ok))
            self.assertTrue(me.zscore(self.series(short), window).isna().all(), (window, short))
            self.assertTrue(me.percentile(self.series(short), window).isna().all(), (window, short))

    def test_constant_window_gives_no_score(self):
        s = pd.Series([0.005] * 130, index=months("2010-01", 130))
        self.assertTrue(me.zscore(s, 120).isna().all())
        self.assertTrue(me.zscore(s, 120, downside=True).isna().all())

    def test_constant_returns_export_no_infinity(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            write_macro(d / "m.csv")
            m = pd.read_csv(d / "m.csv")
            m.loc[m.series_id == "FF_MKT_RF", "value"] = 0.008   # with FF_RF 0.002: 1% every month
            m.to_csv(d / "m.csv", index=False)
            mom = me.build(d / "m.csv", "x")["momentum"]
            self.assertTrue(all(math.isfinite(float(r[3])) for r in mom))
            self.assertFalse([r for r in mom if r[2].startswith("risk_adjusted") or r[2] == "z_score"])
            self.assertTrue([r for r in mom if r[2] == "level"])  # the 12-month return itself still shows
            me.write({"momentum": mom}, d / "out")
            self.assertNotIn("inf", (d / "out" / "momentum.csv").read_text().lower())

    def test_infinite_value_is_an_error_not_output(self):
        with tempfile.TemporaryDirectory() as t:
            d = Path(t)
            write_macro(d / "m.csv")
            m = pd.read_csv(d / "m.csv")
            m.loc[m.series_id == "SHILLER_CAPE", "value"] = 0.0   # 1 / CAPE would be infinite
            m.to_csv(d / "m.csv", index=False)
            with self.assertRaises(me.EngineError):
                me.build(d / "m.csv", "x")


class Build(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def table(self, files, ent):
        return {(r[0], r[2]): r for r in files[ent]}

    def test_rows_follow_the_dashboard_format(self):
        write_macro(self.d / "m.csv")
        files = me.build(self.d / "m.csv", "public_2026-11-13")
        self.assertEqual(sorted(files), sorted(me.ENGINES))
        for ent, rows in files.items():
            self.assertTrue(rows, ent)
            for r in rows:
                self.assertEqual(len(r), len(me.HEADER))
                self.assertEqual(r[1], ent)
                self.assertEqual(r[5:], ["public_2026-11-13", "real", "FALSE"])
                if r[2].startswith("z_score"):
                    self.assertEqual(r[4], "sd")
        self.assertEqual(files["volatility"][0][4], "index")

    def test_engine_formulas(self):
        ps = write_macro(self.d / "m.csv")
        files = me.build(self.d / "m.csv", "x")
        last = ps[-1]
        i = len(ps) - 1
        rr = self.table(files, "real_rate")
        infl = 1.002 ** 12 - 1
        self.assertAlmostEqual(float(rr[(last, "level")][3]), 0.03 + 0.0001 * i - infl, places=5)
        self.assertNotIn((ps[11], "level"), rr)  # no 12-month inflation yet
        self.assertAlmostEqual(float(self.table(files, "breakeven")[(last, "level")][3]), 0.02 + 0.0001 * i, places=5)
        self.assertAlmostEqual(float(self.table(files, "erp")[(last, "level")][3]), 1 / 30 - (0.03 + 0.0001 * i), places=5)
        self.assertAlmostEqual(float(self.table(files, "yield_curve")[(last, "level")][3]), 0.01 + 0.0001 * i, places=5)
        yc = self.table(files, "yield_curve")
        self.assertAlmostEqual(float(yc[(last, "chg_3m")][3]), 0.0003, places=6)
        vol = self.table(files, "volatility")
        self.assertIn((last, "z_score_standard"), vol)
        mom = self.table(files, "momentum")
        r = [0.01 * ((k % 5) - 1) + 0.002 for k in range(i - 11, i + 1)]
        self.assertAlmostEqual(float(mom[(last, "level")][3]), math.prod(1 + x for x in r) - 1, places=5)

    def test_percentile_and_curve_legs(self):
        ps = write_macro(self.d / "m.csv")
        files = me.build(self.d / "m.csv", "x")
        last = ps[-1]
        for ent in me.ENGINES:
            rows = self.table(files, ent)
            if (last, "z_score") in rows:
                p = float(rows[(last, "percentile")][3])
                self.assertTrue(0 < p <= 1, ent)
                self.assertEqual(rows[(last, "percentile")][4], "fraction")
        # DGS10 rises 1bp a month and is the highest of its window; DGS2 is flat
        self.assertEqual(float(self.table(files, "breakeven")[(last, "percentile")][3]), 1.0)
        yc = self.table(files, "yield_curve")
        self.assertAlmostEqual(float(yc[(last, "chg_3m_10y")][3]), 0.0003, places=6)
        self.assertAlmostEqual(float(yc[(last, "chg_3m_2y")][3]), 0.0, places=6)

    def test_cpi_gap_stays_missing(self):
        ps = write_macro(self.d / "m.csv", cpi_gap="2022-06")
        files = me.build(self.d / "m.csv", "x")
        rr = self.table(files, "real_rate")
        self.assertNotIn(("2022-06", "level"), rr)
        self.assertNotIn(("2023-06", "level"), rr)  # needs the June 2022 CPI for its 12-month change
        self.assertIn(("2023-07", "level"), rr)
        self.assertIn((ps[-1], "z_score"), rr)

    def test_team1_release_for_momentum(self):
        write_macro(self.d / "m.csv")
        rel = self.d / "rel"
        rel.mkdir()
        ps = months("2014-01", 150)
        pd.DataFrame({"period": ps, "factor_set": "ff3_mom", "mkt_rf": 0.01, "smb": 0, "hml": 0, "mom": 0,
                      "rf": 0.001, "source_id": "french_ff5_mom", "data_status": "synthetic"}).to_csv(rel / "factors_monthly.csv", index=False)
        (rel / "MANIFEST.json").write_text(json.dumps({"release_id": "data_v0.2_sample", "validation_passed": True}))
        files = me.build(self.d / "m.csv", "public_x", rel)
        mom = files["momentum"]
        self.assertEqual({(r[5], r[6]) for r in mom}, {("data_v0.2_sample", "synthetic")})
        self.assertEqual({r[5] for r in files["credit"]}, {"public_x"})
        (rel / "MANIFEST.json").write_text(json.dumps({"release_id": "bad", "validation_passed": False}))
        with self.assertRaises(me.EngineError):
            me.build(self.d / "m.csv", "public_x", rel)

    def test_write_and_cli(self):
        write_macro(self.d / "m.csv")
        (self.d / "pull_info.json").write_text(json.dumps({"release_id": "public_2026-11-13"}))
        self.assertEqual(me.main(["build", "--macro", str(self.d / "m.csv"), "-o", str(self.d / "out")]), 0)
        with open(self.d / "out" / "credit.csv", newline="", encoding="utf-8") as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], me.HEADER)
        self.assertEqual(rows[1][5], "public_2026-11-13")

    def test_public_files_leave_out_ice_spreads(self):
        ps = write_macro(self.d / "m.csv")
        m = pd.read_csv(self.d / "m.csv")
        extra = pd.DataFrame([[p, sid, 0.03, "fred"] for p in ps for sid in ("BAMLH0A0HYM2", "BAMLC0A0CM")],
                             columns=m.columns)
        pd.concat([m, extra]).to_csv(self.d / "m.csv", index=False)
        full = {r[2] for r in me.build(self.d / "m.csv", "x")["credit"]}
        pub = {r[2] for r in me.build(self.d / "m.csv", "x", public=True)["credit"]}
        self.assertTrue({"hy_oas", "ig_oas"} <= full)
        self.assertEqual(pub, full - {"hy_oas", "ig_oas"})

    def test_duplicate_rows_are_rejected(self):
        pd.DataFrame([["2026-01", "DGS10", 0.04, "fred"], ["2026-01", "DGS10", 0.05, "fred"]],
                     columns=["period", "series_id", "value", "source_id"]).to_csv(self.d / "m.csv", index=False)
        with self.assertRaises(me.EngineError):
            me.build(self.d / "m.csv", "x")


class MonthToDate(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.ps = write_macro(self.d / "m.csv")  # full months 2014-01 .. 2026-06
        self.cur = str(pd.Period(self.ps[-1], "M") + 1)

    def tearDown(self):
        self.tmp.cleanup()

    def write_mtd(self, days=6, vix=30.0, path=None):
        through = self.cur + "-09"
        write_daily(path or self.d / "mtd.csv", self.cur, [f"{self.cur}-{d:02d}" for d in range(10 - days, 10)],
                    {"DGS10": 0.05, "DGS2": 0.02, "DFII10": 0.02, "VIXCLS": vix, "THREEFYTP10": 0.006, "BAA10Y": 0.02})
        return through

    def test_parse_fred_mtd(self):
        text = "observation_date,DGS10\n2026-10-30,4.0\n2026-11-02,5.0\n2026-11-03,.\n2026-11-04,5.2\n"
        rows = me.parse_fred_mtd(text, "DGS10", "2026-11")
        self.assertEqual([r[2] for r in rows], ["2026-11-02", "2026-11-04"])  # daily, gaps left out
        self.assertAlmostEqual(rows[0][3], 0.05)
        self.assertAlmostEqual(rows[1][3], 0.052)
        self.assertEqual(me.parse_fred_mtd(text, "DGS10", "2026-12"), [])

    def test_one_cutoff_for_all_inputs(self):
        """Team 4 item 7: DGS10 has 8 December, DFII10 stops on 7 December. The breakeven reading is
        dated 7 December and uses no 8 December value: 4% - 2% = 2%, not (5 x 4% + 10%) / 6 - 2% = 3%."""
        cur = self.cur
        days = [f"{cur}-{d:02d}" for d in (1, 2, 3, 4, 7)]
        rows = [[cur, "DGS10", d, 0.04, "fred"] for d in days] + [[cur, "DGS10", f"{cur}-08", 0.10, "fred"]]
        rows += [[cur, "DFII10", d, 0.02, "fred"] for d in days]
        rows += [[cur, "DGS2", d, 0.03, "fred"] for d in days + [f"{cur}-08"]]
        pd.DataFrame(rows, columns=me.MTD_COLUMNS).to_csv(self.d / "mtd.csv", index=False)
        files = me.build(self.d / "m.csv", "x", mtd_path=self.d / "mtd.csv")
        be = {r[2]: r for r in files["breakeven"] if len(r[0]) == 10}
        self.assertEqual(be["level"][0], f"{cur}-07")
        self.assertAlmostEqual(float(be["level"][3]), 0.02, places=9)
        self.assertEqual(float(be["mtd_days"][3]), 5)
        # The curve has both legs through 8 December, so it is dated 8 December with all six days,
        # and its 3-month leg moves use the same days.
        yc = {r[2]: r for r in files["yield_curve"] if len(r[0]) == 10}
        self.assertEqual(yc["level"][0], f"{cur}-08")
        self.assertAlmostEqual(float(yc["level"][3]), (5 * 0.04 + 0.10) / 6 - 0.03, places=9)
        self.assertAlmostEqual(float(yc["chg_3m_10y"][3]), 0.05 - (0.03 + 0.0001 * (len(self.ps) - 3)), places=6)
        self.assertEqual(float(yc["mtd_days"][3]), 6)

    def test_old_month_to_date_format_is_refused(self):
        pd.DataFrame([[self.cur, "DGS10", 0.05, "fred", 6, self.cur + "-09"]],
                     columns=["period", "series_id", "value", "source_id", "n_days", "through"]).to_csv(self.d / "mtd.csv", index=False)
        with self.assertRaises(me.EngineError):
            me.build(self.d / "m.csv", "x", mtd_path=self.d / "mtd.csv")

    def test_provisional_rows_are_scored_like_a_month(self):
        through = self.write_mtd()
        files = me.build(self.d / "m.csv", "x", mtd_path=self.d / "mtd.csv")
        vol = {r[2]: r for r in files["volatility"] if r[0] == through}
        self.assertEqual(float(vol["level"][3]), 30.0)
        self.assertEqual(float(vol["mtd_days"][3]), 6)
        self.assertEqual(vol["mtd_days"][4], "days")
        monthly = pd.Series([15 + (i % 7) for i in range(len(self.ps))] + [30.0], index=self.ps + [self.cur])
        want = me.zscore(monthly, 120, downside=True).iloc[-1]
        self.assertAlmostEqual(float(vol["z_score"][3]), want, places=4)
        self.assertAlmostEqual(float(vol["chg_3m"][3]), 30.0 - monthly.iloc[-4], places=4)
        self.assertIn("z_score_standard", vol)
        yc = {r[2]: r for r in files["yield_curve"] if r[0] == through}
        self.assertAlmostEqual(float(yc["level"][3]), 0.03)
        erp = {r[2]: r for r in files["erp"] if r[0] == through}
        self.assertAlmostEqual(float(erp["level"][3]), 1 / 30 - 0.05, places=6)
        self.assertIn("percentile", vol)
        self.assertAlmostEqual(float(yc["chg_3m_10y"][3]), 0.05 - (0.03 + 0.0001 * (len(self.ps) - 3)), places=6)
        self.assertAlmostEqual(float(yc["chg_3m_2y"][3]), 0.0, places=6)
        for ent in ("real_rate", "momentum"):  # monthly inputs: no month-to-date reading
            self.assertFalse(any(r[0] == through for r in files[ent]), ent)

    def test_too_few_days_gives_no_provisional_reading(self):
        through = self.write_mtd(days=me.MIN_MTD_DAYS - 1)
        files = me.build(self.d / "m.csv", "x", mtd_path=self.d / "mtd.csv")
        self.assertFalse(any(r[0] == through for rows in files.values() for r in rows))

    def test_cli_uses_the_mtd_file_next_to_the_macro_file(self):
        self.write_mtd()
        (self.d / "mtd.csv").rename(self.d / "macro_mtd.csv")
        out = self.d / "out"
        self.assertEqual(me.main(["build", "--macro", str(self.d / "m.csv"), "--release-id", "x", "-o", str(out)]), 0)
        self.assertIn("mtd_days", (out / "credit.csv").read_text())
        self.assertEqual(me.main(["build", "--macro", str(self.d / "m.csv"), "--release-id", "x", "--no-mtd", "-o", str(out)]), 0)
        self.assertNotIn("mtd_days", (out / "credit.csv").read_text())


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Manifest(unittest.TestCase):
    """Team 4 item 8: values trace to their source vintage; changed code or data cannot keep an approval."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.ps = write_macro(self.d / "macro_monthly.csv")
        self.cur = str(pd.Period(self.ps[-1], "M") + 1)
        self.through = self.cur + "-09"
        write_daily(self.d / "macro_mtd.csv", self.cur, [f"{self.cur}-{d:02d}" for d in range(4, 10)],
                    {"DGS10": 0.05, "DGS2": 0.02, "DFII10": 0.02, "VIXCLS": 30.0, "THREEFYTP10": 0.006, "BAA10Y": 0.02})
        (self.d / "pull_info.json").write_text(json.dumps({"release_id": "public_x", "files": {}, "series": {}}))
        self.env = mock.patch.dict(os.environ, {"GITHUB_RUN_ID": ""})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def build(self, *extra):
        out = self.d / "out"
        self.assertEqual(me.main(["build", "--macro", str(self.d / "macro_monthly.csv"), "--public", "-o", str(out), *extra]), 0)
        return out, json.loads((out / me.MANIFEST_NAME).read_text(encoding="utf-8"))

    def test_manifest_traces_files_code_and_sources(self):
        out, man = self.build()
        self.assertEqual(man["release_id"], "public_x")
        self.assertEqual(man["build_id"], man["fingerprint"][:12])
        self.assertEqual(man["code"]["engine_sha256"], sha(Path(me.__file__)))
        self.assertEqual(man["run"], {"run_id": "local"})
        self.assertEqual(man["inputs"]["macro_monthly"]["sha256"], sha(self.d / "macro_monthly.csv"))
        self.assertEqual(man["inputs"]["macro_mtd"]["sha256"], sha(self.d / "macro_mtd.csv"))
        self.assertEqual(man["pull"]["release_id"], "public_x")
        for ent in me.ENGINES:
            info = man["signals"][ent]
            self.assertEqual(info["sha256"], sha(out / f"{ent}.csv"), ent)
            self.assertEqual(info["rows"], len((out / f"{ent}.csv").read_text().splitlines()) - 1, ent)
        vol = man["signals"]["volatility"]
        self.assertEqual(vol["last_full_month"], self.ps[-1])
        self.assertEqual(vol["provisional"], {"date": self.through, "mtd_days": 6, "inputs_through": {"VIXCLS": self.through},
                                              "inputs_days": {"VIXCLS": 6}, "left_out_after_cutoff": {"VIXCLS": 0}})
        self.assertIsNone(man["signals"]["real_rate"]["provisional"])  # monthly inputs only
        self.assertEqual(man["signals"]["erp"]["cape_month"], self.ps[-1])
        self.assertEqual(man["signals"]["credit"]["inputs_last_month"], {"BAA10Y": self.ps[-1]})  # ICE left out
        self.assertFalse(man["validated"])
        self.assertIsNone(man["approval"])
        self.assertNotIn(self.tmp.name.replace("\\", "/"), (out / me.MANIFEST_NAME).read_text().replace("\\\\", "/"))

    def test_approval_applies_only_to_the_same_build(self):
        out, man = self.build()
        approval = self.d / "approval.json"
        approval.write_text(json.dumps({"fingerprint": man["fingerprint"], "approved_by": "Team 4", "approved_on": "2026-12-04"}))
        out, man2 = self.build("--approval", str(approval))
        self.assertEqual(man2["fingerprint"], man["fingerprint"])
        self.assertTrue(man2["validated"] and man2["approval"]["matches"])
        self.assertEqual({r[7] for r in csv.reader(open(out / "credit.csv", newline=""))} - {"validated"}, {"TRUE"})
        # Changed data: the same approval no longer applies.
        write_macro(self.d / "macro_monthly.csv", cpi_gap="2020-01")
        out, man3 = self.build("--approval", str(approval))
        self.assertNotEqual(man3["fingerprint"], man["fingerprint"])
        self.assertFalse(man3["validated"] or man3["approval"]["matches"])
        self.assertEqual({r[7] for r in csv.reader(open(out / "credit.csv", newline=""))} - {"validated"}, {"FALSE"})
        # Changed code: a different engine hash gives a different fingerprint.
        code = dict(me.code_info(), engine_sha256="0" * 64)
        self.assertNotEqual(me.fingerprint_of(code, man["inputs"], "public_x", True), man["fingerprint"])
        self.assertEqual(me.fingerprint_of(me.code_info(), man["inputs"], "public_x", True), man["fingerprint"])

    def test_fetch_keeps_raw_bytes_hashes_and_dates(self):
        fred = {sid: f"observation_date,{sid}\r\n2026-10-01,4.0\r\n2026-11-02,5.0\r\n2026-12-01,.\r\n2026-12-02,5.5\r\n".encode()
                for sid in me.FRED_SERIES}
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("F.csv", ",Mkt-RF,SMB,HML,RF\n202610,  1.0, 0, 0, 0.4\n202611,  2.0, 0, 0, 0.4\n\n")
        pages = {me.FRED_URL.format(s): b for s, b in fred.items()}
        pages.update({me.SHILLER_PAGE: b'<a href="https://x.example/ie_data.xls">x</a>',
                      "https://x.example/ie_data.xls": b"xls bytes", me.FRENCH_URL: buf.getvalue()})
        cape = pd.DataFrame([["2026-10", "SHILLER_CAPE", 30.0, "shiller_ie_data"]], columns=["period", "series_id", "value", "source_id"])
        raw = self.d / "raw"
        with mock.patch.object(me, "_get", lambda url: pages[url]), mock.patch.object(me, "parse_shiller", lambda p: cape):
            me.fetch(raw, today=dt.date(2026, 12, 3))
        info = json.loads((raw / "pull_info.json").read_text())
        f = info["files"]["fred_DGS10.csv"]
        self.assertEqual((raw / "fred_DGS10.csv").read_bytes(), fred["DGS10"])  # kept as downloaded
        self.assertEqual(f["sha256"], hashlib.sha256(fred["DGS10"]).hexdigest())
        self.assertRegex(f["retrieved_at_utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(info["series"]["DGS10"], {"file": "fred_DGS10.csv", "frequency": "daily", "first": "2026-10-01",
                                                   "last": "2026-12-02", "count": 3, "last_full_month": "2026-11"})
        self.assertEqual(info["series"]["SHILLER_CAPE"]["last"], "2026-10")
        self.assertEqual(info["series"]["FF_RF"]["last_full_month"], "2026-11")
        self.assertEqual(info["files"]["shiller_ie_data.xls"]["sha256"], hashlib.sha256(b"xls bytes").hexdigest())


if __name__ == "__main__":
    unittest.main(verbosity=1)
