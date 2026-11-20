"""Command-line interface (CLI) for CGU Audit Lakehouse."""

import argparse
from collections import deque
import os
import signal
import sys
import json
import time
from concurrent.futures import ProcessPoolExecutor, FIRST_COMPLETED, wait
from pathlib import Path
from typing import Dict, Any

from .database.db import get_connection, init_db
from .crawler.eaud_crawler import crawl_date_window, download_report_file
from .crawler.partitioner import generate_initial_windows
from .parsers.pdf_extractor import process_pdf_report, parse_pdf_to_payload, persist_parsed_payload
from .parsers.reverse_linker import run_reverse_entity_linking
from .parsers.embeddings import hybrid_search
from .config import PDF_DIR, DB_PATH


def _has_pdf_magic(pdf_path: Path) -> bool:
    """Checks that an existing file on disk starts with the %PDF header."""
    try:
        with open(pdf_path, "rb") as fh:
            head = fh.read(32).lstrip()
        return head.startswith(b"%PDF")
    except OSError:
        return False


def _worker_ignore_signals() -> None:
    """Ignore SIGINT/SIGTERM inside ProcessPoolExecutor workers so coordinator shuts down cleanly."""
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGTERM, signal.SIG_IGN)


def _download_and_parse_job(job: Dict[str, Any]) -> Dict[str, Any]:
    """Worker-process job: downloads PDF if missing/DISCOVERED and runs pure PDF extraction."""
    rid = job["id"]
    pdf_path = Path(job["pdf_path"])
    downloaded_now = False
    try:
        if job["status"] == "DISCOVERED" or not pdf_path.exists() or not _has_pdf_magic(pdf_path):
            pdf_path = download_report_file(rid, output_dir=PDF_DIR)
            downloaded_now = True

        payload = parse_pdf_to_payload(rid, pdf_path, report_meta=job["report_meta"])
        return {
            "ok": True,
            "report_id": rid,
            "pdf_path": str(pdf_path),
            "downloaded_now": downloaded_now,
            "payload": payload,
        }
    except Exception as exc:
        return {
            "ok": False,
            "report_id": rid,
            "pdf_path": str(pdf_path),
            "downloaded_now": downloaded_now,
            "error": f"{type(exc).__name__}: {exc}",
        }


def _format_eta(seconds: float) -> str:
    if seconds <= 0 or seconds == float("inf"):
        return "00:00:00"
    secs = int(seconds)
    hours, rem = divmod(secs, 3600)
    mins, s = divmod(rem, 60)
    return f"{hours:02d}:{mins:02d}:{s:02d}"


def main():
    parser = argparse.ArgumentParser(
        prog="cgu-lakehouse",
        description="CGU Audit Lakehouse - Forensic Analysis and Ingestion Engine",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # 1. init-db
    sub_init = subparsers.add_parser("init-db", help="Initialize SQLite database schema")
    sub_init.add_argument("--db", type=str, default=str(DB_PATH), help="Path to SQLite database file")

    # 2. crawl
    sub_crawl = subparsers.add_parser("crawl", help="Crawl CGU e-Aud reports by date window")
    sub_crawl.add_argument("--start", type=str, required=True, help="Start date (DD/MM/YYYY)")
    sub_crawl.add_argument("--end", type=str, required=True, help="End date (DD/MM/YYYY)")
    sub_crawl.add_argument("--download-files", action="store_true", help="Download official PDF files")

    # 2.1 crawl-all
    sub_crawl_all = subparsers.add_parser("crawl-all", help="Crawl all historical CGU reports (1990-2026)")
    sub_crawl_all.add_argument("--start-year", type=int, default=1990, help="Start year (default: 1990)")
    sub_crawl_all.add_argument("--end-year", type=int, default=2026, help="End year (default: 2026)")
    sub_crawl_all.add_argument("--download-files", action="store_true", help="Download official PDF files simultaneously")

    # 3. worker
    sub_worker = subparsers.add_parser("worker", help="Continuous parallel background worker to download and parse PDFs")
    sub_worker.add_argument("--workers", type=int, default=6, help="Number of parallel worker processes (default: 6)")
    sub_worker.add_argument("--batch-size", type=int, default=24, help="Number of reports per batch (default: 24)")
    sub_worker.add_argument("--max-reports", type=int, default=0, help="Stop after N reports (0 = infinite until done)")
    sub_worker.add_argument("--service-type", type=str, default=None, help="Filter reports by service_type (e.g. Apuração)")
    sub_worker.add_argument(
        "--priority",
        choices=["apuracao-first", "recent-first"],
        default="apuracao-first",
        help="Processing priority order (default: apuracao-first)",
    )
    sub_worker.add_argument(
        "--reprocess-all",
        action="store_true",
        help="Reset existing INDEXED reports to DOWNLOADED once so they are re-parsed cleanly",
    )
    sub_worker.add_argument(
        "--delete-pdf-after",
        action="store_true",
        help="Delete local PDF file after successful indexing and Sanity Auditor pass",
    )

    # 3. process-pdf
    sub_proc = subparsers.add_parser("process-pdf", help="Decompose a single PDF into 6 SQLite levels")
    sub_proc.add_argument("--id", type=int, required=True, help="Report ID")
    sub_proc.add_argument("--file", type=str, required=True, help="Path to PDF file")

    # 4. process-all
    sub_all = subparsers.add_parser("process-all", help="Process all downloaded PDFs in directory")
    sub_all.add_argument("--dir", type=str, default=str(PDF_DIR), help="Directory containing PDFs")

    # 5. search
    sub_search = subparsers.add_parser("search", help="Execute BM25 + Vector hybrid search")
    sub_search.add_argument("query", type=str, help="Search query")
    sub_search.add_argument("--limit", type=int, default=10, help="Results limit")

    # 6. serve
    sub_serve = subparsers.add_parser("serve", help="Start FastAPI forensic web portal")
    sub_serve.add_argument("--host", type=str, default="0.0.0.0", help="Host address")
    sub_serve.add_argument("--port", type=int, default=8000, help="Port")

    # 7. export
    sub_export = subparsers.add_parser("export", help="Export Markdown corpus and analytical JSONL tables")
    sub_export.add_argument("--out-dir", type=str, default=str(DB_PATH.parent), help="Base data directory for exports")

    args = parser.parse_args()

    if args.command == "init-db":
        conn = init_db(db_path=args.db)
        conn.close()
        print(f"Database successfully initialized at {args.db}")

    elif args.command == "crawl":
        conn = get_connection()
        total = crawl_date_window(conn, args.start, args.end, download_files=args.download_files)
        conn.close()
        print(f"Discovered {total} reports in window {args.start} - {args.end}")

    elif args.command == "crawl-all":
        conn = get_connection()
        total_discovered = 0
        print(f"Iniciando varredura histórica completa da CGU ({args.end_year} down to {args.start_year})...")
        for y in range(args.end_year, args.start_year - 1, -1):
            w_start = f"01/01/{y}"
            w_end = f"31/12/{y}"
            print(f"-> Coletando ano {y} ({w_start} até {w_end})...")
            try:
                cnt = crawl_date_window(conn, w_start, w_end, download_files=args.download_files)
                print(f"   [OK] {cnt} relatórios catalogados para {y}.")
                total_discovered += cnt
            except Exception as e:
                print(f"   [AVISO] Erro no ano {y}: {e}")

        conn.close()
        print(f"\nVarredura concluída! Total de {total_discovered} relatórios cadastrados.")

    elif args.command == "worker":
        workers = max(1, int(args.workers))
        batch_size = max(1, int(args.batch_size))
        conn = get_connection()
        cursor = conn.cursor()

        if args.reprocess_all:
            reset_cur = cursor.execute(
                "UPDATE reports SET status = 'DOWNLOADED', error_message = NULL WHERE status = 'INDEXED'"
            )
            conn.commit()
            print(
                f"[REPROCESS] {reset_cur.rowcount} relatórios INDEXED redefinidos para DOWNLOADED para sobrescrita.",
                flush=True,
            )

        where_parts = ["status IN ('DISCOVERED', 'DOWNLOADED')"]
        base_params: list = []
        if args.service_type:
            where_parts.append("LOWER(COALESCE(service_type, '')) = LOWER(?)")
            base_params.append(args.service_type.strip())
        where_sql = " AND ".join(where_parts)

        if args.priority == "apuracao-first":
            order_sql = (
                "CASE WHEN status = 'DOWNLOADED' THEN 0 ELSE 1 END, "
                "CASE WHEN COALESCE(service_type, '') LIKE 'Apura%' THEN 0 ELSE 1 END, "
                "published_year DESC, id DESC"
            )
        else:
            order_sql = (
                "CASE WHEN status = 'DOWNLOADED' THEN 0 ELSE 1 END, "
                "published_year DESC, id DESC"
            )

        initial_pending = cursor.execute(
            f"SELECT COUNT(*) FROM reports WHERE {where_sql}",
            tuple(base_params),
        ).fetchone()[0]

        print(
            f"Iniciando Worker paralelo v5.2 (Workers: {workers}, Lote: {batch_size}, "
            f"Prioridade: {args.priority}, Pendentes: {initial_pending})...",
            flush=True,
        )

        stop_requested = False

        def _handle_shutdown(signum, _frame):
            nonlocal stop_requested
            if not stop_requested:
                print(
                    f"\n[SINAL {signum}] Encerramento gracioso solicitado; concluindo lote em andamento...",
                    flush=True,
                )
            stop_requested = True

        total_ok = 0
        total_err = 0
        last_log_total = 0
        t_start = time.monotonic()
        max_in_flight = max(workers * 3, batch_size)
        in_flight: Dict[Any, Dict[str, Any]] = {}
        submitted_ids: set = set()
        prefetched_queue: deque = deque()

        def _refill_queue() -> None:
            fetch_n = max(max_in_flight * 4, len(submitted_ids) + max_in_flight * 2, 96)
            rows = cursor.execute(
                f"""
                SELECT id, external_number, title, audited_unit, uf, published_date,
                       executive_summary, locality, status, file_local_path
                FROM reports
                WHERE {where_sql}
                ORDER BY {order_sql}
                LIMIT ?
                """,
                (*base_params, fetch_n),
            ).fetchall()
            queued_ids = {j["id"] for j in prefetched_queue}
            for rep in rows:
                rid = rep["id"]
                if rid in submitted_ids or rid in queued_ids:
                    continue
                pdf_path = Path(rep["file_local_path"]) if rep["file_local_path"] else PDF_DIR / f"{rid}.pdf"
                prefetched_queue.append({
                    "id": rid,
                    "status": rep["status"],
                    "pdf_path": str(pdf_path),
                    "report_meta": {
                        "id": rid,
                        "external_number": rep["external_number"],
                        "title": rep["title"],
                        "audited_unit": rep["audited_unit"],
                        "uf": rep["uf"],
                        "published_date": rep["published_date"],
                        "executive_summary": rep["executive_summary"],
                        "locality": rep["locality"],
                    },
                })
                queued_ids.add(rid)

        def _persist_future_result(fut: Any, job: Dict[str, Any]) -> None:
            nonlocal total_ok, total_err
            rid = job["id"]
            submitted_ids.discard(rid)
            try:
                out = fut.result()
            except Exception as exc:
                out = {"ok": False, "report_id": rid, "error": f"{type(exc).__name__}: {exc}"}

            if out.get("ok"):
                try:
                    res = persist_parsed_payload(conn, out["payload"])
                    total_ok += 1
                    if args.delete_pdf_after:
                        p_del = Path(out["pdf_path"])
                        if p_del.exists():
                            p_del.unlink(missing_ok=True)
                    print(
                        f"   [OK] #{rid}: {res['page_count']} pág, {res['tables_count']} tab, "
                        f"{res['entities_count']} ent, Score: {res['quality_score']}% "
                        f"(Total: {total_ok})",
                        flush=True,
                    )
                except Exception as exc:
                    conn.rollback()
                    total_err += 1
                    err_msg = f"PersistError: {type(exc).__name__}: {exc}"
                    print(f"   [ERRO] Falha ao persistir relatório #{rid}: {err_msg}", flush=True)
                    cursor.execute(
                        """
                        UPDATE reports
                        SET status = 'QUARANTINE',
                            error_message = ?,
                            retry_count = COALESCE(retry_count, 0) + 1
                        WHERE id = ?
                        """,
                        (err_msg[:2000], rid),
                    )
                    conn.commit()
            else:
                total_err += 1
                err_msg = out.get("error") or "Unknown worker error"
                print(f"   [ERRO] Falha no relatório #{rid}: {err_msg}", flush=True)
                cursor.execute(
                    """
                    UPDATE reports
                    SET status = 'QUARANTINE',
                        error_message = ?,
                        retry_count = COALESCE(retry_count, 0) + 1
                    WHERE id = ?
                    """,
                    (err_msg[:2000], rid),
                )
                conn.commit()

        with ProcessPoolExecutor(max_workers=workers, initializer=_worker_ignore_signals) as executor:
            prev_sigint = signal.signal(signal.SIGINT, _handle_shutdown)
            prev_sigterm = signal.signal(signal.SIGTERM, _handle_shutdown)
            try:
                while not stop_requested:
                    while len(in_flight) < max_in_flight:
                        if args.max_reports > 0 and (total_ok + total_err + len(in_flight)) >= args.max_reports:
                            break
                        if not prefetched_queue:
                            _refill_queue()
                            if not prefetched_queue:
                                break
                        job = prefetched_queue.popleft()
                        submitted_ids.add(job["id"])
                        fut = executor.submit(_download_and_parse_job, job)
                        in_flight[fut] = job

                    if not in_flight:
                        if args.max_reports > 0 and (total_ok + total_err) >= args.max_reports:
                            print(
                                f"Limite máximo atingido ({args.max_reports} relatórios). Encerrando worker.",
                                flush=True,
                            )
                        else:
                            print("Nenhum relatório pendente de processamento. Fila concluída!", flush=True)
                        break

                    done_futs, _ = wait(in_flight.keys(), return_when=FIRST_COMPLETED)
                    for fut in done_futs:
                        job = in_flight.pop(fut)
                        _persist_future_result(fut, job)

                    processed_total = total_ok + total_err
                    if (
                        processed_total - last_log_total >= batch_size
                        or (args.max_reports > 0 and processed_total >= args.max_reports)
                    ):
                        last_log_total = processed_total
                        elapsed = max(0.001, time.monotonic() - t_start)
                        rate = processed_total / elapsed
                        remaining_now = cursor.execute(
                            f"SELECT COUNT(*) FROM reports WHERE {where_sql}",
                            tuple(base_params),
                        ).fetchone()[0]
                        eta_str = _format_eta(remaining_now / rate) if rate > 0 else "--:--:--"
                        print(
                            f"[LOTE] Acumulado: {total_ok} OK, {total_err} ERRO | Em voo: {len(in_flight)} | "
                            f"Taxa: {rate:.2f} rel/s | Restantes: {remaining_now} | ETA: {eta_str}",
                            flush=True,
                        )

                    if args.max_reports > 0 and processed_total >= args.max_reports:
                        for f_rem in list(in_flight.keys()):
                            f_rem.cancel()
                        print(
                            f"Limite máximo atingido ({args.max_reports} relatórios). Encerrando worker.",
                            flush=True,
                        )
                        break

                if stop_requested and in_flight:
                    for f_rem, j_rem in list(in_flight.items()):
                        if f_rem.done():
                            in_flight.pop(f_rem)
                            _persist_future_result(f_rem, j_rem)
                        else:
                            f_rem.cancel()
            finally:
                signal.signal(signal.SIGINT, prev_sigint)
                signal.signal(signal.SIGTERM, prev_sigterm)

        conn.close()
        print(f"Worker finalizado (OK: {total_ok}, ERRO: {total_err}).", flush=True)

    elif args.command == "process-pdf":
        conn = get_connection()
        res = process_pdf_report(conn, args.id, args.file)
        conn.close()
        print(f"Successfully processed report {args.id}: {json.dumps(res, indent=2)}")

    elif args.command == "process-all":
        pdf_dir = Path(args.dir)
        conn = get_connection()
        count = 0
        for f in pdf_dir.glob("*.pdf"):
            try:
                rep_id = int(f.stem)
                process_pdf_report(conn, rep_id, f)
                count += 1
                print(f"Processed {f.name}")
            except Exception as e:
                print(f"Error processing {f.name}: {e}")
        conn.close()
        print(f"Finished processing {count} reports.")

    elif args.command == "search":
        conn = get_connection()
        results = hybrid_search(conn, args.query, limit=args.limit)
        conn.close()
        print(json.dumps(results, indent=2, ensure_ascii=False))

    elif args.command == "serve":
        import uvicorn
        from .api.app import app
        uvicorn.run(app, host=args.host, port=args.port)

    elif args.command == "export":
        base_out = Path(args.out_dir)
        md_dir = base_out / "markdown_reports"
        exp_dir = base_out / "exports"
        md_dir.mkdir(parents=True, exist_ok=True)
        exp_dir.mkdir(parents=True, exist_ok=True)

        conn = get_connection()
        cur = conn.cursor()

        # 1. Export individual Markdown reports
        md_count = 0
        for r in cur.execute("SELECT id, full_markdown FROM reports WHERE status='INDEXED' AND full_markdown IS NOT NULL"):
            (md_dir / f"{r['id']}.md").write_text(r["full_markdown"], encoding="utf-8")
            md_count += 1

        # 2. Export v_company_findings to JSONL
        comp_path = exp_dir / "companies_findings.jsonl"
        comp_rows = cur.execute("SELECT * FROM v_company_findings").fetchall()
        with open(comp_path, "w", encoding="utf-8") as f:
            for row in comp_rows:
                f.write(json.dumps(dict(row), ensure_ascii=False) + "\n")

        # 3. Export v_reports_catalog to JSONL
        cat_path = exp_dir / "reports_catalog.jsonl"
        cat_rows = cur.execute("SELECT * FROM v_reports_catalog WHERE status='INDEXED'").fetchall()
        with open(cat_path, "w", encoding="utf-8") as f:
            for row in cat_rows:
                f.write(json.dumps(dict(row), ensure_ascii=False) + "\n")

        conn.close()
        print(f"Exported {md_count} Markdown reports to {md_dir} and analytical JSONL files to {exp_dir}")


if __name__ == "__main__":
    main()
