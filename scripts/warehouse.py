#!/usr/bin/env python3
"""
Move the project's data into Snowflake (and back out).

    python3 scripts/warehouse.py upload [--tables T ...]   send this run's files to the stage
    python3 scripts/warehouse.py backfill                  one-time: send every saved file
    python3 scripts/warehouse.py load                      load staged files into RAW tables
    python3 scripts/warehouse.py export [--tables T ...]   copy tables back to CSV (data_export/)
    python3 scripts/warehouse.py status                    what's staged and loaded

How it fits together
  - "upload" copies CSV files into a storage folder inside Snowflake
    (@RT_KALSHI.RAW.LANDING/<table>/), each under a time-stamped name.
    Uploading does not start the warehouse, so it costs nothing.
  - "load" starts the warehouse and copies every file not loaded before
    into RAW.<TABLE>. Snowflake remembers which files it has loaded.
  - RAW tables are append-only: every column is text exactly as in the file,
    plus _FILE (which file) and _LOADED_AT. dbt turns them into clean tables.

Login (environment variables; GitHub passes them from the repo's secrets):
    SNOWFLAKE_ACCOUNT        e.g. ABCDEFG-XY12345 (from the setup script's last line)
    SNOWFLAKE_PRIVATE_KEY    the text of the .p8 key file, or
    SNOWFLAKE_PRIVATE_KEY_PATH   default .keys/snowflake_rsa_key.p8
    SNOWFLAKE_USER / _ROLE / _WAREHOUSE / _DATABASE   defaults RT_BOT / RT_ROLE / RT_WH / RT_KALSHI
On your Mac you can also put them in a .env file in the project folder.

Needs: pip install snowflake-connector-python
"""

import argparse
import csv
import glob
import os
import re
import shutil
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
EXPORT = ROOT / "data_export"
STAGE = "RAW.LANDING"
FILE_FORMAT = "RAW.CSV_WITH_HEADER"

# RAW table -> files under data/ that feed it
TABLES = {
    "KALSHI_SERIES": ["kalshi/series.csv"],
    "KALSHI_EVENTS": ["kalshi/events.csv"],
    "KALSHI_MARKETS": ["kalshi/markets.csv"],
    "KALSHI_TRAINING_FILMS": ["kalshi/training_films.csv"],
    "KALSHI_CANDLES": ["kalshi/candles/*.csv"],
    "KALSHI_TRADES": ["kalshi/trades/*.csv"],
    "KALSHI_ORDERBOOKS": ["kalshi/orderbooks.csv"],
    "KALSHI_CHECKPOINTS": ["kalshi/analysis/checkpoints.csv"],
    "RT_SNAPSHOTS": ["rt/snapshots.csv"],
    "RT_FILMS": ["rt/films.csv"],
    "RT_URLS": ["rt/urls.csv"],
    "MC_SNAPSHOTS": ["mc/snapshots.csv"],
    "MC_FILMS": ["mc/films.csv"],
    "MC_REVIEWS": ["mc/reviews.csv"],
    "TMDB_IDS": ["tmdb/ids.csv"],
    "TMDB_FILMS": ["tmdb/films.csv"],
    "POLYMARKET_EVENTS": ["polymarket/events.csv"],
    "POLYMARKET_MARKETS": ["polymarket/markets.csv"],
    "POLYMARKET_PRICES": ["polymarket/prices/*.csv"],
    "WAYBACK_RT_HISTORY": ["wayback/rt_history.csv"],
    "EMBARGOES": ["embargo/embargoes.csv"],
    "WATCHLIST": ["watchlist/20*.csv"],
    "PAPER_TRADES": ["watchlist/paper_trades.csv"],
    "SIZING_FILMS": ["watchlist/sizing_films.csv"],
    "SIZING_BETS": ["watchlist/sizing_bets.csv"],
    "PAPER_DECISIONS": ["watchlist/decisions.csv"],
}


# Tables dbt reads that may not have a file yet (created empty so dbt can run)
EMPTY_TABLE_HEADERS = {
    "PAPER_TRADES": ("checked_utc,rule,event_ticker,movie,verdict,ticker,strike,yes_bid,yes_ask,no_cost,fee,"
                     "p_no_market,p_no_if_history,edge_if_history,expected_at_check,settles_et,"
                     "book_utc,book_yes_bid,book_bid_size,book_bid_depth_5c,code_version,"
                     "side,result,pnl").split(","),
    "SIZING_FILMS": ("run_utc,event_ticker,movie,close_time,hours_left,market_mean,weak,shift,shift_sd,"
                     "n_history,model_mean,budget,kelly,spend,exp_profit,p_loss,worst_case,decision,reason,"
                     "book_utc,code_version").split(","),
    "SIZING_BETS": ("run_utc,event_ticker,movie,ticker,strike,side,contracts,avg_price,limit_price,cost,"
                    "p_win_model,p_win_market,exp_profit,book_utc").split(","),
    "MC_SNAPSHOTS": ("fetched_utc,event_ticker,movie,mc_url,settle_time,hours_to_settle,metascore,mc_reviews,"
                     "mc_positive,mc_mixed,mc_negative,mc_normalized_score,http_status,error").split(","),
}


# --------------------------------------------------------------------------
# Connection
# --------------------------------------------------------------------------

def load_dotenv():
    p = ROOT / ".env"
    if p.exists():
        for line in p.read_text(encoding="utf-8").splitlines():
            m = re.match(r"\s*([A-Z_][A-Z0-9_]*)\s*=\s*(.*)\s*$", line)
            if m and m.group(1) not in os.environ:
                os.environ[m.group(1)] = m.group(2).strip().strip('"').strip("'")


def connect():
    load_dotenv()
    try:
        import snowflake.connector
        from cryptography.hazmat.primitives import serialization
    except ImportError:
        sys.exit("Missing package. Run: pip3 install snowflake-connector-python")
    account = os.environ.get("SNOWFLAKE_ACCOUNT")
    if not account:
        sys.exit("SNOWFLAKE_ACCOUNT isn't set (see the top of scripts/warehouse.py).")
    pem = os.environ.get("SNOWFLAKE_PRIVATE_KEY")
    if not pem:
        path = Path(os.environ.get("SNOWFLAKE_PRIVATE_KEY_PATH", ROOT / ".keys" / "snowflake_rsa_key.p8"))
        if not path.exists():
            sys.exit(f"No private key: set SNOWFLAKE_PRIVATE_KEY or put the key at {path}")
        pem = path.read_text(encoding="utf-8")
    key = serialization.load_pem_private_key(pem.encode(), password=None)
    der = key.private_bytes(serialization.Encoding.DER, serialization.PrivateFormat.PKCS8,
                            serialization.NoEncryption())
    return snowflake.connector.connect(
        account=account, user=os.environ.get("SNOWFLAKE_USER", "RT_BOT"), private_key=der,
        role=os.environ.get("SNOWFLAKE_ROLE", "RT_ROLE"),
        warehouse=os.environ.get("SNOWFLAKE_WAREHOUSE", "RT_WH"),
        database=os.environ.get("SNOWFLAKE_DATABASE", "RT_KALSHI"),
        client_session_keep_alive=False, application="rt-kalshi-model",
        # No async queries here, so just log out on close (silences connector 5.x FutureWarning)
        enable_server_session_keep_alive_auto_detection=False)


def run(cur, sql, params=None):
    cur.execute(sql, params) if params else cur.execute(sql)
    try:
        return cur.fetchall()
    except Exception:
        return []


def ensure_basics(cur):
    """Schema, file format and stage; none of these need the warehouse running."""
    run(cur, "CREATE SCHEMA IF NOT EXISTS RAW")
    run(cur, f"""CREATE FILE FORMAT IF NOT EXISTS {FILE_FORMAT}
        TYPE = CSV PARSE_HEADER = TRUE FIELD_OPTIONALLY_ENCLOSED_BY = '"'
        EMPTY_FIELD_AS_NULL = TRUE NULL_IF = ('') ERROR_ON_COLUMN_COUNT_MISMATCH = FALSE
        REPLACE_INVALID_CHARACTERS = TRUE ENCODING = 'UTF8'""")
    run(cur, f"CREATE STAGE IF NOT EXISTS {STAGE} FILE_FORMAT = {FILE_FORMAT}")
    known = {}
    for table, cols in EMPTY_TABLE_HEADERS.items():
        ensure_table(cur, table, cols, known)


# --------------------------------------------------------------------------
# Upload (no warehouse needed)
# --------------------------------------------------------------------------

def col(name):
    """Column name as Snowflake stores it: the file's header, upper-cased, quoted."""
    return '"' + name.strip().upper().replace('"', "") + '"'


def header(path):
    with open(path, newline="", encoding="utf-8", errors="replace") as fh:
        return next(csv.reader(fh), [])


def ensure_table(cur, table, cols, known):
    if table not in known:
        run(cur, f'CREATE TABLE IF NOT EXISTS RAW.{table} ("_FILE" VARCHAR, "_FILE_ROW" NUMBER, '
                 f'"_LOADED_AT" TIMESTAMP_LTZ)')
        known[table] = {r[2].upper() for r in run(cur, f"SHOW COLUMNS IN TABLE RAW.{table}")}
    for c in cols:
        name = c.strip().upper().replace('"', "")
        if name and name not in known[table]:
            run(cur, f"ALTER TABLE RAW.{table} ADD COLUMN {col(c)} VARCHAR")
            known[table].add(name)


def files_for(tables):
    out = []
    for t in tables:
        for pattern in TABLES[t]:
            for p in sorted(glob.glob(str(DATA / pattern))):
                p = Path(p)
                if p.stat().st_size and len(header(p)) > 0:
                    out.append((t, p))
    return out


def upload(tables, label):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    files = files_for(tables)
    if not files:
        print("Nothing to upload.")
        return 0
    con = connect()
    cur = con.cursor()
    ensure_basics(cur)
    known = {}
    tmp = Path(tempfile.mkdtemp())
    n = 0
    try:
        for table, path in files:
            ensure_table(cur, table, header(path), known)
            name = f"{stamp}_{label}_{path.stem}.csv"
            staged = tmp / name
            shutil.copyfile(path, staged)
            run(cur, f"PUT 'file://{staged.as_posix()}' @{STAGE}/{table.lower()}/ "
                     f"AUTO_COMPRESS = TRUE OVERWRITE = FALSE PARALLEL = 4")
            staged.unlink()
            n += 1
            if n % 25 == 0 or n == len(files):
                print(f"  {n}/{len(files)} files uploaded", flush=True)
        print(f"Uploaded {n} files to @{STAGE} ({', '.join(sorted({t for t, _ in files}))}).")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        cur.close()
        con.close()
    return n


# --------------------------------------------------------------------------
# Load (starts the warehouse)
# --------------------------------------------------------------------------

def load():
    con = connect()
    cur = con.cursor()
    ensure_basics(cur)
    total, errors = 0, []
    try:
        for table in TABLES:
            exists = run(cur, f"SHOW TABLES LIKE '{table}' IN SCHEMA RAW")
            if not exists:
                continue
            res = run(cur, f"""COPY INTO RAW.{table} FROM @{STAGE}/{table.lower()}/
                FILE_FORMAT = (FORMAT_NAME = {FILE_FORMAT})
                MATCH_BY_COLUMN_NAME = CASE_INSENSITIVE
                INCLUDE_METADATA = ("_FILE" = METADATA$FILENAME, "_FILE_ROW" = METADATA$FILE_ROW_NUMBER,
                                    "_LOADED_AT" = METADATA$START_SCAN_TIME)
                ON_ERROR = CONTINUE""")
            rows = 0
            for r in res:
                if len(r) >= 4 and isinstance(r[3], int):     # file, status, rows_parsed, rows_loaded, ...
                    rows += r[3]
                    if r[1] not in ("LOADED",) and len(r) > 6 and r[6]:
                        errors.append(f"{table}: {r[0]} {r[1]} {str(r[6])[:120]}")
            if rows:
                print(f"  RAW.{table:<24} +{rows:,} rows")
            total += rows
    finally:
        cur.close()
        con.close()
    print(f"Loaded {total:,} new rows.")
    if errors:
        print("Some rows were skipped:\n  " + "\n  ".join(errors[:20]))
    return total, errors


# --------------------------------------------------------------------------
# Export and status
# --------------------------------------------------------------------------

def export(tables):
    con = connect()
    cur = con.cursor()
    EXPORT.mkdir(exist_ok=True)
    for t in tables:
        schema, _, name = t.upper().rpartition(".")
        cur.execute(f"SELECT * FROM {schema or 'MARTS'}.{name}")
        cols = [c[0].lower() for c in cur.description]
        path = EXPORT / f"{name.lower()}.csv"
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(cols)
            n = 0
            for batch in iter(lambda: cur.fetchmany(10000), []):
                w.writerows(batch)
                n += len(batch)
        print(f"  {schema or 'MARTS'}.{name} -> {path} ({n:,} rows)")
    cur.close()
    con.close()


def status():
    con = connect()
    cur = con.cursor()
    ensure_basics(cur)
    staged = {}
    for r in run(cur, f"LIST @{STAGE}"):
        folder = str(r[0]).split("/")[1] if "/" in str(r[0]) else "?"
        staged[folder] = staged.get(folder, 0) + 1
    print("Files in the stage:")
    for k, v in sorted(staged.items()):
        print(f"  {k:<26} {v:>6}")
    print("Rows in RAW tables:")
    for t in TABLES:
        if run(cur, f"SHOW TABLES LIKE '{t}' IN SCHEMA RAW"):
            n = run(cur, f"SELECT COUNT(*) FROM RAW.{t}")[0][0]
            print(f"  RAW.{t:<24} {n:>10,}")
    cur.close()
    con.close()


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["upload", "backfill", "load", "export", "status"])
    ap.add_argument("--tables", nargs="*", help="RAW table names (upload) or [SCHEMA.]TABLE (export)")
    ap.add_argument("--label", default=os.environ.get("GITHUB_WORKFLOW", "manual").lower().replace(" ", "-"),
                    help="added to uploaded file names, e.g. hourly")
    args = ap.parse_args()
    if args.command in ("upload", "backfill"):
        tables = [t.upper() for t in (args.tables or TABLES)]
        bad = [t for t in tables if t not in TABLES]
        if bad:
            sys.exit(f"Unknown table(s): {', '.join(bad)}. Known: {', '.join(TABLES)}")
        upload(tables, "backfill" if args.command == "backfill" else args.label)
    elif args.command == "load":
        _, errors = load()
        sys.exit(1 if errors else 0)
    elif args.command == "export":
        export(args.tables or ["MARTS.DIM_FILM"])
    else:
        status()


if __name__ == "__main__":
    main()
