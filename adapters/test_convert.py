#!/usr/bin/env python3
"""Tests for convert.py, using made-up inputs shaped like each team's documented format.

    python adapters/test_convert.py
"""
import contextlib
import csv
import hashlib
import io
import json
import math
import tempfile
import unittest
from pathlib import Path

from convert import ConvertError, convert_team2, convert_team3, main, render_rows
from make_samples import ASSETS, RUN, team2_sample, team3_sample

ROOT = Path(__file__).resolve().parents[1]


def lookup(rows):
    return {(r[1], r[2]): r for r in rows}


def published(name):
    """A sample file as committed in inputs/samples/."""
    return (ROOT / "inputs" / "samples" / name).read_text(encoding="utf-8")


class Team2(unittest.TestCase):
    def setUp(self):
        self.rows = convert_team2(team2_sample())
        self.by = lookup(self.rows)

    def test_decimals_are_not_rescaled(self):
        self.assertEqual(self.by[("alloc/SAMPLE_equity", "baseline_solution.weight")][3], 0.45)
        self.assertEqual(self.by[("alloc/portfolio", "baseline_solution.volatility")][3], 0.09)

    def test_failed_scenario_keeps_status_and_has_no_numbers(self):
        self.assertEqual(self.by[("alloc/portfolio", "scenario_2.status")][3], "infeasible")
        self.assertNotIn(("alloc/portfolio", "scenario_2.volatility"), self.by)
        self.assertNotIn(("alloc/SAMPLE_equity", "scenario_2.weight"), self.by)

    def test_missing_reference_date_stays_blank(self):
        self.assertEqual(self.by[("alloc/SAMPLE_equity", "reference.weight")][0], "")

    def test_status_is_carried_and_nothing_is_validated(self):
        self.assertEqual(self.by[("alloc/SAMPLE_equity", "baseline_solution.weight")][6], "synthetic")
        self.assertEqual(self.by[("alloc/portfolio", "scenario_1.volatility")][6], "hypothetical")
        self.assertEqual({r[7] for r in self.rows}, {"FALSE"})

    def test_frontier_points_pass_through_and_failed_points_have_no_numbers(self):
        self.assertEqual(self.by[("alloc/frontier", "gmv.volatility")][3], 0.085)
        self.assertEqual(self.by[("alloc/frontier", "p01.status")][3], "success")
        self.assertEqual(self.by[("alloc/frontier", "p12.status")][3], "solver_error")
        self.assertNotIn(("alloc/frontier", "p12.volatility"), self.by)
        self.assertEqual(self.by[("alloc/frontier", "scan.status")][3], "partial_failure")

    def test_asset_names_come_from_team2_labels(self):
        sample = team2_sample()
        sample["source"]["assets"] = [{"asset_id": "SAMPLE_equity", "jpm_label": "U.S. Large Cap"},
                                      {"asset_id": "SAMPLE_bonds", "jpm_label": None},
                                      {"asset_id": "NOT_IN_SUITE", "jpm_label": "Other"}]
        rows = convert_team2(sample)
        by = lookup(rows)
        self.assertEqual(by[("alloc/SAMPLE_equity", "name")][3:5], ["U.S. Large Cap", "text"])
        self.assertNotIn(("alloc/SAMPLE_bonds", "name"), by)   # no label: the dashboard falls back to the id
        self.assertFalse([r for r in rows if r[1] == "alloc/NOT_IN_SUITE"])
        self.assertEqual(by[("alloc/portfolio", "scenario_1.change")][3], "U.S. Large Cap expected return -1.00 pp")

    def test_without_labels_there_are_no_name_rows(self):
        self.assertFalse([r for r in self.rows if r[2] == "name"])

    def test_result_without_frontier_still_converts(self):
        sample = team2_sample()
        sample["frontier"] = None
        self.assertFalse([r for r in convert_team2(sample) if r[1] == "alloc/frontier"])

    def test_rejects_other_schema(self):
        with self.assertRaises(ConvertError):
            convert_team2({"schema_version": "allocation-scenarios/1", "status": "success"})

    def test_rejects_unknown_data_status(self):
        bad = team2_sample()
        bad["source"]["data_status"] = "final"
        with self.assertRaises(ConvertError):
            convert_team2(bad)

    def test_rejects_failed_baseline(self):
        bad = team2_sample()
        bad["status"] = "infeasible"
        with self.assertRaises(ConvertError):
            convert_team2(bad)

    # Team 4, item 2: inconsistent inputs fail clearly; valid values stay unchanged.
    def test_valid_result_gives_the_published_sample_file(self):
        self.assertEqual(render_rows(self.rows), published("allocation_sample.csv"))

    def test_rejects_repeated_asset_ids(self):
        bad = team2_sample()
        bad["suite"]["asset_ids"] = ["SAMPLE_equity", "SAMPLE_equity", "SAMPLE_bonds"]
        with self.assertRaisesRegex(ConvertError, "asset_id repeated"):
            convert_team2(bad)

    def test_rejects_repeated_record_ids(self):
        bad = team2_sample()
        bad["suite"]["scenarios"][1]["record_id"] = "scenario_1"
        with self.assertRaisesRegex(ConvertError, "record_id repeated"):
            convert_team2(bad)

    def test_rejects_mixed_releases(self):
        bad = team2_sample()
        bad["suite"]["scenarios"][0]["input_snapshot"] = {"data": {"provenance": {"release_id": "older_sample"}}}
        with self.assertRaisesRegex(ConvertError, "mixes releases"):
            convert_team2(bad)

    def test_rejects_missing_release(self):
        bad = team2_sample()
        del bad["source"]["release_id"]
        with self.assertRaisesRegex(ConvertError, "release_id is missing"):
            convert_team2(bad)

    def test_rejects_assets_in_another_order(self):
        bad = team2_sample()
        bad["suite"]["baseline_solution"]["metrics"]["asset_ids"] = ASSETS[::-1]
        with self.assertRaisesRegex(ConvertError, "different order"):
            convert_team2(bad)

    def test_rejects_infinity_nan_and_numbers_as_text(self):
        for value in (math.inf, -math.inf, math.nan, "0.09", "0.10oops", True):
            bad = team2_sample()
            bad["suite"]["baseline_solution"]["metrics"]["volatility"] = value
            with self.subTest(value=value), self.assertRaisesRegex(ConvertError, "not a finite number"):
                convert_team2(bad)
        bad = team2_sample()
        bad["frontier"]["points"][0]["volatility"] = math.inf
        with self.assertRaisesRegex(ConvertError, "frontier p01.volatility"):
            convert_team2(bad)

    def test_rejects_declared_percent(self):
        bad = team2_sample()
        bad["suite"]["units"]["volatility"] = "percent"
        with self.assertRaisesRegex(ConvertError, "suite.units gives volatility in 'percent'"):
            convert_team2(bad)

    def test_rejects_a_change_in_percentage_points(self):
        bad = team2_sample()
        bad["suite"]["scenarios"][0]["changes"][0]["unit"] = "percentage_points"
        with self.assertRaisesRegex(ConvertError, "needs decimals"):
            convert_team2(bad)

    def test_rejects_values_in_percent(self):
        for field, value in (("weights", [45.0, 15.0, 40.0]), ("volatility", 9.0)):
            bad = team2_sample()
            record = bad["suite"]["baseline_solution"]
            (record if field == "weights" else record["metrics"])[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ConvertError, "is it in percent"):
                convert_team2(bad)

    def test_rejects_success_without_its_numbers(self):
        bad = team2_sample()
        bad["suite"]["baseline_solution"]["metrics"]["volatility"] = None
        with self.assertRaisesRegex(ConvertError, "succeeded but has no"):
            convert_team2(bad)


class Team3(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        team3_sample(Path(self.tmp.name))
        self.rows = convert_team3(self.tmp.name, ("full", "t36_now"))
        self.by = lookup(self.rows)

    def tearDown(self):
        self.tmp.cleanup()

    def test_each_window_stays_separate(self):
        self.assertEqual(self.by[("fund/SAMPLE_FUND_A", "full.Carhart4.mkt_rf.estimate")][3], "0.98")
        self.assertEqual(self.by[("fund/SAMPLE_FUND_A", "t36_now.Carhart4.mkt_rf.estimate")][3], "1.02")

    def test_bond_alpha_is_never_reported(self):
        self.assertFalse([k for k in self.by if k[0] == "fund/SAMPLE_BOND_C" and ".EquityBeta.alpha" in k[1]])
        self.assertIn(("fund/SAMPLE_BOND_C", "full.EquityBeta.mkt_rf.estimate"), self.by)

    def test_benchmark_relative_columns_pass_through(self):
        self.assertEqual(self.by[("fund/SAMPLE_FUND_A", "full.perf.benchmark_id")][3], "SAMPLE_PROXY_EQ")
        row = self.by[("fund/SAMPLE_FUND_A", "full.perf.active_return")]
        self.assertEqual((row[3], row[4]), ("-0.004", "decimal"))
        self.assertEqual(self.by[("fund/SAMPLE_FUND_A", "t36_now.perf.information_ratio")][3], "0.29")
        self.assertEqual(self.by[("fund/SAMPLE_FUND_A", "full.perf.n_obs_relative")][4], "count")

    def test_benchmark_model_is_kept_and_its_alpha_can_be_reported(self):
        self.assertEqual(self.by[("fund/SAMPLE_FUND_A", "full.Benchmark.benchmark.estimate")][3], "0.97")
        self.assertIn(("fund/SAMPLE_FUND_A", "full.Benchmark.alpha.estimate"), self.by)
        self.assertEqual(self.by[("fund/SAMPLE_BOND_C", "t36_now.Benchmark.benchmark_id")][3], "SAMPLE_PROXY_BOND")

    def test_fund_without_proxy_has_no_benchmark_rows(self):
        self.assertFalse([k for k in self.by if k[0] == "fund/SAMPLE_FUND_B"
                          and ("Benchmark" in k[1] or "benchmark" in k[1] or "active" in k[1])])

    def test_short_proxy_history_leaves_relative_blank(self):
        self.assertEqual(self.by[("fund/SAMPLE_BOND_C", "full.perf.n_obs_relative")][3], "48")
        self.assertNotIn(("fund/SAMPLE_BOND_C", "full.perf.active_return"), self.by)
        self.assertEqual(self.by[("fund/SAMPLE_BOND_C", "full.Benchmark.status")][3], "insufficient_history")
        self.assertNotIn(("fund/SAMPLE_BOND_C", "full.Benchmark.benchmark.estimate"), self.by)

    def test_contract_before_benchmarks_still_converts(self):
        folder = Path(self.tmp.name)
        for name, drop in (("performance.csv", 5), ("fit_stats.csv", 1)):
            lines = (folder / name).read_text(encoding="utf-8").splitlines()
            cut = [",".join(line.split(",")[:-drop]) for line in lines]
            (folder / name).write_text("\n".join(cut) + "\n", encoding="utf-8")
        by = lookup(convert_team3(self.tmp.name, ("full", "t36_now")))
        self.assertIn(("fund/SAMPLE_FUND_A", "full.perf.sharpe"), by)
        self.assertFalse([k for k in by if "active_return" in k[1] or "benchmark_id" in k[1]])

    def test_sharpe_interval_passes_through(self):
        row = self.by[("fund/SAMPLE_FUND_A", "full.perf.sharpe_ci_low")]
        self.assertEqual((row[3], row[4]), ("-0.108", "ratio"))

    def test_series_rows_are_monthly_and_follow_the_shown_model(self):
        rows = [r for r in self.rows if r[1] == "fund/SAMPLE_FUND_A" and r[2] == "full.series.fitted"]
        self.assertEqual(len(rows), 120)
        self.assertEqual((rows[0][0], rows[0][4]), ("2016-07", "decimal_monthly"))
        self.assertFalse([r for r in self.rows if ".series." in r[2] and r[2].startswith("t36_now")])

    def test_default_windows_skip_those_not_in_the_run(self):
        by = lookup(convert_team3(self.tmp.name))
        self.assertIn(("fund/SAMPLE_FUND_A", "t36_now.perf.sharpe"), by)
        self.assertFalse([k for k in by if k[1].startswith("common.")])

    def test_bond_correlation_follows_contract(self):
        self.assertAlmostEqual(self.by[("fund/SAMPLE_BOND_C", "full.EquityBeta.correlation")][3], 0.3)

    def test_insufficient_history_has_no_estimates(self):
        self.assertEqual(self.by[("fund/SAMPLE_FUND_B", "full.Carhart4.status")][3], "insufficient_history")
        self.assertNotIn(("fund/SAMPLE_FUND_B", "full.Carhart4.mkt_rf.estimate"), self.by)
        self.assertNotIn(("fund/SAMPLE_FUND_B", "full.Carhart4.r2"), self.by)

    def test_not_applicable_rows_are_dropped(self):
        self.assertNotIn(("fund/SAMPLE_BOND_C", "full.Carhart4.status"), self.by)

    def test_alpha_stays_monthly(self):
        row = self.by[("fund/SAMPLE_FUND_A", "full.Carhart4.alpha.estimate")]
        self.assertEqual((row[3], row[4]), ("0.0012", "decimal_monthly"))

    def test_missing_window_is_an_error(self):
        with self.assertRaises(ConvertError):
            convert_team3(self.tmp.name, ("t60_now",))

    def test_old_contract_is_rejected(self):
        path = Path(self.tmp.name) / "fit_stats.csv"
        text = path.read_text(encoding="utf-8").replace("window_id", "window_name", 1)
        path.write_text(text, encoding="utf-8")
        with self.assertRaises(ConvertError):
            convert_team3(self.tmp.name)

    # Team 4, item 2: inconsistent inputs fail clearly; valid values stay unchanged.
    def convert(self):
        return convert_team3(self.tmp.name, ("full", "t36_now"))

    def fresh(self, manifest=True):
        """A new copy of the sample run, with or without its run_manifest.json."""
        team3_sample(Path(self.tmp.name))
        if not manifest:
            (Path(self.tmp.name) / "run_manifest.json").unlink()

    def edit(self, name, change):
        """Rewrite one run file; change(rows) edits its rows (a list of dicts) in place."""
        path = Path(self.tmp.name) / name
        with path.open(newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            rows, header = list(reader), reader.fieldnames
        change(rows)
        with path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=header, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)

    def test_valid_run_gives_the_published_sample_file(self):
        self.assertEqual(render_rows(self.rows), published("funds_sample.csv"))

    def test_empty_file_still_needs_its_header(self):
        (Path(self.tmp.name) / "coefficients.csv").write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ConvertError, "coefficients.csv is empty"):
            self.convert()

    def test_header_is_checked_when_there_are_no_rows(self):
        (Path(self.tmp.name) / "performance.csv").write_text("entity_id,window_id\n", encoding="utf-8")
        with self.assertRaisesRegex(ConvertError, "performance.csv has no column"):
            self.convert()

    def test_fit_stats_without_rows_is_an_error(self):
        self.edit("fit_stats.csv", lambda rows: rows.clear())
        with self.assertRaisesRegex(ConvertError, "fit_stats.csv has no rows"):
            self.convert()

    def test_mixed_runs_are_an_error(self):
        self.edit("coefficients.csv", lambda rows: rows[0].update(run_id="another_run"))
        with self.assertRaisesRegex(ConvertError, "different runs"):
            self.convert()

    def test_mixed_releases_are_an_error(self):
        self.edit("performance.csv", lambda rows: rows[-1].update(release_id="another_release"))
        with self.assertRaisesRegex(ConvertError, "one release_id"):
            self.convert()

    def test_file_that_does_not_match_the_run_manifest_is_an_error(self):
        self.edit("series.csv", lambda rows: rows.pop())
        with self.assertRaisesRegex(ConvertError, "run_manifest.json says"):
            self.convert()

    def test_run_manifest_from_another_run_is_an_error(self):
        path = Path(self.tmp.name) / "run_manifest.json"
        manifest = json.loads(path.read_text(encoding="utf-8"))
        manifest["run_id"] = "another_run"
        path.write_text(json.dumps(manifest), encoding="utf-8")
        with self.assertRaisesRegex(ConvertError, "run_manifest.json is from another_run"):
            self.convert()

    def test_repeated_rows_are_errors(self):
        for name in ("fit_stats.csv", "coefficients.csv", "performance.csv", "series.csv"):
            self.fresh(manifest=False)
            self.edit(name, lambda rows: rows.append(dict(rows[0])))
            with self.subTest(name=name), self.assertRaisesRegex(ConvertError, "repeated|duplicate"):
                self.convert()

    def test_infinity_and_numbers_not_written_in_full_are_errors(self):
        for value in ("Infinity", "-inf", "nan", "1e999", "0.10oops", " 0.1"):
            self.fresh()
            self.edit("performance.csv", lambda rows: rows[0].update(ann_return=value))
            with self.subTest(value=value), self.assertRaisesRegex(ConvertError, "not a finite number"):
                self.convert()

    def test_values_in_percent_are_errors(self):
        cases = (("performance.csv", "ann_vol", "16"), ("performance.csv", "ann_return", "9.5"),
                 ("coefficients.csv", "estimate", "0.12"),    # Fund A's monthly alpha, 0.0012, in percent
                 ("series.csv", "excess_return", "2.5"))
        for name, column, value in cases:
            self.fresh()
            self.edit(name, lambda rows: rows[0].update({column: value}))
            with self.subTest(column=column), self.assertRaisesRegex(ConvertError, "is it in percent"):
                self.convert()

    def test_successful_fit_needs_every_coefficient(self):
        for fund, model, term in (("SAMPLE_FUND_A", "Carhart4", "mom"), ("SAMPLE_BOND_C", "EquityBeta", "mkt_rf"),
                                  ("SAMPLE_FUND_A", "Benchmark", "benchmark")):
            self.fresh(manifest=False)
            self.edit("coefficients.csv", lambda rows: rows.remove(next(
                r for r in rows if (r["entity_id"], r["model"], r["window_id"], r["term"]) == (fund, model, "full", term))))
            with self.subTest(term=term), self.assertRaises(ConvertError) as caught:
                self.convert()
            self.assertIn(f"no coefficient ['{term}']", str(caught.exception))
        self.fresh()
        self.edit("coefficients.csv", lambda rows: rows[1].update(t_stat="inf"))
        with self.assertRaisesRegex(ConvertError, "t_stat"):
            self.convert()

    def test_series_file_is_optional_unless_the_run_wrote_one(self):
        (Path(self.tmp.name) / "series.csv").unlink()
        with self.assertRaisesRegex(ConvertError, "lists series.csv"):
            self.convert()
        (Path(self.tmp.name) / "run_manifest.json").unlink()
        rows = self.convert()
        self.assertFalse([r for r in rows if ".series." in r[2]])
        self.assertIn(("fund/SAMPLE_FUND_A", "full.perf.sharpe"), lookup(rows))

    def test_performance_must_cover_the_same_funds_as_the_fits(self):
        def drop_fund_b(rows):
            rows[:] = [r for r in rows if r["entity_id"] != "SAMPLE_FUND_B"]
        self.fresh(manifest=False)
        self.edit("performance.csv", drop_fund_b)
        with self.assertRaisesRegex(ConvertError, "cover different funds"):
            self.convert()


class CommandLine(unittest.TestCase):
    """Team 4, item 2: no partial output, and a manifest beside each converted file."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *argv):
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            try:
                code = main([str(a) for a in argv])
            except SystemExit as exc:
                code = exc.code
        return code, err.getvalue()

    def test_failed_conversion_writes_nothing_and_keeps_the_earlier_files(self):
        run, out = self.folder / "run", self.folder / "out" / "funds.csv"
        run.mkdir()
        team3_sample(run)
        self.assertEqual(self.run_main("team3", run, "-o", out)[0], 0)
        before = {p.name: p.read_bytes() for p in out.parent.iterdir()}
        self.assertEqual(sorted(before), ["funds.csv", "funds.manifest.json"])
        path = run / "performance.csv"
        path.write_text(path.read_text(encoding="utf-8").replace(",0.095,", ",Infinity,", 1), encoding="utf-8")
        code, err = self.run_main("team3", run, "-o", out)
        self.assertEqual(code, 1)
        self.assertIn("not a finite number", err)
        self.assertEqual({p.name: p.read_bytes() for p in out.parent.iterdir()}, before)   # no temporary file left

    def test_team2_file_with_infinity_is_rejected_with_no_output(self):
        sample = team2_sample()
        sample["suite"]["baseline_solution"]["metrics"]["volatility"] = math.inf
        source = self.folder / "result.json"
        source.write_text(json.dumps(sample), encoding="utf-8")    # json writes it as Infinity
        code, err = self.run_main("team2", source, "-o", self.folder / "alloc.csv")
        self.assertEqual(code, 1)
        self.assertIn("Infinity", err)
        self.assertEqual(list(self.folder.iterdir()), [source])

    def test_manifest_records_where_the_values_came_from(self):
        run, out = self.folder / "run", self.folder / "funds.csv"
        run.mkdir()
        team3_sample(run)
        self.assertEqual(self.run_main("team3", run, "-o", out, "--windows", "full,t36_now")[0], 0)
        manifest = json.loads((self.folder / "funds.manifest.json").read_text(encoding="utf-8"))
        self.assertEqual((manifest["run_id"], manifest["release_id"]), (RUN, "made_up_sample"))
        self.assertEqual(manifest["options"], {"windows": ["full", "t36_now"], "model": "Carhart4"})
        self.assertEqual(manifest["output"]["sha256"], hashlib.sha256(out.read_bytes()).hexdigest())
        inputs = {i["file"]: i["sha256"] for i in manifest["inputs"]}
        self.assertEqual(sorted(inputs), ["coefficients.csv", "fit_stats.csv", "performance.csv",
                                          "run_manifest.json", "series.csv"])
        self.assertEqual(inputs["performance.csv"], hashlib.sha256((run / "performance.csv").read_bytes()).hexdigest())
        self.assertEqual(manifest["upstream"]["run_id"], RUN)
        self.assertFalse(manifest["team4_validated"])
        source = self.folder / "result.json"
        source.write_text(json.dumps(team2_sample()), encoding="utf-8")
        self.assertEqual(self.run_main("team2", source, "-o", self.folder / "alloc.csv")[0], 0)
        manifest = json.loads((self.folder / "alloc.manifest.json").read_text(encoding="utf-8"))
        self.assertEqual((manifest["run_id"], manifest["upstream"]["units"]["volatility"]),
                         ("made_up_result", "annual_decimal"))


if __name__ == "__main__":
    unittest.main()
