"""
view_logs.py
─────────────────────────────────────────────────────────────────────────────
Quick CLI to view processing_logs from MSSQL.

Usage:
    python view_logs.py                        # show last 5 runs
    python view_logs.py --run <run_id>         # full log for one run
    python view_logs.py --run <run_id> --step download
    python view_logs.py --run <run_id> --level ERROR
    python view_logs.py --runs                 # list all runs
"""

import argparse
import pyodbc
import config


def get_conn():
    return pyodbc.connect(
        f"DRIVER={{{config.MSSQL_DRIVER}}};"
        f"SERVER={config.MSSQL_SERVER};"
        f"DATABASE={config.MSSQL_DATABASE};"
        f"UID={config.MSSQL_USERNAME};"
        f"PWD={config.MSSQL_PASSWORD};"
        "TrustServerCertificate=yes;",
        timeout=10,
    )


def list_runs(conn):
    cursor = conn.cursor()
    cursor.execute("""
        SELECT run_id,
               MIN(logged_at) AS started_at,
               MAX(logged_at) AS ended_at,
               COUNT(*)       AS total_events,
               SUM(CASE WHEN level = 'ERROR' THEN 1 ELSE 0 END) AS errors,
               MAX(sector)    AS sector
        FROM processing_logs
        GROUP BY run_id
        ORDER BY MIN(logged_at) DESC
    """)
    rows = cursor.fetchall()
    print(f"\n{'run_id':<38} {'started_at':<25} {'sector':<15} {'events':>7} {'errors':>7}")
    print("-" * 100)
    for r in rows:
        print(f"{r[0]:<38} {str(r[1]):<25} {str(r[5] or ''):<15} {r[3]:>7} {r[4]:>7}")


def show_run(conn, run_id: str, step: str | None = None, level: str | None = None):
    conditions = ["run_id = ?"]
    params     = [run_id]

    if step:
        conditions.append("step = ?")
        params.append(step)
    if level:
        conditions.append("level = ?")
        params.append(level.upper())

    where = " AND ".join(conditions)
    cursor = conn.cursor()
    cursor.execute(
        f"SELECT logged_at, step, level, event, message, company, year, source_url "
        f"FROM processing_logs WHERE {where} ORDER BY logged_at",
        params,
    )
    rows = cursor.fetchall()
    print(f"\nRun: {run_id}  ({len(rows)} events)\n")
    print(f"{'time':<25} {'step':<12} {'level':<8} {'event':<30} {'message'}")
    print("-" * 120)
    for r in rows:
        ts      = str(r[0])[:19]
        step_   = str(r[1] or "")[:12]
        level_  = str(r[2] or "")[:8]
        event_  = str(r[3] or "")[:30]
        msg     = str(r[4] or "")[:60]
        co      = f" [{r[5]}]" if r[5] else ""
        yr      = f" {r[6]}" if r[6] else ""
        print(f"{ts:<25} {step_:<12} {level_:<8} {event_:<30} {msg}{co}{yr}")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs",  action="store_true", help="List all runs")
    parser.add_argument("--run",   help="Show full log for a specific run_id")
    parser.add_argument("--step",  help="Filter by step (search|filter|download|...)")
    parser.add_argument("--level", help="Filter by level (INFO|WARNING|ERROR|DEBUG)")
    args = parser.parse_args()

    conn = get_conn()

    if args.runs or not args.run:
        list_runs(conn)
    elif args.run:
        show_run(conn, args.run, step=args.step, level=args.level)

    conn.close()


if __name__ == "__main__":
    main()