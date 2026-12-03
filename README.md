# Team 5 dashboard shell

**Live page:** https://jian-chen998.github.io/team5-macro-dashboard/

Open `dashboard.html` in any browser. No install needed.

The page itself does not compute any engine. `engines/macro_engines.py` computes all eight signals from public data and writes one CSV per signal; see [engines/README.md](engines/README.md). The public page loads them from `inputs/`, and a GitHub Actions job refreshes them every weekday, including provisional month-to-date readings. Until a signal's CSV is loaded, its row shows "Awaiting data". The only built-in row is the VIX example from the Sep 22, 2026 strategy memo.

## How to give us your engine's numbers

Make one CSV per engine with these columns:

`date, entity, metric, value, unit, release_id, data_status, validated`

The format follows Team 1's data conventions (`config/conventions.yaml` in their repo), so the same rules apply across teams.

| Column | Meaning |
|---|---|
| `date` | Data date. `YYYY-MM` for monthly data (Team 1's `period` format) or `YYYY-MM-DD` for daily data. A column named `period` is also accepted |
| `entity` | Engine id, exactly as in the table below |
| `metric` | `level`, `z_score`, `chg_3m`, `chg_1y` (optional: `z_score_standard`) |
| `value` | Number. Leave blank if not available. Do not write 0 for missing |
| `unit` | `decimal` for rates, yields, spreads and returns; `index` for index levels such as the VIX; `sd` for Z-scores |
| `release_id` | Team 1's release you built from, e.g. `data_v1.0`. For data you pulled yourself, use a short id with the download date, e.g. `fred_2026-10-20` |
| `data_status` | `real`, `synthetic` or `placeholder`, as in Team 1's tables |
| `validated` | `TRUE` only after Team 4 has checked it, otherwise `FALSE` |

Engine ids and owners:

| entity | Engine | Owner |
|---|---|---|
| `volatility` | Volatility regime (VIX) | C |
| `momentum` | Equity momentum | C |
| `erp` | Equity risk premium | C |
| `real_rate` | Real Treasury rate | D |
| `breakeven` | Expected inflation (break-even) | D |
| `term_premium` | Bond term premium | D |
| `yield_curve` | Yield curve (2s10s) | D |
| `credit` | Credit risk premium | E |

Rules:

- **Decimals, never percent.** 0.025 means 2.5%. FRED publishes yields in percent, so divide by 100 first. The dashboard shows decimals as percent and changes as percentage points (pp).
- **Missing stays missing.** Leave the value blank; no zero fill, no forward fill.
- **Only `real` rows count as signals.** Synthetic and placeholder rows are shown with a tag and left out of the key takeaway and the joint warning.
- Z-scores use the common −3 to +3 scale. If you send several dates, the dashboard uses the latest date for each metric.
- Files in the earlier format (`data_version`, no `data_status`) still load, but show "Status missing" until `data_status` is added.

## Where to put your file

Save it as `inputs/<entity>.csv`, for example `inputs/credit.csv`, and commit it to the repo. When the page is opened from its web address (GitHub Pages), it reads every `inputs/<entity>.csv` automatically. When you open `dashboard.html` as a local file, use **Load data files** instead (under "For teams" near the bottom of the page).

## Adding Team 2 and Team 3 results

The page also has an **Asset allocation** panel (Team 2) and a **Fund report cards** panel (Team 3). `adapters/convert.py` turns each team's output into the same CSV format. It uses only the Python standard library and contains no model logic.

```bash
# Team 2: dashboard_result.json comes from allocation_dashboard.export_result
python adapters/convert.py team2 path/to/dashboard_result.json -o inputs/allocation.csv

# Team 3: the run folder holds fit_stats.csv, coefficients.csv and performance.csv
# (and series.csv and run_manifest.json when Team 3 wrote them)
python adapters/convert.py team3 path/to/run_folder -o inputs/funds.csv
```

Then load the CSV with **Load data files**. For Team 3, `--windows` picks the windows (default: whichever of `full,common,t36_now,t36_1y` the run has; `common` is Team 3's common window, 2017-06 to 2026-06, the same months for every fund) and `--model` picks the equity model (default `Carhart4`).

- **Efficient frontier:** when Team 2's result has a `frontier` block, the allocation panel draws a **Risk and return** chart: the frontier curve, the lowest-risk mix, and the reference and suggested portfolios. What-if cases use their own assumptions, so they are not drawn on it. Failed frontier points break the curve.
- **Asset names:** the converter takes each asset's readable name from Team 2's `source.assets[].jpm_label` and writes it as a `name` row (for example "U.S. Large Cap" for `us_large_equity`). Without a label, the page shows the id with spaces.
- **Return over time:** when the run folder has `series.csv`, the fund panel draws each fund's cumulative return above cash next to the part its factor model explains. Team 3 writes monthly series for `full` and `common` only.
- **Sharpe interval:** `sharpe_ci_low` and `sharpe_ci_high` are shown under each Sharpe ratio as its 95% interval.

- **Checks before writing:** the converter stops with an error and writes nothing if the input mixes runs or releases; repeats an asset, record or fund row; declares a unit other than decimals; has a number that is not finite or not written in full (such as `Infinity` or `0.10oops`); has a number far outside its unit's range, a sign that it is in percent; or has a successful fit without all of its coefficients. Team 3's `series.csv` and `run_manifest.json` may be absent. When the manifest is there, the files must match its run, release and row counts.
- **Manifest:** next to each output, the converter writes `<name>.manifest.json`: the SHA-256 of each input file, the run and release, the options, the converter's own SHA-256 and git commit, the output's SHA-256, and the run details Team 2 or Team 3 recorded, without local folder paths. The output and its manifest replace earlier files in one step.
- **Restricted data:** results built from Team 1's real release are restricted. `inputs/allocation.csv`, `inputs/funds.csv` and their manifests are in `.gitignore`, so keep them out of this repo and share them only as your team agrees.
- **Validated:** rows are marked not validated unless you pass `--team4-validated`, which is only for a file Team 4 has checked.
- **Team 3 rules kept:** bond fund alpha is never shown, alpha stays monthly, and "insufficient history" is shown as no result.
- **Benchmark comparison:** with Team 3's contract 1.5 or later (current: 1.6, on Team 1's `data_v1.1`), the converter also reads each fund's benchmark proxy, its `Benchmark` model and the columns `active_return`, `tracking_error`, `information_ratio` and `n_obs_relative` in `performance.csv`. The fund panel then shows an **Against its benchmark** table. Blank values stay blank: a fund without a proxy shows "No single benchmark fund", and a proxy with too little history for the period shows "Benchmark history too short". Older run folders without these columns still convert; the table is simply not shown.
- **Samples:** `inputs/samples/` holds made-up files for testing the layout. They did not come from either team's code and are marked synthetic. `python adapters/make_samples.py` rebuilds them, and `python adapters/test_convert.py` runs the tests.

## Using the page

- **The question and the answer**: the page opens with a neutral question, "Is investment risk adequately compensated?", and a dated answer written from the data: one line for the long-term signals and one for the short-term. Next to it, a key chart shows the bond term premium and the equity risk premium scores over the last 10 years, with a one-sentence caption that adds what the answer does not say (on an equity risk premium Alert, how often that happened over the past 10 years); hover it to read each month. Under the answer, a short block says who the page is for, who made it and which data version it shows.
- **Two alert levels** (Ron, 20 Nov 2026): a score beyond ±1 is a **Watch**, an early sign; beyond ±1.5 is an **Alert**, the level in First Bank's strategy memo. Alert is drawn solid, Watch outlined, Normal gray, and every color comes with a text label. The levels are fixed in advance and do not move with the results.
- **Snapshot** (formerly the signal desk): a framed panel with one row per holding period (long-term: years; short-term: weeks to months) and one cell per signal. Each cell shows the score, one tag with the level and its side (for example "Alert (low)") and the change since the month before (for example "▲ +0.19 since Oct"); a change of 0.5 or more is marked "big move". A date shows only when a signal lags the newest data (for example "Sep 2026 · 2 months behind"). Click a cell to open its history. The header says what a score means and states the two levels; it is the only place on the page that does, with the details in the FAQ. Row heads count the levels and leave out levels with none. Stock market signals come first in each row. **Now** shows the cells and **Over time** shows every month.
- **History**: opens under the Snapshot cells. Click a cell or pick a signal in the menu to see how it has moved; until someone picks one, it shows the first signal on Alert, and **Close** hides it. A side card shows today's score and level, the reading itself in words, how many months in a row it has been there (left out on Alert, where the past Alert periods line says it), where it sits between Alert low and Alert high, and how it compares with the month before and a year earlier. It draws every date the owner has sent, with no filling between dates. Switch between **Score** and **Level**, pick **1Y / 3Y / 5Y / All**, hover or use the arrow keys to read each point, and open **Show the numbers** (its label gives the count and the dates) for a table. **How to read this chart**, folded below, explains the shading and how past Alert periods are counted. **Download CSV** saves every number the page has for that signal, all dates, in the input format above (one row per date and measure). To get a line, send several dates in your CSV; with one date the panel shows a single point.
- **Past Alert periods**: under the history chart, a small table of each signal's past runs of months with the score beyond ±1.5, one row for high and one for low, over its whole history: how many, the typical (median) length and the longest, plus a full list. When a signal is on Alert, a line above the table says how long today's Alert has run and whether it is already longer than any past one on the same side. A period that is still going, or that is cut off by the start of the data or a missing month, is listed but not counted, since its full length is unknown (explained under "How to read this chart"). Shown only once a signal has 24 months of scores. It describes the past; it does not say how long a reading will last.
- **Over time**: the Snapshot's second view, a heatmap with one row per signal and one column per month (5Y, 10Y, 20Y or All). Blue is low, orange is high, and darker means more unusual. A last row marks the months when the memo's combined warning (low VIX and tight credit) was on, and a line above says whether it is on now. A link ending in `#heatCard` opens this view.
- **How often**: the share of the past 120 months each signal spent beyond ±1 and beyond ±1.5, in the Full numbers table, and pooled across the signals in the FAQ answer on Watch and Alert, so a Watch is not read as an alarm.
- **Limits: what this page can and cannot tell you**: that the signals cannot say when prices will move or how long a reading will last, why the Team 2 and Team 3 panels show samples (Team 2's results stay internal; Team 3 publishes its own), what public data supports and what paid data would add, the fixed rules, and that Team 4 has not validated the numbers yet.
- **Section bar**: sticks to the top while you scroll, highlights the section in view and shows today's count of Alert, Watch and Normal signals with the newest data date. When the links do not fit (on phones), the bar scrolls sideways: the edge that hides more links fades, and the highlighted section moves into view as you scroll the page.
- **Key chart periods**: 5Y, 10Y (the default), 20Y or All.
- **Shareable links**: the address keeps the chosen signal and periods, for example `?signal=erp&period=5y&view=level&key=20`. Opening such a link goes straight to that history. **Copy link** in the history copies it, and the back button undoes each choice.
- **Readouts and keyboard**: hover or tap a heatmap cell or a zone bar to read its numbers. Snapshot cells are links, so the keyboard (Tab, then Enter) opens each history.
- **FAQ**: six short answers: Watch and Alert (with how often signals pass each level), why a signal can stay on Alert for years (with the typical and the longest past Alert period), update timing, the VIX method, logs for skewed signals and the term premium model. Points the Limits section already makes (advice, data sources, the Team 2 and 3 samples, validation) are not repeated.
- **Folded sections**: Full numbers, Method and About the data open on click, so the page stays short. The Asset allocation and Fund report cards panels are folded too, with a status line under each heading (for example "Illustrative sample data, not a client result"); **Allocation & funds** in the section bar opens both.
- **Full numbers extras**: under each score, its change since last month; under each reading, its percentile in plain words ("Higher than 98% of the past 10 years"); for the yield curve, the regime over the last 3 months (bull or bear, steepening or flattening).
- **Method**: a table of each signal's formula, source, score window and update schedule. Under it, **Raw and log scores** is a robustness check for credit spreads and the VIX, which never fall below zero and have long right tails (Ron, 20 Nov 2026). Each is also scored on the log of its value, with the same window and rules, and the table compares the two: skew, today's score and level, the share of the past 120 months beyond ±1.5, how often both give the same level, and today's percentile, which logs do not change. The published score stays on raw values.
- **Asset allocation**: pick any two portfolios (reference, suggested or a what-if) to compare their weights, expected return and volatility. A what-if with no solution says so instead of showing weights. **Where the risk comes from** follows the right-hand pick.
- **Fund report cards**: filter stock or bond funds, sort by return, Sharpe ratio, volatility, alpha or (with benchmarks) active return and information ratio, and tick up to three funds to see them side by side. A line under the panel, shown even when it is folded, links to Team 3's own site (https://team3-dashboard-site.vercel.app/), which has its real results and full analysis; the page links to it rather than copying its numbers.
- **Show sources and details**: shows owners, planned sources, release IDs and technical columns. They are hidden by default so the page reads cleanly for a portfolio manager.
- **Export table (CSV)** saves one row per signal, as in Full numbers, with a plain-language "what it means" column. **Print / save as PDF** prints the page with your current choices, every folded section open and both Snapshot views.
- **For teams** (folded, under the page tools): the tools teams use to load and test data, kept out of a reader's way. Loaded files and placeholder data stay in that browser tab only; reloading the page goes back to the published data.
  - **Load data files**: pick one or several CSVs. A Team 2 or Team 3 file replaces everything its panel showed, sample included, and opens that panel; old and new results never mix. Signal rows are added to what is there, and for the same signal, month and measure the row loaded last wins. If a file cannot be used (wrong format, a Team 2 file missing its portfolio or asset rows, or one team's results in two files), nothing changes. A note under the buttons says what was loaded or why not.
  - **Download CSV template**: a starting file in the input format.
  - **Preview with placeholder data**: fills empty rows with made-up numbers tagged TEST. Never present these as real.
  - **Clear loaded data**: drops every loaded row, leaving only the built-in memo example.
  - **Terminal view**: a dark trading-desk look with a local clock. The data colors stay the same: blue is low, orange is high, solid for an Alert and outlined for a Watch. It lasts for this visit only: the page always opens in the standard view. **Standard view** switches back.

`inputs/template.csv` is a starting file.
