"""Crawler for CGU e-Aud Platform (eaud.cgu.gov.br)."""

import io
import os
import threading
import time
import zipfile
import requests
import sqlite3
from pathlib import Path
from typing import Dict, Any, List, Optional

from .partitioner import (
    split_date_window,
    should_split_window,
    register_job_window,
)
from ..config import (
    EAUD_SEARCH_API_URL,
    EAUD_DOWNLOAD_URL_TEMPLATE,
    DEFAULT_PAGE_SIZE,
    DEFAULT_USER_AGENT,
    REQUEST_TIMEOUT_SECONDS,
    MAX_RETRIES,
    PDF_DIR,
)

_THREAD_LOCAL = threading.local()


def _get_session() -> requests.Session:
    """Returns a process- and thread-local HTTP keep-alive session."""
    pid = os.getpid()
    session = getattr(_THREAD_LOCAL, "session", None)
    session_pid = getattr(_THREAD_LOCAL, "pid", None)
    if session is None or session_pid != pid:
        session = requests.Session()
        session.headers.update({"User-Agent": DEFAULT_USER_AGENT})
        _THREAD_LOCAL.session = session
        _THREAD_LOCAL.pid = pid
    return session


def _extract_pdf_bytes(raw: bytes, report_id: int) -> bytes:
    """Validates %PDF magic header or extracts the PDF member from a ZIP payload."""
    if not raw:
        raise ValueError(f"Empty download payload for report {report_id}")

    stripped = raw[:32].lstrip()
    if stripped.startswith(b"%PDF"):
        offset = raw.find(b"%PDF")
        return raw[offset:] if offset > 0 else raw

    if raw.startswith(b"PK\x03\x04"):
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            candidates = [
                info
                for info in zf.infolist()
                if not info.is_dir() and not info.filename.startswith("__MACOSX/")
            ]
            # Prefer explicit .pdf entries first
            candidates.sort(key=lambda info: (0 if info.filename.lower().endswith(".pdf") else 1, info.filename))
            for info in candidates:
                member_bytes = zf.read(info.filename)
                if member_bytes[:32].lstrip().startswith(b"%PDF"):
                    offset = member_bytes.find(b"%PDF")
                    return member_bytes[offset:] if offset > 0 else member_bytes
        raise ValueError(f"ZIP payload for report {report_id} contains no valid PDF file")

    raise ValueError(f"Unexpected non-PDF payload for report {report_id} (magic={raw[:16]!r})")


def fetch_page_metadata(
    date_start: str,
    date_end: str,
    offset: int = 0,
    page_size: int = DEFAULT_PAGE_SIZE,
    query_term: str = "",
) -> Dict[str, Any]:
    """
    Calls official CGU e-Aud search API:
    GET https://eaud.cgu.gov.br/api/relatorios/pesquisa
    """
    params = {
        "apenasAbertas": "false",
        "exibirColunaPendencias": "false",
        "apenasModificadasNosUltimos30Dias": "false",
        "colunaOrdenacao": "dataPublicacao",
        "direcaoOrdenacao": "DESC",
        "tamanhoPagina": page_size,
        "offset": offset,
        "dataPublicacaoInicio": date_start,
        "dataPublicacaoFim": date_end,
        "palavraChave": query_term,
    }
    headers = {
        "User-Agent": DEFAULT_USER_AGENT,
        "Accept": "application/json, text/plain, */*",
    }

    resp = requests.get(
        EAUD_SEARCH_API_URL,
        params=params,
        headers=headers,
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    return resp.json()


def download_report_file(
    report_id: int,
    output_dir: Optional[Path | str] = None,
    retries: Optional[int] = None,
) -> Path:
    """
    Downloads official CGU report file from:
    GET https://eaud.cgu.gov.br/relatorios/download/{id}
    Uses keep-alive sessions, retries on 429/5xx/network errors,
    validates %PDF or ZIP-wrapped %PDF payloads, and writes atomically.
    """
    target_dir = Path(output_dir) if output_dir else PDF_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    out_file = target_dir / f"{report_id}.pdf"

    url = EAUD_DOWNLOAD_URL_TEMPLATE.format(id=report_id)
    max_attempts = max(1, int(MAX_RETRIES if retries is None else retries))
    session = _get_session()

    raw_bytes: Optional[bytes] = None
    for attempt in range(max_attempts):
        try:
            resp = session.get(url, timeout=REQUEST_TIMEOUT_SECONDS)
            if resp.status_code == 429 or 500 <= resp.status_code < 600:
                if attempt + 1 < max_attempts:
                    wait_s = min(float(2 ** attempt), 15.0)
                    retry_after = resp.headers.get("Retry-After") if hasattr(resp, "headers") else None
                    if retry_after:
                        try:
                            wait_s = max(wait_s, min(float(retry_after), 30.0))
                        except ValueError:
                            pass
                    time.sleep(wait_s)
                    continue
                resp.raise_for_status()

            resp.raise_for_status()
            raw_bytes = resp.content or b""
            break
        except requests.RequestException as exc:
            # Never retry deterministic 4xx client errors (other than 429 handled above)
            if (
                isinstance(exc, requests.HTTPError)
                and exc.response is not None
                and 400 <= exc.response.status_code < 500
                and exc.response.status_code != 429
            ):
                raise
            if attempt + 1 >= max_attempts:
                raise
            time.sleep(min(float(2 ** attempt), 15.0))

    pdf_bytes = _extract_pdf_bytes(raw_bytes or b"", report_id)
    tmp_file = target_dir / f".{report_id}.{os.getpid()}.{threading.get_ident()}.pdf.tmp"
    try:
        with open(tmp_file, "wb") as f:
            f.write(pdf_bytes)
            f.flush()
        os.replace(tmp_file, out_file)
    except Exception:
        if tmp_file.exists():
            tmp_file.unlink(missing_ok=True)
        raise

    return out_file


def save_discovered_report(conn: sqlite3.Connection, item: Dict[str, Any]) -> int:
    """Saves a discovered report from the API json response into reports table."""
    rep_id = item.get("id") or item.get("idRelatorio")
    if not rep_id:
        return 0

    external_num = item.get("numRelatorioPesquisaExterna") or item.get("numeroRelatorio")
    file_id = item.get("idArquivo")
    title = item.get("titulo") or item.get("descricao") or f"Relatório {rep_id}"
    service_type = item.get("tipoServico")
    activity_group = item.get("grupoAtividade")
    action_line = item.get("linhaAcao")
    unit = item.get("unidadesAuditadas") or item.get("unidadeAuditada")
    locality = item.get("localidades") or item.get("localidade")
    uf = item.get("uf") or item.get("siglaUf")
    pub_date = item.get("dataPublicacao")
    summary = item.get("destaqueSemTagHtml") or item.get("sumarioExecutivo") or item.get("destaque") or ""
    pdf_url = EAUD_DOWNLOAD_URL_TEMPLATE.format(id=rep_id)

    year = None
    if pub_date:
        # Check DD/MM/YYYY or YYYY-MM-DD
        if len(str(pub_date)) >= 10:
            if "/" in str(pub_date):
                try:
                    year = int(str(pub_date).split("/")[-1][:4])
                except ValueError:
                    pass
            elif "-" in str(pub_date):
                try:
                    year = int(str(pub_date).split("-")[0][:4])
                except ValueError:
                    pass

    cursor = conn.cursor()
    cursor.execute(
        """
        INSERT OR IGNORE INTO reports (
            id, file_id, external_number, title, service_type,
            activity_group, action_line, audited_unit, locality, uf,
            published_date, published_year, executive_summary,
            pdf_url, status
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'DISCOVERED')
        """,
        (
            rep_id,
            file_id,
            str(external_num) if external_num else None,
            title,
            service_type,
            activity_group,
            action_line,
            unit,
            locality,
            uf,
            pub_date,
            year,
            summary,
            pdf_url,
        ),
    )
    conn.commit()
    return rep_id


def crawl_date_window(
    conn: sqlite3.Connection,
    date_start: str,
    date_end: str,
    download_files: bool = False,
) -> int:
    """
    Crawls a given date window. If total items >= 9500 (approaching the 10,000 item limit),
    recursively splits the window in half to ensure 100% complete capture!
    """
    window_key = register_job_window(conn, date_start, date_end, status="RUNNING")
    cursor = conn.cursor()

    first_page = fetch_page_metadata(date_start, date_end, offset=0, page_size=50)
    total_records = (
        first_page.get("recordsFiltered")
        or first_page.get("recordsTotal")
        or first_page.get("totalRegistros")
        or 0
    )

    # Check B1 safety threshold
    if should_split_window(total_records):
        cursor.execute("UPDATE ingestion_jobs SET status = 'SPLIT' WHERE window_key = ?", (window_key,))
        conn.commit()

        (w1_start, w1_end), (w2_start, w2_end) = split_date_window(date_start, date_end)
        count1 = crawl_date_window(conn, w1_start, w1_end, download_files)
        count2 = crawl_date_window(conn, w2_start, w2_end, download_files)
        return count1 + count2

    # Process items in first page
    items = first_page.get("data", []) or first_page.get("itens", [])
    collected = 0
    for it in items:
        rid = save_discovered_report(conn, it)
        if rid:
            collected += 1
            if download_files:
                try:
                    download_report_file(rid)
                except Exception:
                    pass

    # Paging loop
    offset = 50
    while offset < total_records:
        page_data = fetch_page_metadata(date_start, date_end, offset=offset, page_size=50)
        page_items = page_data.get("data", []) or page_data.get("itens", [])
        if not page_items:
            break

        for it in page_items:
            rid = save_discovered_report(conn, it)
            if rid:
                collected += 1
                if download_files:
                    try:
                        download_report_file(rid)
                    except Exception:
                        pass

        offset += len(page_items)
        cursor.execute(
            "UPDATE ingestion_jobs SET last_offset = ?, total_discovered = ? WHERE window_key = ?",
            (offset, collected, window_key),
        )
        conn.commit()
        time.sleep(0.05)

    cursor.execute(
        "UPDATE ingestion_jobs SET status = 'COMPLETED', total_discovered = ? WHERE window_key = ?",
        (collected, window_key),
    )
    conn.commit()
    return collected
