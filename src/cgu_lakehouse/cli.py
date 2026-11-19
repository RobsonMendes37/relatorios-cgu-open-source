"""Command-line interface (CLI) for CGU Audit Lakehouse."""

import argparse
import sys
import json
from pathlib import Path

from .database.db import get_connection, init_db
from .crawler.eaud_crawler import crawl_date_window, download_report_file
from .crawler.partitioner import generate_initial_windows
from .parsers.pdf_extractor import process_pdf_report
from .parsers.reverse_linker import run_reverse_entity_linking
from .parsers.embeddings import hybrid_search
from .config import PDF_DIR, DB_PATH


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
    sub_worker = subparsers.add_parser("worker", help="Continuous background worker to download and parse PDFs")
    sub_worker.add_argument("--batch-size", type=int, default=10, help="Number of reports per batch")
    sub_worker.add_argument("--max-reports", type=int, default=0, help="Stop after N reports (0 = infinite until done)")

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
        conn = get_connection()
        cursor = conn.cursor()
        print(f"Iniciando Worker contínuo de processamento de PDFs (Lote: {args.batch_size})...")
        total_done = 0

        while True:
            # Fetch batch of reports that need download or parsing
            pending = cursor.execute(
                """
                SELECT id, title, status, file_local_path
                FROM reports
                WHERE status IN ('DISCOVERED', 'DOWNLOADED')
                ORDER BY published_year DESC, id DESC
                LIMIT ?
                """,
                (args.batch_size,),
            ).fetchall()

            if not pending:
                print("Nenhum relatório pendente de processamento. Fila concluída!")
                break

            for rep in pending:
                rid = rep["id"]
                st = rep["status"]
                pdf_path = Path(rep["file_local_path"]) if rep["file_local_path"] else PDF_DIR / f"{rid}.pdf"

                try:
                    if st == "DISCOVERED" or not pdf_path.exists():
                        print(f"-> Baixando PDF #{rid}...")
                        pdf_path = download_report_file(rid, output_dir=PDF_DIR)
                        cursor.execute("UPDATE reports SET status = 'DOWNLOADED', file_local_path = ? WHERE id = ?", (str(pdf_path), rid))
                        conn.commit()

                    print(f"-> Decompondo #{rid} ({pdf_path.name})...")
                    res = process_pdf_report(conn, rid, pdf_path)
                    total_done += 1
                    print(f"   [OK] #{rid}: {res['page_count']} pág, {res['tables_count']} tab, {res['entities_count']} ent, Score: {res['quality_score']}% (Total: {total_done})")

                except Exception as e:
                    print(f"   [ERRO] Falha no relatório #{rid}: {e}")
                    cursor.execute("UPDATE reports SET status = 'QUARANTINE', error_message = ? WHERE id = ?", (str(e), rid))
                    conn.commit()

                if args.max_reports > 0 and total_done >= args.max_reports:
                    print(f"Limite máximo atingido ({args.max_reports} relatórios). Encerrando worker.")
                    conn.close()
                    return

        conn.close()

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
