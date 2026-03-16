"""
main.py
─────────────────────────────────────────────────────────────────────────────
Entry point. Creates a run_id, initialises ProcessingLogger, and runs the
LangGraph pipeline sector by sector.

Query full audit trail for any run:
    SELECT * FROM pipeline_logs WHERE run_id = '<uuid>' ORDER BY logged_at;

Query all failures across all runs:
    SELECT * FROM pipeline_logs WHERE level = 'ERROR' ORDER BY logged_at DESC;

Query per-document status for a run:
    SELECT company, year, doc_type, event, message, filename
    FROM pipeline_logs
    WHERE run_id = '<uuid>' AND step IN ('download','storage')
    ORDER BY logged_at;
"""

import uuid
from datetime import datetime

import config
from graph  import build_graph
from logger import ProcessingLogger


def main():
    run_id = str(uuid.uuid4())
    print(f"\n{'='*70}")
    print(f"  Pipeline start  |  run_id = {run_id}")
    print(f"  Sectors: {list(config.SECTORS.keys())}")
    print(f"  Started: {datetime.utcnow().isoformat()}")
    print(f"{'='*70}\n")

    for sector, sub_sectors in config.SECTORS.items():
        _run_sector(run_id, sector, sub_sectors)


def _run_sector(run_id: str, sector: str, sub_sectors: list):
    log = ProcessingLogger(run_id=run_id, sector=sector)
    log.info("main", "pipeline_start",
             f"Starting pipeline for sector={sector} years={config.YEARS}")
    log.flush()

    initial_state = {
        "run_id":      run_id,
        "sector":      sector,
        "sub_sectors": sub_sectors,
        "log":         log,          # passed to every node
        "errors":      [],
    }

    graph = build_graph()

    try:
        final_state = graph.invoke(initial_state)
    except Exception as exc:
        log.error("main", "pipeline_crash", f"Pipeline crashed: {exc}")
        log.close()
        raise

    errors  = final_state.get("errors", [])
    records = final_state.get("metadata_records", [])

    stored  = sum(1 for r in records if r.get("status") == "stored")
    dupes   = sum(1 for r in records if r.get("status") == "duplicate")
    failed  = sum(1 for r in records if r.get("status") == "failed")
    skipped = sum(1 for r in records if r.get("skipped_db"))

    print(f"\n{'='*70}")
    print(f"  Pipeline complete — sector={sector}")
    print(f"  Stored={stored}  Dupes={dupes}  Failed={failed}  Skipped={skipped}  Errors={len(errors)}")
    print(f"{'='*70}\n")

    log.info("main", "pipeline_complete",
             f"Done — stored={stored} dupes={dupes} failed={failed} "
             f"skipped={skipped} errors={len(errors)}")

    for err in errors:
        log.error("main", "pipeline_error", err)

    log.close()

    if errors:
        print("Errors encountered:")
        for e in errors:
            print(f"  • {e}")

if __name__ == "__main__":
    main()