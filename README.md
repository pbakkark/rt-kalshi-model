# RT × Kalshi model

Predicting the Rotten Tomatoes "All Critics" Tomatometer score that Kalshi
settles on: a single reading at 10:00 AM ET on the Monday after wide release.

## Folder layout

```
scripts/          data-collection and modeling scripts
data/kalshi/      Kalshi markets, outcomes, price history, trades, order books
data/rt/          Rotten Tomatoes film details and hourly score snapshots
data/model/       modeling table and model results
```

## Backlog: data that might give an edge

Pre-release facts (genre, rating, timing, cast) added nothing beyond the
price in our tests (Step 5). An edge is more likely from information that reaches the price late,
or from patterns where the market under-reacts.

| # | Data | Why it could help | Cost / effort | Status |
|---|---|---|---|---|
| 1 | Kalshi individual trades and order book | Price moves from 14 to 7 days out tend to continue (under-reaction); trades show large orders and momentum in detail | Free, Kalshi API | **Trades: done, no reliable edge found** (Dec 16; `flow_analysis.py`). Following the flow loses money; no momentum. **Order books: collecting hourly** for the review-lag test |
| 2 | Review embargo and press-screening news | Studios hide weak films from critics; targets the "too optimistic about weak films a week out" lead | Free, trade press and critics' posts | **Historical: done** (Dec 16; `review_timing.py`). Late reviews = market too high a week out, gone by Wed. **Live log started**: `data/embargo/embargoes.csv` |
| 3 | Polymarket Rotten Tomatoes markets | Same films, same 10 AM ET snapshot; price gaps between venues. Polymarket is "at least X" (60+ = Kalshi above 59); much smaller volume | Free public data; check whether you can trade there from the US | Done: Kalshi was usually right when they disagreed; no reliable Kalshi edge found. Polymarket international closed to US (Step 9) |
| 4 | Release type and distributor | Biggest Friday misses were small/streaming releases | Free TMDB API key (you get it) | Done: TMDB carries information, but it added nothing beyond Kalshi's price in our tests (Step 10) |
| 5 | Metacritic | Low early Metascore + healthy Tomatometer = mildly positive reviews that could tip rotten | Public pages, moderate effort | Done: no reliable edge once look-ahead is removed; Thursday lead being collected live (Step 11) |
| 6 | First social reactions, Letterboxd | Reactions appear days before reviews | Hard: X API paid, Letterboxd has no API | Low priority |
| – | Snapshots' average rating and Top Critics split | Average near 6/10 = many borderline reviews, score more likely to swing | Already collected | Average rating: tested with final values (Step 11), no signal found. Top Critics split: test after a few release weeks |

## Step 1: pull Kalshi data

Open Terminal and run:

```
cd ~/Documents/rt-kalshi-model
python3 scripts/kalshi_pull.py
```

No account, API key or installs needed. It takes a few minutes the first
time; reruns only re-download films whose markets are still open.

Faster test run with metadata only (no price history):

```
python3 scripts/kalshi_pull.py --skip-candles
```

### What you get

| File | One row per | Key columns |
|---|---|---|
| `data/kalshi/events.csv` | film | movie, settle_time, final_score, total_volume, status |
| `data/kalshi/markets.csv` | strike contract | strike, result, last price, volume |
| `data/kalshi/candles/<film>.csv` | strike × hour | price, bid/ask, volume, open interest |
| `data/kalshi/raw/` | – | untouched API responses |

`final_score` comes from Kalshi's recorded settlement value, or is inferred
from which strikes paid out. `score_lower_bound`/`score_upper_bound` show the
range the strikes pin down; `score_check` flags any disagreement.

`data/kalshi/training_films.csv` is the clean list used for modeling:
settled films only, with an exact score and price history (no TV, no
never-traded duplicates, no head-to-head markets). To rebuild it from the
saved data without downloading anything: `python3 scripts/kalshi_pull.py --offline`

## Step 2: what the market expected, and how accurate it was

```
python3 scripts/market_analysis.py
```

Needs pandas and numpy (`pip3 install pandas numpy`). Writes to
`data/kalshi/analysis/`:

| File | One row per | What it is |
|---|---|---|
| `checkpoints.csv` | film × checkpoint | market's implied score, 80% range, error vs settled score |
| `strike_probs.csv` | film × checkpoint × strike | contract price vs whether it paid out |
| `curve.csv` | film × 6-hour step | implied score over the final 14 days |
| `quality.csv` | film | listing date, liquidity, spread, flags (thin, wide spread, ...) |
| `summary.txt` | – | headline results |

Checkpoints are hours before the Monday 10 AM ET snapshot: T-14d, T-7d,
Thu, Fri, Sat, Sun, Mon 6am, final hour.

## Step 3: Rotten Tomatoes snapshots

Reads each film's public Rotten Tomatoes page (one request per film per
snapshot, a few seconds apart) and records the Tomatometer, exact fresh and
rotten counts, Top Critics, average rating and audience score. The page
addresses come from Kalshi's own settlement links.

```
python3 scripts/rt_snapshot.py --now        # test: snapshot every open film once
caffeinate -i python3 scripts/rt_snapshot.py --loop   # keep collecting (leave window open)
python3 scripts/rt_snapshot.py --backfill   # one-time: details for every settled film
```

`--loop` snapshots hourly once a film is within 8 days of settlement and
every 6 hours before that, and refreshes the Kalshi film list daily.
`caffeinate -i` keeps the Mac from sleeping while it runs (plug it in).
Stop with Ctrl+C; re-running picks up where it left off.

| File | One row per | What it is |
|---|---|---|
| `data/rt/snapshots.csv` | film × snapshot | score, fresh/rotten counts, Top Critics, audience (appended) |
| `data/rt/films.csv` | film | release date, MPAA rating, genres, director, producers, cast, review counts |
| `data/rt/urls.csv` | film | Rotten Tomatoes page used; edit `rt_url` to fix a wrong/missing page |

Note: individual reviews (who, when, which outlet) aren't on the public film
page, so they aren't collected here; see Step 4.

## Step 4: individual reviews with timestamps (Apify, paid per review) — PARKED

Status (Dec 16, 2026): every low-cost Apify review scraper tried was deprecated
or removed (Rotten Tomatoes' review feed now needs a page-issued token), so
nothing has been pulled. The script is kept for if a working scraper appears;
Step 3's hourly snapshots are the source of score history for now.

Uses an Apify Rotten Tomatoes review scraper (automation-lab's first, then
shahidirfan's; any marked deprecated are skipped, and `--actor owner~name`
picks one). The script reads the scraper's own input form, so no settings
are hard-coded. Each run is capped at `--max-cost` (default $2); Apify's free
plan includes $5 of usage a month. Needs a free Apify
account and its API token (Apify Console -> Settings -> API & Integrations).
The first run asks for the token and saves it to `.apify_token` here.

```
python3 scripts/rt_reviews.py --test     # 6 films (~$1.50), then checks the timestamps
python3 scripts/rt_reviews.py --films KXRT-SEN KXRT-DUNE   # specific films
python3 scripts/rt_reviews.py --check    # re-run the check (e.g. after more snapshots)
```

The check rebuilds each film's score from reviews timestamped before
Kalshi's settlement time and compares it with the settled score (and with our
hourly snapshots), separately for each timestamp Rotten Tomatoes provides.

| File | One row per | What it is |
|---|---|---|
| `data/rt/reviews.csv` | review | critic, outlet, Top Critic, fresh/rotten, original score, timestamps |
| `data/rt/review_check.csv` | film × timestamp type | rebuilt score vs settled / observed score |
| `data/rt/reviews_raw/` | film | untouched Apify output |

## Step 5: modeling table and first model

```
python3 scripts/build_features.py   # -> data/model/films.csv (one row per film)
python3 scripts/first_model.py      # -> data/model/summary.txt and friends
```

`films.csv` joins the market checkpoints with pre-release facts only (genre,
MPAA rating, timing and holiday weekends, crowding, sequel flags, director and
lead-cast track record from earlier films). Today's Rotten Tomatoes numbers
are deliberately excluded: they come from after settlement.

`first_model.py` predicts each film using only films that settled before it,
so its results reflect what live trading would have seen.

Findings so far (Dec 16, 2026): pre-release facts didn't beat the market in our tests;
the one lead is that a week out the market is too optimistic about films it
already expects to be weak (implied < 60). Treat that as a hypothesis to
track on new films, not a proven edge.

## Step 6: Kalshi trades and order books (backlog #1)

```
python3 scripts/kalshi_trades.py     # every trade, every film (first run 30-60 min; resumable)
```

Queries Kalshi's live and historical trade endpoints for every strike and
merges them. Re-runs only fetch new trades (settled films are skipped once
saved). `data/kalshi/trades_summary.csv` checks the trades against Kalshi's
reported volume for each film.

Order books have no history on Kalshi, so they are recorded going forward:
the Step 3 loop (`rt_snapshot.py --loop`) now saves every open film's order
book each time it takes a Rotten Tomatoes snapshot.

| File | One row per | What it is |
|---|---|---|
| `data/kalshi/trades/<film>.csv` | trade | time, strike, contracts, price, taker side, block trade flag |
| `data/kalshi/trades_summary.csv` | film | trades, contracts, coverage of reported volume |
| `data/kalshi/orderbooks.csv` | strike × snapshot | best bid/ask, sizes, depth within 5c, top 10 levels |

Analysis: `python3 scripts/flow_analysis.py` -> `data/model/flow_summary.txt`.
Findings (Dec 16, 2026, 1.85M trades): net buying or selling over the
previous 24-72h does not predict where the score settles relative to the
price, and following the flow loses money after fees and the spread. Heavy
trading in the 1-3 days before Thu-Sat goes with a slightly lower settlement
than implied, but it does not price strikes better than the market.

## Step 7: review timing and the embargo log (backlog #2)

```
python3 scripts/review_timing.py    # -> data/model/review_timing.csv + _summary.txt
```

There's no archive of review embargoes, so the script reads review arrival
from the market itself: the first hour the market's 80% range for the score
falls to half its earlier width. Checked against reported embargo times
(Superman, Thunderbolts, Kraven within an hour; Minecraft, Weapons right day;
Borderlands a day early because of its social reactions).

Findings (Dec 16, 2026, 215 films):

| Reviews arrived (ET, release-week) | Films | Settled vs price a week out | Weak films (<60) |
|---|---|---|---|
| Before the final week (festival etc.) | 45 | +0.2 | – |
| By Wednesday 10 AM | 68 | -0.4 | -3.1 (n=18) |
| Wednesday 10 AM to Thursday 4 PM | 82 | -3.4 | -6.3 (n=34) |
| After Thursday 4 PM | 20 | -3.3 | -5.8 (n=10) |

Wide releases open Friday; Kalshi reads the score the following Monday 10 AM ET.
Weak + late films (44): 70% settled below the week-out price, but the misses
range from -36 (Other Mommy) to +18 (Insidious: Out of the Further).

The market corrects before reviews arrive: by Wednesday 10 AM, "no reviews
yet" no longer predicts a miss. So the edge, if any, is knowing about a late
embargo by about a week out. That's what the live log is for.

`data/embargo/embargoes.csv`: one row per open film. Embargo dates usually
surface in trade press / @EmbargoLiftsFor 1-4 weeks ahead; a film with no
announcement inside two weeks is itself a warning sign. Update it before each
film's T-7d (the Monday a week before settlement).

## Step 8: Monday watchlist and paper trading

```
python3 scripts/watchlist.py            # films settling in the next 10 days
python3 scripts/watchlist.py --all      # every open film
python3 scripts/watchlist.py --paper    # also log rule A and rule B strikes as paper trades
```

Run Monday ~10 AM ET. Live Kalshi prices (no account needed), standard
library only. For each open film: expected score and 80% range, embargo
status (from `data/embargo/embargoes.csv` and the latest RT snapshot),
whether the trading window is open (8 days out until Wednesday 10 AM ET of
release week), and a verdict:

- **SETUP**: expected < 60, reviews due after Wed 10 AM ET or no date
  announced, window open.
- **watch**: same, but the window isn't open yet or the embargo is unknown.
- **rules** column: `A` = SETUP (the locked rule A); `B` = expected < 60 with
  the window open, whatever the review timing (added December 17, 2026).
  Rule B is the primary test; rule A is a subgroup of it, tracked to see whether
  late reviews add anything. The two are never added together.

**Why rule B (December 17, 2026 recheck, 63 weak films 2024-2026):** the
late-review filter added nothing measurable. Weak films with early reviews
settled 3.1 below the week-out price (median -4.0), and buying No on their
10-90c strikes made +$0.82 per film, versus +$0.51 for weak + late films.
Outliers don't drive the weak-film gap: median -4.5, 20%-trimmed mean -5.6, 44
films settled lower vs 19 higher (not-weak films: 72 vs 83). The gap was much
bigger in 2024 (-13) than since (about -4), so expect a few cents a contract at
best. The statement below that on-time weak films "went the other way" came
from an hour-by-hour price check, not from settled scores; the per-film
results above are the better guide.

**Does "weak" depend on how the tails are filled in? (December 18, 2026)**
```
python3 scripts/tail_robustness.py   # -> data/model/tail_robustness.txt
```
The expected score needs a guess about scores below the lowest strike and above
the highest. The current method spreads that down to 0 and up to 100, which pulls
expected scores down a little. Rechecked with tails within 10 or 3 points, a
fitted normal curve, and the median instead of the mean:

| Method | Weak films | Dropped out | Rule B per film | Since 2025 | Average gap |
|---|---|---|---|---|---|
| Current (tails to 0 and 100) | 63 | – | +$0.59 | +$0.47 | -5.4 |
| Tails within 10 points | 57 | 6 | +$0.59 | +$0.43 | -8.7 |
| Tails within 3 points | 56 | 7 | +$0.61 | +$0.46 | -9.6 |
| Fitted normal curve | 61 | 2 | +$0.60 | +$0.48 | -6.4 |
| Median, not mean | 58 | 5 | +$0.63 | +$0.50 | -5.9 |

No film joins the weak group under any method; the 8 that drop out under at
least one all sat at 52-59 under the current method. Rule B's trade result
barely moves, while the points gap moves a lot, so judge the lead by strike
prices, not points. Strike by strike (10-90c, a week out), weak films' Yes
contracts averaged 45c and paid out 29% of the time: overpriced by 16c (95%
range 9-24c, resampling whole films, since strikes on one film win or lose
together). Other films: 2c (range -4 to +8c). By price band, weak films' Yes
paid 7% at about 20c, 27% at 40c, 35% at 60c and 61% at 80c. Picking films
because their prices are low would, if anything, pick ones priced too low, so
the selection works against this finding rather than for it. The live rules keep
the current method (locked).

Timing, from the 44 weak + late-review films (average gap between the
market's expected score and the settled score, ET, release week): Monday 10 AM
-6.2, Tuesday 10 AM -5.4, Wednesday 10 AM -2.1, Thursday 10 AM 0.0. Hour by hour (judging "weak" at each hour), the gap is about -6 from
Sunday through Monday 10 AM, -5 to -5.3 Monday midday, about -4 Tuesday
morning, -2 by Tuesday night, ~0 by Wednesday 10 AM; spreads tighten from
~5c to ~3c after Monday noon ET. Neighbouring hours differ by less than the
noise (standard error ~2 points). Practical rule: buy Monday 10 AM ET (9 AM CT),
or by 2 PM ET if spreads are wide; don't start after Tuesday ~6 PM ET; the repricing is usually
done by Thursday morning, a natural time to sell (holding to settlement adds
review risk without extra expected gain). Weak films whose reviews came on
time went the other way after Monday (+2.5 by Tuesday), so the embargo call
is the key input.

For SETUP/watch films it lists strikes priced 10-90c with the cost of "No",
Kalshi's fee, and a rough "if history repeats" probability (the market's own
curve shifted down 6 points). Strike-to-strike differences in that column are
mostly noise from the 5-point strike ladder; read it per film, not per strike.

`--paper` appends rule A and rule B strikes to `data/watchlist/paper_trades.csv`
(one contract each, at the price seen, one row per rule, with a `rule` column)
so each rule can be scored on its own after settlement in
`MARTS.FCT_PAPER_TRADES` (`rule_version`). A rule A strike is also a rule B strike,
so it appears twice. Count each rule by film, never by contract.
Each run also saves `data/watchlist/<date>.csv`.
Each paper trade also records the order book taken just before it (`book_bid_size`:
contracts on offer at the No price; `book_bid_depth_5c`: within 5¢ of it), so fills
can be judged later. The fee is Kalshi's 0.07 × P × (1 − P), rounded up to $0.0001.

**Safeguards (December 18, 2026).** `--paper` records only in the Monday session
(9 AM–2 PM ET, a week before settlement) and only once per rule per film, so a
retry or a later manual run can't add strikes; nothing is recorded with
`--offline`. A strike is skipped if a fresh order book shows nothing on offer at
the No price. Every film in the session gets a row in `data/watchlist/decisions.csv`
(traded or not, why, and which strikes were left out), and the exact inputs
(quotes, order books, RT snapshot, embargo row, settings, git commit) are saved to
`data/watchlist/inputs/<date>_<time>_ET.json`, so any decision can be re-checked
later. Paper trades and decisions carry the `code_version` they ran on.

Keep `data/embargo/embargoes.csv` current before running: add the
announced embargo date (`review_embargo_et`, ET, e.g. `2026-12-23 15:00`, or
just the date) as soon as it's reported.

### Decision plan (written December 18, 2026, before any live results)

Since 2025 the rule B backtest made +$0.48 per film (52 films), but results vary
by about $2 from film to film. At that size, 30 films still leaves a 95% range of
about −$0.23 to +$1.19, and an 80% chance of detecting the edge takes about
105–133 films: 3–3.5 years at 2026's pace of about 36 weak films a year. So the
decision rule is fixed now:

- **Primary test:** rule B, using only paper trades logged from December 21, 2026 onward. The measure is P&L per film after the spread and Kalshi's fee (one No contract per 10–90¢ strike), with the standard error taken from the live films themselves.
- **Decide only at these points.** Report every 15 films without deciding.

| Live rule B films | Approve small real money if the mean is at least this many standard errors above $0 | Retire rule B if mean P&L per film is at or below |
|---|---|---|
| 30 | 2.6 | −$0.25 |
| 60 | 2.4 | $0 |
| 100 | 2.1 | +$0.15 |
| 130 | 1.9 | not approved by now |

- **Why stricter early:** each extra check adds a chance of a fluke. Resampling the 52 backtest films: with no real edge the plan approves 5% of the time; with an edge as large as 2025–26 it approves 81%; with half that, 35%. Decisions usually come at 76–88 films (about 2–2.5 years); approval at 30 films (about 10 months) needs a strong start.
- **Supporting evidence, not deciders:** the share of films settling below their Monday price (about 58 films for a clear read), the average score gap (about 71), the price move by Thursday 10 AM, and rule A films against rule B's other films. If they disagree with the P&L, find out why before acting.
- **Rule A** is a subgroup of rule B, so it gets no separate decision; it's the comparison above.
- **Approve** means small fixed stakes per film, not scaling up.
- **Changing a threshold** makes a new plan, judged only on films after the change.

### If something goes wrong

- **"SSL certificate error"**: run `pip3 install certifi`, then re-run.
- **`python3` asks to install developer tools**: accept, then re-run.
- Anything else: paste the error back to Claude.

## Step 9: Polymarket comparison (backlog #3)

Polymarket runs its own Rotten Tomatoes markets on many of the same films. This step checks whether the two venues ever disagreed by enough to profit from after fees.

```
python3 scripts/polymarket_pull.py                 # first time (about 10 min)
python3 scripts/polymarket_pull.py --reuse-events  # later: skip the search, fetch only new prices
python3 scripts/venue_compare.py                   # the comparison (about 2 min)
```

`polymarket_pull.py` runs on your Mac and needs no account or key. It does four things:

1. **Finds the events.** It searches for every Polymarket Rotten Tomatoes event, closed ones included.
2. **Translates the strikes.** "60+" means at least 60, which is Kalshi's "Above 59". Older events (2024 to mid-2025) used brackets ("<60", "60-69", "90+") instead; the comparison adds those up.
3. **Matches to Kalshi.** It reads the settlement date from the rules and matches each event to a Kalshi film by title. `same_settle` marks films where both venues read RT on the same morning. In summer 2025 Polymarket read on release Friday, three days before Kalshi.
4. **Downloads prices.** It gets Yes prices: 3-hour prices for every film, plus 30-minute prices for roughly the last 3 months of films.

| File | What's in it |
|---|---|
| `data/polymarket/events.csv` | One row per Polymarket event, with the Kalshi match and settlement date |
| `data/polymarket/markets.csv` | One row per market: threshold, Kalshi-equivalent strike, Yes token, resolution |
| `data/polymarket/prices/<kalshi event>.csv` | Yes price over time (`bucket` = 1800 or 10800 seconds) |
| `data/polymarket/analysis/summary.txt` | The comparison |
| `data/polymarket/analysis/pairs.csv` | Film x checkpoint x strike: both prices and the outcome |
| `data/polymarket/analysis/hourly_pairs.csv` | The same pairs every hour of the final week |

### What we found (Dec 2026, 121 films where both venues read RT the same morning)

- **The two venues often disagreed.** From Thursday on, about half of the matched strikes were 5 cents or more apart.
- **Kalshi was usually right.** When they disagreed by 5 cents or more, the outcome landed on Polymarket's side only 7-35% of the time, depending on the day. Polymarket's strike-by-strike accuracy was worse at every checkpoint (significantly so on Saturday and Monday morning).
- **Polymarket caught up to Kalshi, not the reverse.** In the 6 hours after a 5-cent gap, Polymarket moved about 9 cents toward Kalshi and Kalshi moved about 0.
- **Following Polymarket on Kalshi lost money** at every checkpoint, so Polymarket adds nothing to the Kalshi watchlist.
- **The reverse looked profitable on paper.** Buying on Polymarket toward Kalshi's price returned about +22 cents per $1 contract. Two catches make it unusable:
  - Polymarket's price history has no bid/ask, so the fills are assumed.
  - These prices come from Polymarket's international exchange, which is closed to US users. Polymarket US is a separate exchange with its own order book, so these prices don't describe it.

## Step 10: TMDB film details (backlog #4)

```
python3 scripts/tmdb_pull.py        # on your Mac; needs .tmdb_token (about 7 min first time, cached after)
python3 scripts/tmdb_analysis.py    # the tests (a few seconds)
```

`tmdb_pull.py` finds each Kalshi film on TMDB. It confirms every match by checking that the director is the same as on Rotten Tomatoes, and notes any mismatch in the `check` column of `data/tmdb/ids.csv`. To fix a wrong match, put the right `tmdb_id` in that file and set `source` to `manual`; manual rows are never overwritten. Use `--research` to redo the matching.

`data/tmdb/films.csv` holds only things known before reviews come out:
- budget, runtime and studios
- franchise, and which installment this is
- TMDB keywords
- every release date, including festival premieres
- how earlier films by the director, writers and top 4 cast were rated, counting only films out at least 30 days before this one's wide release (the Friday before Kalshi's Monday)

Each film's own TMDB rating and popularity are left out, because they come after release.

### What we found (Dec 2026, 222 settled films)

- **The data does say something about the final score.** Festival films that were out 30+ days early scored about 15 points higher. A24 films scored about 17 points higher. A director's recent track record correlated about 0.24 with the score.
- **In our tests it added nothing beyond Kalshi's price.** A week out, the only signals that cleared the chance threshold were "budget known" and "out 30+ days early". Neither survived a check that also controls for the price level and volume, and neither showed up in strike prices.
- **The walk-forward model got no better.** Adding TMDB features made the average miss slightly worse at T-7d, Thursday and Friday. Strike pricing was also slightly worse, and the backtest intervals all include zero.
- **Weak films:** nothing in TMDB reliably separates the weak films that fall further from the ones that don't.

## Step 11: Metacritic (backlog #5)

```
python3 scripts/mc_pull.py --backfill   # on your Mac, about 25 min, safe to stop and re-run
python3 scripts/mc_analysis.py          # the tests (a few seconds)
```

**How the backfill works.** `mc_pull.py` reads each film's public Metacritic critic-reviews page and takes:
- the Metascore
- the review count and the positive / mixed / negative split
- the 10 reviews the page shows first, each with its date

Scripts aren't allowed to use Metacritic's search, so the page address is guessed from the title. The guess is confirmed by the IMDb id from TMDB. If a page wasn't found or is wrong, put the right address in `data/mc/urls.csv` and set `source` to `manual`.

**Live readings.** `rt_snapshot.py --loop` now also reads Metacritic for every open film each hour. The readings go to `data/mc/snapshots.csv`, so Metacritic, Rotten Tomatoes and the order books line up hour by hour.

**The idea we tested.** A healthy Tomatometer with a low Metascore means lots of lukewarm "fresh" reviews, so the RT score should slip by Monday. The test compares the market's expected score with "Metacritic's view": the RT score you'd expect from the Metascore and the positive/mixed split, fitted only on films that settled earlier.

**The catch: look-ahead.** Metacritic only shows today's score. On Thursday morning only about 60% of a typical film's Metacritic reviews were already out. A "clean" film is one with at least 9 of its 10 sampled reviews dated before the checkpoint day.

### What we found (Dec 2026, 217 films with a Metascore)

- **Metacritic tracks RT closely.** The two correlate at 0.92.
- **The market is closer to Monday's score than Metacritic's view is,** even from Thursday, and even on clean films. On Thursday the market misses by 3.2 points and Metacritic's view by 5.9.
- **Thursday looked promising, but most of it is look-ahead.** When the market was 10+ points above Metacritic's view, RT fell about 2.8 points by Monday, and fading it made +$22. But most of that came from films whose Metacritic reviews weren't out yet on Thursday. A test with deliberately leaked scores produced the same pattern. On clean films only 3 qualified.
- **From Friday on, we found no signal.** Fading the market on Saturday lost money.
- **The original version of the idea failed.** Films with a Metascore under 60 that the market expected to reach 70+ didn't fall; if anything they rose slightly.
- **RT's own average rating** (final value) said nothing either.
- **What's still open.** The Thursday version can only be tested cleanly with Metascores recorded at the time. The hourly loop now does that, but at 1-3 qualifying films a month it will take a while.

## Step 12: Snowflake + scheduled jobs (runs without your Mac)

### How it works
- **GitHub Actions runs the scripts.** The workflows live in `.github/workflows/`; times are UTC. GitHub's own schedule skips many runs, so cron-job.org starts the hourly, daily and Monday jobs (see "Outside trigger" below).

| Job | When | What |
|---|---|---|
| Hourly snapshot | :07 every hour (started by cron-job.org) | RT, Metacritic and order books for films in release week (others every 6h); uploads the new rows to the Snowflake stage |
| Daily load and dbt | 5:13 AM CT (started by cron-job.org) | Kalshi film list and reference tables; loads everything staged into RAW; `dbt build` |
| Weekly rebuild | Tuesday 11:41 UTC | price history and trades for films that just settled; RT/TMDB/Metacritic details for new films; load; dbt |
| Monday watchlist | Monday 10 AM ET (9 AM CT), started by cron-job.org only | snapshot, watchlist, paper trades, email |

- **Snowflake holds the data.**
  - Uploads go to the stage `@RT_KALSHI.RAW.LANDING`. Uploading doesn't start the warehouse, so it's free.
  - The daily job copies new files into the `RAW` tables (text, append-only), and dbt builds `STAGING` (clean views) and `MARTS` (tables) from them.
  - The warehouse stops itself 60 seconds after the last query, and a monthly cap stops it at about $10.
- **The repo holds the code** plus a few small reference files the jobs update and commit back: page matches, the latest readings, TMDB matches, the embargo log and paper trades.

### Marts (query them in Snowsight)

| Table | One row per |
|---|---|
| `MARTS.DIM_FILM` | Kalshi film, with settlement, RT, Metacritic and TMDB details |
| `MARTS.FCT_MARKET_HOURLY` | strike per hour: bid, ask, mid, volume, outcome |
| `MARTS.FCT_RT_READINGS` | RT reading, live and Wayback, with hours to settlement |
| `MARTS.FCT_MC_READINGS` | Metacritic reading |
| `MARTS.FCT_ORDERBOOKS` | order-book reading per strike |
| `MARTS.FCT_TRADES` | Kalshi trade |
| `MARTS.FCT_PAPER_TRADES` | Monday paper trade, with its result after settlement |
| `MARTS.FCT_SIZING_FILMS` | film per bet-sizing run: expected vs actual P&L, including no-bets and why |
| `MARTS.FCT_SIZING_BETS` | bet-sizing purchase, with its result after settlement |

To get a table into a CSV for the analysis scripts:

```
python3 scripts/warehouse.py export --tables MARTS.FCT_RT_READINGS
```

The file lands in `data_export/`. To see what's staged and loaded: `python3 scripts/warehouse.py status`.

### What moved in the last 24 / 6 / 3 / 1 hours

```
.venv/bin/python scripts/rt_changes.py                 every open film with reviews: last 24h, 6h, 3h and 1h
.venv/bin/python scripts/rt_changes.py --film dune     one film, reading by reading
.venv/bin/python scripts/rt_changes.py --hours 12 2    other windows (one section each)
```

One section per window. For each film: the score then and now (exact % in brackets), reviews added
(fresh / rotten), the fresh share of just the new reviews, and Top Critics.
It first loads whatever the hourly job has staged (wakes the warehouse for
under a minute; `--no-load` skips this), then reads `RAW.RT_SNAPSHOTS`
directly, so it's current to the last hourly run rather than the 5 AM load.
`--as-of 2026-12-21T15:00Z` ends the window at another time; `--local` reads
`data/rt/snapshots.csv` instead of Snowflake.

### Outside trigger (cron-job.org)

GitHub's own scheduler skipped most hourly runs on the first day (it ran 1 of
the first 9), so a free cron-job.org account starts the jobs instead by calling
GitHub's API, the same as `gh workflow run`. Those runs start within about a minute.

| cron-job.org job | Schedule (Central time) | URL ends in |
|---|---|---|
| RT hourly snapshot | `7 * * * *` | `/actions/workflows/hourly.yml/dispatches` |
| RT daily load and dbt | `13 5 * * *` | `/actions/workflows/daily.yml/dispatches` |
| RT Monday watchlist | `3 9 * * 1` (10:03 AM ET) | `/actions/workflows/monday.yml/dispatches` |

- **Request:** `https://api.github.com/repos/pbakkark/rt-kalshi-model` plus the ending above; method POST; body `{"ref":"main"}`; headers `Authorization: Bearer <token>` and `Accept: application/vnd.github+json`. A 204 response means GitHub accepted it.
- **Token:** a fine-grained GitHub token with Actions read and write on this repo only, kept only in cron-job.org. When it expires, GitHub refuses the calls and cron-job.org emails about the failed request: make a new token and paste it into every job.
- **No backup schedule:** only the weekly job still runs on GitHub's own schedule. If cron-job.org stops (for example when the token expires), nothing runs until it's fixed; start runs by hand with `gh workflow run hourly.yml` (or `daily.yml`). For Monday: if no Monday run has started by about 10:05 ET, run `gh workflow run monday.yml`.
- **Alerts:** on Mondays from 11 AM to 2 PM ET the hourly job fails (so GitHub emails you) if no Monday watchlist run has succeeded in the last 6 hours. The daily job fails if no live RT snapshot has arrived in 6 hours while a film is within a week of settling.
- **Never use cron-job.org's test run on the Monday job:** it runs the real watchlist and records paper trades.
- **API version:** the calls use GitHub's API version 2022-11-28, which GitHub plans to retire on March 10, 2028. Check the jobs before then.

### One-time setup
1. **Snowflake.** Paste `setup/snowflake_setup.sql` into a worksheet, fill in your public key and username, and click Run All. The last result is your account ID.
2. **Your Mac.**
   - Run: `python3 -m pip install --user snowflake-connector-python`
   - Then: `echo "SNOWFLAKE_ACCOUNT=<account id>" > .env`
3. **Load the history once.** Run: `python3 scripts/warehouse.py backfill`, then `python3 scripts/warehouse.py load`.
4. **GitHub.**
   - Create an empty private repo named `rt-kalshi-model`.
   - In the project folder, run: `git init -b main && git add . && git status`
   - Check that the list has no `.keys`, `.env` or token files, and no data except the small reference files.
   - Then run: `git commit -m "RT/Kalshi project"` and `gh repo create rt-kalshi-model --private --source . --push`
5. **Secrets.** In the repo, go to Settings → Secrets and variables → Actions → New repository secret, and add:
   - `SNOWFLAKE_ACCOUNT`
   - `SNOWFLAKE_PRIVATE_KEY`: `pbcopy < .keys/snowflake_rsa_key.p8`, then paste
   - `TMDB_TOKEN`: `pbcopy < .tmdb_token`
   - `SMTP_USER`, `SMTP_PASSWORD` (a Gmail app password, not your normal password) and optionally `ALERT_TO`
6. **First runs.** In the Actions tab, run **Daily load and dbt**, then **Hourly snapshot**, by hand once each.
7. **Switch off the Mac loop.** Once the hourly runs are green, press Ctrl-C in its window. Scheduled runs that fail email you automatically.

### Notes
- **dbt is pinned to 1.10–1.12** (`requirements-dbt.txt`).
- **GitHub minutes.** A private repo gets 2,000 free Actions minutes a month. The hourly job uses about 1–2 minutes a run.
- **Wayback.** When `wayback_rt.py` finishes, run `python3 scripts/warehouse.py upload --tables WAYBACK_RT_HISTORY`. The next daily job loads it.


## Step 13: how much to bet on each strike (paper, $1,000 a film)

```
python3 scripts/sizing.py               every film settling within 10 days (latest saved order books)
python3 scripts/sizing.py --refresh     fetch the film list and fresh order books first (on the Mac)
python3 scripts/sizing.py --score       how the logged recommendations turned out
python3 scripts/sizing.py --backtest    walk-forward test on past films
```

Needs numpy and scipy (`python3 -m pip install --user numpy scipy`). The Monday job
runs it right after the watchlist, adds it to the email and logs its
recommendation (`--log`): once per film, and only in the Monday session.

How it decides:
- **Market view:** each strike's mid price gives the market's full distribution for the final score.
- **Learned correction:** how far the score lands from the market's expected score a week out, for weak films and the rest separately. Newer films count more (weights halve each year), and every film that settles updates it. December 2026: weak films settle 3.8 ± 1.6 points below the market; others 0.0 ± 0.8.
- **Used only if it clears one standard error;** otherwise the market's prices stand. In the backtest, smaller corrections were noise and lost money.
- **Kelly sizing:** every strike, Yes and No, every price level in the order book, after Kalshi's fee. It maximises the expected log of the $1,000 pot, which accounts for all strikes on a film being settled by one score, then bets half of that, never more than the size on offer.
- **No bet** only when nothing on offer has a positive expected value.

| Option | Default | What it does |
|---|---|---|
| `--budget` | 1000 | pot per film |
| `--kelly` | 0.5 | share of full Kelly |
| `--half-life` | 365 | days for a film's weight to halve |
| `--caution` | 1 | standard errors the correction must clear |
| `--min-price` | 0.02 | cheapest contract it will buy |

Backtest (December 18, 2026; each film learns only from films settled before its
Monday; one price level per strike, capped at 500 contracts):

| Group | Films | Bet on | Per film | 95% range |
|---|---|---|---|---|
| All | 218 | 68 | +$13.88 | +$3.89 to +$23.88 |
| Weak | 63 | 59 | +$53.51 | +$21.05 to +$85.97 |
| Not weak | 155 | 9 | −$2.22 | −$3.99 to −$0.45 |
| Weak, since 2025 | 53 | 52 | +$41.20 | +$12.51 to +$69.89 |

Median spend on a film it bets on: $106; worst film −$212; best +$704; largest
drop from a running high $223. The gate, the 2¢ minimum price and the choice not to
widen the distribution for the correction's uncertainty were picked after seeing
this backtest, so it flatters the model: judge it only on films logged from
December 21, 2026 (`--score`). It's tracked separately from the one-contract paper
trades and the decision plan in Step 8.

Logs: `data/watchlist/sizing_films.csv` (one row per film per run, including
no-bets and why) and `sizing_bets.csv` (one row per purchase). The starting
learning set is `data/model/sizing_history.csv`; `--rebuild-history` refreshes it
from `market_analysis.py`. In Snowflake (after the daily load): `MARTS.FCT_SIZING_FILMS` (one row per
film per run: expected vs actual P&L) and `MARTS.FCT_SIZING_BETS` (one row per
purchase), with won/lost and P&L once films settle.
