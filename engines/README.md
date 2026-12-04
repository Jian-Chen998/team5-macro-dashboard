# Macro engines

`macro_engines.py` computes the eight risk signals from the Sep 22, 2026 strategy memo. It writes one CSV per signal in the dashboard's format.

## Run it

You need Python 3.12 or newer, plus `pandas` and `xlrd` (`pip install -r engines/requirements.txt`).

```bash
python engines/macro_engines.py fetch --raw <folder>
python engines/macro_engines.py build --macro <folder>/macro_monthly.csv -o <out folder>
python engines/test_macro_engines.py
```

`fetch` downloads the public source files into `<folder>` and keeps them byte for byte as downloaded. It then writes `macro_monthly.csv` in Team 1's long format (`period, series_id, value, source_id`) and `pull_info.json`. That file holds the release id `public_<date>` and, for each source file, when it was retrieved (UTC), its SHA-256 and size, plus each series' first and last observation, its count and its last full month.

`build` writes `<out folder>/<entity>.csv`, one file for each of the eight signals. The public page loads the files in `inputs/` by itself (see "Updating the public page" below). For a local copy of the page, select the files with **Load data files**.

`build` also writes `<out folder>/signals.manifest.json`, the build details:

- `inputs`: SHA-256 of `macro_monthly.csv`, `macro_mtd.csv` and, with `--team1-release`, Team 1's `MANIFEST.json` and `factors_monthly.csv`. `pull` repeats `pull_info.json`.
- `code`: SHA-256 of `macro_engines.py`, the git commit, and whether the engine differs from that commit. `run`: the GitHub Actions run ID, or `local`.
- `signals`: for each file, its SHA-256 and row count, its last full month, the last month of each input series, and the month-to-date reading if any (date, trading days, each input's last day). For ERP, `cape_month` is the CAPE month that a month-to-date reading uses.
- `fingerprint`: one hash of the engine code, the input files, the release id and `--public`. `build_id` is its first 12 characters.
- **Approval.** Rows are `validated = TRUE` only with `--approval <file>`, where the file is `{"fingerprint": ..., "approved_by": ..., "approved_on": ...}` and names this exact fingerprint. Changed code or data gives a new fingerprint, so an old approval does not carry over: the rows stay `FALSE` and `build` prints a warning.

The page checks the manifest against the eight files when it loads them: same release, same SHA-256 (Windows line ends are read as Unix ones), and no `TRUE` rows without an approval. If any check fails, it shows no signal and says why. It shows the details under Method, "Data version and build", and adds `provisional`, `cape_month`, `build_id` and `code_commit` to the exported table.

To take stock market returns from a Team 1 release instead of the French file, add `--team1-release <release folder>` to `build`. The release's `MANIFEST.json` must say `validation_passed: true`. The momentum rows then carry that release's id and `data_status`.

## The eight signals

| entity | Level (what "Today" shows) | Source | Score |
|---|---|---|---|
| `real_rate` | 10-year Treasury yield minus headline CPI inflation over the past 12 months. Core CPI is also included as `level_core`. | FRED DGS10, CPIAUCSL, CPILFESL | 36 months (the memo's "36-month bands") |
| `breakeven` | 10-year Treasury yield minus 10-year TIPS yield | FRED DGS10, DFII10 | 120 months |
| `term_premium` | 10-year term premium from the Kim-Wright model | FRED THREEFYTP10 | 120 months |
| `erp` | Earnings yield (1 / CAPE) minus the 10-year Treasury yield. | Shiller CAPE (shillerdata.com), FRED DGS10 | 120 months |
| `volatility` | VIX, monthly average | FRED VIXCLS | 120 months, **downside semi-deviation** (memo). `z_score_standard` holds the usual score. |
| `momentum` | US stock market total return over 12 months. Also includes `risk_adjusted_12m` and `risk_adjusted_3m`. | French Data Library, US market (Team 1's source) | 120 months, on the 12-month return divided by its annualized volatility (memo) |
| `yield_curve` | 10-year minus 2-year Treasury yield. Also includes `chg_1m`, the memo's 30-day velocity, and `chg_3m_10y` and `chg_3m_2y`, the 3-month moves of each yield, from which the dashboard labels the curve regime (bull or bear, steepening or flattening). | FRED DGS10, DGS2 | 120 months |
| `credit` | Moody's Baa corporate yield minus 10-year Treasury yield. Also includes `hy_oas` and `ig_oas` (ICE BofA). | FRED BAA10Y, BAMLH0A0HYM2, BAMLC0A0CM | 120 months |

Every signal has `level`, `z_score`, `chg_3m`, `chg_1y` and `percentile` for each month, so the history chart has a full line. `percentile` is the share of months in the score's window with a reading at or below this one, on the same series as the score (the memo asks for a percentile rank for the equity risk premium; all eight have one).

## Rules

- **Monthly data.** Daily series become monthly averages, the same way Team 1's FRED loader does it. The current, unfinished month is left out.
- **Decimals.** Rates, spreads and returns are decimals (0.025 means 2.5%). The VIX is an index level. Scores are in standard deviations.
- **Score.** Each month is scored against the window of calendar months ending with it: `(value − mean) / standard deviation`. A month gets a score only when it has a value itself and at least 80% of its window has data (96 of 120 months, 29 of 36). Months before a series starts count as missing, so its first months are scored as soon as they reach 80%. Missing months are skipped, never filled. Sums use exact floating-point addition around the mean; a window whose values are all equal has no spread and gets no score.
- **Finite numbers only.** Momentum's risk-adjusted ratios divide only by a positive volatility (12 equal monthly returns have none, so no ratio). Any infinite value stops the build with an error rather than reaching a file.
- **Downside semi-deviation (VIX).** This is the memo's formula: sqrt((1/N) × sum over months below the mean of (X − mean)²), where N is the number of months in the window.
- **Month to date (provisional).** `fetch` also writes `macro_mtd.csv`, which holds the current month's daily values so far for each daily series (one row per day, `period, series_id, date, value, source_id`). `build` reads it automatically when it sits next to `macro_monthly.csv`; use `--no-mtd` to skip it. Six signals get a provisional reading: breakeven, term premium, ERP (month-to-date 10-year yield with the latest monthly CAPE; the manifest's `cape_month` says which), VIX, yield curve and credit. The real rate and momentum use monthly data, so they have none. **One cutoff per signal:** all of a signal's inputs are cut at the earliest last day among them, and only then averaged, counted and used for the curve's 3-month moves. So a reading dated 7 December uses no 8 December data, even if one input already has it. A provisional reading needs at least 5 trading days in every input. Its rows are dated with the cutoff (`YYYY-MM-DD`), scored like a full month against the window ending with this month, and carry an extra `mtd_days` metric (the fewest days among the inputs) that the dashboard uses to label them. When the month ends, the next run replaces them with the full-month reading.
- **Missing stays missing.** For example, BLS published no CPI for October 2025. So the real rate has no reading for October 2025, and none for October 2026, because its 12-month inflation needs the October 2025 CPI. The latest real rate is therefore September 2026.
- **Status.** Every row is `real` and `validated = FALSE` until Team 4 approves that exact build (see the manifest above). With `--team1-release`, momentum rows carry Team 1's status instead.

## Choices to confirm with the engine owners

- **Credit.** On FRED, the ICE BofA HY and IG spreads now cover only the last 3 years, which is too short for a 10-year score. So the score uses Moody's Baa minus Treasury (from 1986). The ICE spreads are included as extra metrics. The Merton distance-to-default overlay needs CRSP and Compustat; it is not in this script.
- **Term premium.** The memo allows ACM or Kim-Wright. Kim-Wright is on FRED. ACM is published by the New York Fed as a spreadsheet and could replace it.
- **Breakeven.** This is the plain 10-year breakeven. The memo's TIPS liquidity adjustment is not applied.
- **Momentum.** This uses the US market only. The memo also names the Nasdaq-100 and sector indices.
- **Logs for skewed series.** Credit spreads and the VIX never fall below zero and have long right tails. Over the 10 years to Nov 2026, their skew is 1.35 and 2.20, and about 0.6 on logs. The page's Methodology section also scores both on their logs, with the same rules, as a check. On data to Nov 2026, the raw and log scores gave the same level (Normal, Watch or Alert) in 78% of the past 120 months for credit spreads and 93% for the VIX. On logs, credit spreads were beyond ±1.5 in 28% of those months instead of 13%. The published score stays on raw values. The other six signals take values at or below zero, except the breakeven, which is skewed to the left.
- **VIX check against the memo.** On daily VIX over the 10 years to Sep 22, 2026, the usual score of 14.28 is −0.60; the memo says −0.66. The memo's formula gives a downside deviation of 3.75 and a score of −1.16; the memo says about 3.20 and −1.63. The memo's figures look rounded or come from a different window. The script follows the memo's formula as written, on monthly averages.

## Updating the public page

The public page reads `inputs/<entity>.csv` automatically.

**Automatic.** A GitHub Actions job, `.github/workflows/refresh-signals.yml`, refreshes these files every weekday at 14:00 UTC, when FRED has the previous day's values. The job runs the tests, downloads the data, builds with `--public`, and pushes to both `main` and `gh-pages`. It commits `signals.manifest.json` with new signal files, or when the build fingerprint changes; a run that changes only the build time commits nothing. It also runs when `macro_engines.py` changes. To run it now, open the repository's **Actions** tab, choose **Refresh signals**, then **Run workflow**. If a source changes its format, the job fails, and GitHub emails the repository owner.

**By hand:**

```bash
python engines/macro_engines.py fetch --raw <folder outside the repo>
python engines/macro_engines.py build --macro <folder>/macro_monthly.csv --public -o inputs
```

Then commit the eight files in `inputs/` and push to `main` and `gh-pages`.

All inputs are public. ICE BofA data has its own terms of use, so `--public` leaves out the `hy_oas` and `ig_oas` metrics. The credit score does not use them. Without `--public`, they stay in your local files.
