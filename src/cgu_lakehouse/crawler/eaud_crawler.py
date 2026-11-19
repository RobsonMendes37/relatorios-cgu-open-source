"""Crawler for CGU e-Aud Platform (eaud.cgu.gov.br)."""

import time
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
    PDF_DIR,
)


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
) -> Path:
    """
    Downloads official CGU report file from:
    GET https://eaud.cgu.gov.br/relatorios/download/{id}
    """
    target_dir = Path(output_dir) if output_dir else PDF_DIR
    target_dir.mkdir(parents=True, exist_ok=True)
    out_file = target_dir / f"{report_id}.pdf"

    url = EAUD_DOWNLOAD_URL_TEMPLATE.format(id=report_id)
    headers = {"User-Agent": DEFAULT_USER_AGENT}

    resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS, stream=True)
    resp.raise_for_status()

    with open(out_file, "wb") as f:
        for chunk in resp.iter_content(chunk_size=65536):
            if chunk:
                f.write(chunk)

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
