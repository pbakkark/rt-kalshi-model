#!/usr/bin/env bash
# Commit the small files that later scheduled runs depend on, back to the repo:
# which RT / Metacritic page belongs to which film, the latest page readings,
# TMDB matches, the embargo log and the paper-trade log. Everything else goes
# to Snowflake instead.
set -euo pipefail
git config user.name "rt-bot"
git config user.email "rt-bot@users.noreply.github.com"
for f in data/rt/urls.csv data/rt/films.csv data/mc/urls.csv data/mc/films.csv data/mc/reviews.csv \
         data/tmdb/ids.csv data/embargo/embargoes.csv data/watchlist/paper_trades.csv \
         data/watchlist/sizing_films.csv data/watchlist/sizing_bets.csv data/model/sizing_history.csv \
         data/watchlist/decisions.csv data/watchlist/inputs/*.json; do
  if [ -f "$f" ]; then git add -f "$f"; fi
done
if git diff --cached --quiet; then
  echo "No reference files changed."
  exit 0
fi
git commit -q -m "data: ${1:-scheduled run} $(date -u +%Y-%m-%dT%H:%MZ)"
for i in 1 2 3; do
  if git pull -q --rebase && git push -q; then echo "Saved reference files."; exit 0; fi
  sleep 10
done
echo "Couldn't push the reference files."
exit 1
