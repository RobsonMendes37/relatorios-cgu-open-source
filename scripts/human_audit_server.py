#!/usr/bin/env python3
"""
Sistema Local de Auditoria Humana Cega — Validação do Dataset CGU (TCC BR-ACC Audit).

Características científicas e de auditoria:
- 100% cego durante a revisão: rótulos/confianças/racionais de LLMs e v5.3 NUNCA são enviados à tela de revisão.
- Incremental e determinístico (seed=42): a ordem das filas é estratificada-intercalada (positivos/negativos e anos),
  de modo que parar a qualquer momento (ex.: 50, 100, 199 ou 400 casos) preserva uma amostra estatisticamente válida.
- Histórico completo em log append-only (human_audit_events.jsonl) com timestamp UTC/local, ação clicada,
  tempo de leitura (ms), observações e encadeamento SHA-256 para auditabilidade.
- Exportação sob demanda de métricas (Precisão, Revocação, Especificidade, F1, Acurácia, Cohen's Kappa + IC 95%
  via bootstrap) comparando Humano vs. v2.2-lite, v2.2-top e v5.3, com tabela LaTeX pronta para o TCC.

Uso:
    python3 scripts/human_audit_server.py --port 8765
    python3 scripts/human_audit_server.py --export-only
"""

from __future__ import annotations

import argparse
import hashlib
import html
import json
import math
import random
import re
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent
DB_PATH = BASE_DIR / "data" / "cgu_lakehouse.db"
AUDIT_DIR = BASE_DIR / "data" / "human_audit"
PNCP_658_FILE = AUDIT_DIR / "pncp_ml_targets_658.json"
EVENTS_LOG = AUDIT_DIR / "human_audit_events.jsonl"
STATE_FILE = AUDIT_DIR / "human_audit_state.json"
METRICS_JSON = AUDIT_DIR / "human_audit_metrics_tcc.json"
REPORT_MD = AUDIT_DIR / "human_audit_report_tcc.md"

POSITIVE_ROLES = {"ALVO_IRREGULARIDADE_CONFIRMADA", "PARTICIPANTE_CONLUIO_COTACAO"}
V53_POSITIVE_ROLES = {"ALVO_IRREGULARIDADE", "ALVO_IRREGULARIDADE_CONFIRMADA", "PARTICIPANTE_CONLUIO_COTACAO"}
VALID_LABELS = {"ALVO", "NAO_ALVO", "INCONCLUSIVO"}


def now_timestamps() -> tuple[str, str]:
    utc_dt = datetime.now(timezone.utc)
    local_dt = datetime.now().astimezone()
    return utc_dt.isoformat(timespec="seconds"), local_dt.isoformat(timespec="seconds")


def format_cnpj(cnpj: str) -> str:
    d = re.sub(r"\D", "", cnpj or "")
    if len(d) == 14:
        return f"{d[:2]}.{d[2:5]}.{d[5:8]}/{d[8:12]}-{d[12:]}"
    return cnpj or ""


def reflow_pdf_text(text: str) -> str:
    """Compacta quebras de linha artificiais (1 palavra por linha) comuns em tabelas extraídas de PDF."""
    if not text:
        return ""
    lines = text.replace("\r\n", "\n").split("\n")
    out: list[str] = []
    buf: list[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            if buf:
                out.append(" ".join(buf))
                buf = []
            out.append("")
            continue
        # Se a linha anterior era curta (típico de quebra de coluna/tabela PDF) e esta não começa tópico novo
        if buf and len(buf[-1]) < 48 and not re.match(r"^(\d+[\.\)]\s|[-•\*]\s|Tabela\s|Quadro\s|Constatação\s|Achado\s)", s, re.I):
            buf.append(s)
        else:
            if buf:
                out.append(" ".join(buf))
            buf = [s]
    if buf:
        out.append(" ".join(buf))
    cleaned = "\n".join(out)
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def is_llm_positive(role: str | None, cgu_status: str | None) -> bool:
    if not role:
        return False
    if role not in POSITIVE_ROLES:
        return False
    if cgu_status is not None and cgu_status != "" and cgu_status != "CONFIRMADA":
        return False
    return True


def is_v53_positive(role: str | None) -> bool:
    if not role:
        return False
    r = role.upper().strip()
    return r in V53_POSITIVE_ROLES or r.startswith("ALVO")


def connect_ro() -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def interleave_stratified(items: list[dict[str, Any]], key_fn, seed: int = 42) -> list[dict[str, Any]]:
    """Intercala determinística e equilibradamente os estratos para que qualquer prefixo seja representativo."""
    rng = random.Random(seed)
    buckets: dict[Any, list[dict[str, Any]]] = {}
    for item in items:
        k = key_fn(item)
        buckets.setdefault(k, []).append(item)
    sorted_keys = sorted(buckets.keys(), key=lambda x: str(x))
    for k in sorted_keys:
        rng.shuffle(buckets[k])
    out: list[dict[str, Any]] = []
    idx = 0
    while True:
        added = False
        for k in sorted_keys:
            if idx < len(buckets[k]):
                out.append(buckets[k][idx])
                added = True
        if not added:
            break
        idx += 1
    return out


class AuditStore:
    def __init__(self, db_path: Path = DB_PATH) -> None:
        self.db_path = db_path
        AUDIT_DIR.mkdir(parents=True, exist_ok=True)
        self.session_id = str(uuid.uuid4())[:8]
        self.queues: dict[str, list[dict[str, Any]]] = {}
        self.item_index: dict[str, dict[str, Any]] = {}
        self.labels: dict[str, dict[str, Any]] = {}
        self.skips: set[str] = set()
        self.last_sha256: str = "GENESIS"
        self.event_count: int = 0
        self._load_queues()
        self._load_events()

    def _load_queues(self) -> None:
        conn = connect_ro()
        try:
            # --- Fila 1: 199 pares da amostra estratificada de 50 relatórios (v2.2-top) ---
            rows_q1 = conn.execute(
                """
                SELECT
                    t.report_id,
                    t.cnpj,
                    COALESCE(l.entity_name, t.entity_name) AS entity_name,
                    t.entity_role_llm AS top_role,
                    t.cgu_status AS top_status,
                    l.entity_role_llm AS lite_role,
                    l.cgu_status AS lite_status,
                    COALESCE(l.literal_quote, t.literal_quote) AS anchor_quote,
                    v.v53_role AS v53_role,
                    v.v53_evidence_page AS v53_page,
                    r.external_number,
                    r.published_year,
                    r.title,
                    r.audited_unit,
                    r.service_type,
                    r.uf,
                    r.locality,
                    r.pdf_url,
                    r.page_count,
                    r.executive_summary
                FROM entity_llm_judgments t
                JOIN reports r ON r.id = t.report_id
                LEFT JOIN entity_llm_judgments l
                    ON l.report_id = t.report_id AND l.cnpj = t.cnpj AND l.prompt_version = 'v2.2'
                LEFT JOIN entity_deterministic_v53 v
                    ON v.report_id = t.report_id AND v.cnpj = t.cnpj
                WHERE t.prompt_version = 'v2.2-top'
                ORDER BY t.report_id, t.cnpj
                """
            ).fetchall()

            q1_raw: list[dict[str, Any]] = []
            q1_keys: set[tuple[int, str]] = set()
            for row in rows_q1:
                d = dict(row)
                item_id = f"q1:{d['report_id']}:{d['cnpj']}"
                q1_keys.add((int(d["report_id"]), str(d["cnpj"])))
                lite_pos = is_llm_positive(d["lite_role"], d["lite_status"])
                top_pos = is_llm_positive(d["top_role"], d["top_status"])
                v53_pos = is_v53_positive(d["v53_role"])
                rec = {
                    "item_id": item_id,
                    "queue_id": "amostra_50",
                    "report_id": int(d["report_id"]),
                    "cnpj": str(d["cnpj"]),
                    "entity_name": d["entity_name"] or "",
                    "external_number": d["external_number"] or str(d["report_id"]),
                    "published_year": int(d["published_year"] or 0),
                    "title": d["title"] or "",
                    "audited_unit": d["audited_unit"] or "",
                    "service_type": d["service_type"] or "",
                    "uf": d["uf"] or "",
                    "locality": d["locality"] or "",
                    "pdf_url": d["pdf_url"] or "",
                    "page_count": int(d["page_count"] or 0),
                    "executive_summary": (d["executive_summary"] or "").strip(),
                    "_anchor_quote": d["anchor_quote"] or "",
                    "_v53_page": d["v53_page"],
                    # Campos ocultos (NUNCA enviados na revisão cega, usados apenas em /api/metrics)
                    "_hidden": {
                        "lite_role": d["lite_role"],
                        "lite_status": d["lite_status"],
                        "lite_positive": lite_pos,
                        "top_role": d["top_role"],
                        "top_status": d["top_status"],
                        "top_positive": top_pos,
                        "v53_role": d["v53_role"],
                        "v53_positive": v53_pos,
                        "split": (
                            "2026_teste_cego"
                            if int(d["published_year"] or 0) >= 2026
                            else ("2025_validacao" if int(d["published_year"] or 0) == 2025 else "2022_2024_treino")
                        ),
                    },
                }
                q1_raw.append(rec)

            q1_ordered = interleave_stratified(
                q1_raw,
                key_fn=lambda x: (
                    1 if x["_hidden"]["lite_positive"] else 0,
                    x["_hidden"]["split"],
                ),
                seed=42,
            )

            # --- Fila Principal (Tab 1): 658 Alvos PNCP do ML + 142 Distratores Cegos = 800 casos (lotes de 100) ---
            pncp_map: dict[str, str] = {}
            if PNCP_658_FILE.exists():
                pncp_json = json.loads(PNCP_658_FILE.read_text(encoding="utf-8"))
                for c in pncp_json.get("train_2022_2024", []):
                    pncp_map[c] = "2022_2024_treino"
                for c in pncp_json.get("val_2025", []):
                    pncp_map[c] = "2025_validacao"
                for c in pncp_json.get("test_2026", []):
                    pncp_map[c] = "2026_teste_cego"

            rows_all_v22 = conn.execute(
                """
                SELECT
                    l.report_id,
                    l.cnpj,
                    l.entity_name,
                    l.entity_role_llm AS lite_role,
                    l.cgu_status AS lite_status,
                    l.literal_quote AS anchor_quote,
                    l.quote_verified,
                    v.v53_role AS v53_role,
                    v.v53_evidence_page AS v53_page,
                    r.external_number,
                    r.published_year,
                    r.title,
                    r.audited_unit,
                    r.service_type,
                    r.uf,
                    r.locality,
                    r.pdf_url,
                    r.page_count,
                    r.executive_summary
                FROM entity_llm_judgments l
                JOIN reports r ON r.id = l.report_id
                LEFT JOIN entity_deterministic_v53 v
                    ON v.report_id = l.report_id AND v.cnpj = l.cnpj
                WHERE l.prompt_version = 'v2.2'
                  AND r.published_year BETWEEN 2022 AND 2026
                  AND l.cnpj IS NOT NULL
                ORDER BY l.quote_verified DESC, r.published_year DESC, l.report_id, l.cnpj
                """
            ).fetchall()

            def _make_rec(d: dict[str, Any], queue_id: str, prefix: str, split_override: str | None = None, is_ml_658: bool = False) -> dict[str, Any]:
                yr = int(d["published_year"] or 0)
                split = split_override or (
                    "2026_teste_cego" if yr >= 2026 else ("2025_validacao" if yr == 2025 else "2022_2024_treino")
                )
                return {
                    "item_id": f"{prefix}:{d['report_id']}:{d['cnpj']}",
                    "queue_id": queue_id,
                    "report_id": int(d["report_id"]),
                    "cnpj": str(d["cnpj"]),
                    "entity_name": d["entity_name"] or "",
                    "external_number": d["external_number"] or str(d["report_id"]),
                    "published_year": yr,
                    "title": d["title"] or "",
                    "audited_unit": d["audited_unit"] or "",
                    "service_type": d["service_type"] or "",
                    "uf": d["uf"] or "",
                    "locality": d["locality"] or "",
                    "pdf_url": d["pdf_url"] or "",
                    "page_count": int(d["page_count"] or 0),
                    "executive_summary": (d["executive_summary"] or "").strip(),
                    "_anchor_quote": d["anchor_quote"] or "",
                    "_v53_page": d["v53_page"],
                    "_hidden": {
                        "lite_role": d["lite_role"],
                        "lite_status": d["lite_status"],
                        "lite_positive": is_llm_positive(d["lite_role"], d["lite_status"]),
                        "top_role": None,
                        "top_status": None,
                        "top_positive": None,
                        "v53_role": d["v53_role"],
                        "v53_positive": is_v53_positive(d["v53_role"]),
                        "split": split,
                        "is_ml_658_target": is_ml_658,
                    },
                }

            # Seleciona 1 registro principal por CNPJ dos 658 alvos PNCP na janela temporal correta
            ml_pos_by_cnpj: dict[str, dict[str, Any]] = {}
            neg_candidates: list[dict[str, Any]] = []
            seen_neg_cnpj: set[str] = set()

            for row in rows_all_v22:
                d = dict(row)
                c_digits = re.sub(r"\D", "", str(d["cnpj"] or ""))
                yr = int(d["published_year"] or 0)
                pos = is_llm_positive(d["lite_role"], d["lite_status"])
                if c_digits in pncp_map and pos and c_digits not in ml_pos_by_cnpj:
                    target_split = pncp_map[c_digits]
                    year_ok = (
                        (target_split == "2022_2024_treino" and 2022 <= yr <= 2024)
                        or (target_split == "2025_validacao" and yr == 2025)
                        or (target_split == "2026_teste_cego" and yr == 2026)
                    )
                    if year_ok:
                        ml_pos_by_cnpj[c_digits] = _make_rec(d, "ml_658_pncp", "ml", split_override=target_split, is_ml_658=True)
                elif (not pos) and (c_digits not in pncp_map) and (c_digits not in seen_neg_cnpj) and len(c_digits) == 14:
                    seen_neg_cnpj.add(c_digits)
                    neg_candidates.append(d)

            # Seleciona 142 distratores negativos cegos estratificados por ano (total 658 + 142 = 800 casos)
            neg_by_split: dict[str, list[dict[str, Any]]] = {"2026_teste_cego": [], "2025_validacao": [], "2022_2024_treino": []}
            for d in neg_candidates:
                yr = int(d["published_year"] or 0)
                sp = "2026_teste_cego" if yr >= 2026 else ("2025_validacao" if yr == 2025 else "2022_2024_treino")
                neg_by_split[sp].append(d)

            rng_neg = random.Random(42)
            distractors: list[dict[str, Any]] = []
            # Proporcional aos 658 (422 / 100 / 136 -> ~91 / 22 / 29 = 142)
            for sp, quota in [("2026_teste_cego", 29), ("2025_validacao", 22), ("2022_2024_treino", 91)]:
                pool = neg_by_split[sp]
                rng_neg.shuffle(pool)
                for d in pool[:quota]:
                    distractors.append(_make_rec(d, "ml_658_pncp", "ml", split_override=sp, is_ml_658=False))

            ml_658_all = list(ml_pos_by_cnpj.values()) + distractors
            ml_658_ordered = interleave_stratified(
                ml_658_all,
                key_fn=lambda x: (
                    0 if x["_hidden"]["split"] == "2026_teste_cego" else (1 if x["_hidden"]["split"] == "2025_validacao" else 2),
                    1 if x["_hidden"]["lite_positive"] else 0,
                ),
                seed=42,
            )

            ml_keys = {(it["report_id"], it["cnpj"]) for it in ml_658_ordered}

            # --- Fila 3: Amostra expandida incremental 2022–2026 (restante fora de ml_658 e amostra_50) ---
            q2_raw: list[dict[str, Any]] = []
            for row in rows_all_v22:
                d = dict(row)
                key_pair = (int(d["report_id"]), str(d["cnpj"]))
                if key_pair in q1_keys or key_pair in ml_keys:
                    continue
                q2_raw.append(_make_rec(d, "expandida_2022_2026", "q2"))

            q2_ordered = interleave_stratified(
                q2_raw,
                key_fn=lambda x: (
                    0 if x["_hidden"]["split"] == "2026_teste_cego" else (1 if x["_hidden"]["split"] == "2025_validacao" else 2),
                    1 if x["_hidden"]["lite_positive"] else 0,
                ),
                seed=42,
            )

            self.queues = {
                "ml_658_pncp": ml_658_ordered,
                "amostra_50": q1_ordered,
                "expandida_2022_2026": q2_ordered,
            }
            self.item_index = {}
            for qlist in self.queues.values():
                for idx, item in enumerate(qlist):
                    item["queue_pos"] = idx + 1
                    self.item_index[item["item_id"]] = item
        finally:
            conn.close()

    def _load_events(self) -> None:
        self.labels = {}
        self.skips = set()
        self.last_sha256 = "GENESIS"
        self.event_count = 0
        if not EVENTS_LOG.exists():
            return
        with EVENTS_LOG.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                ev = json.loads(line)
                self.event_count += 1
                self.last_sha256 = ev.get("event_sha256", self.last_sha256)
                act = ev.get("action")
                item_id = ev.get("item_id")
                if not item_id:
                    continue
                if act in ("label", "relabel"):
                    self.labels[item_id] = {
                        "item_id": item_id,
                        "queue_id": ev.get("queue_id"),
                        "report_id": ev.get("report_id"),
                        "cnpj": ev.get("cnpj"),
                        "human_label": ev.get("human_label"),
                        "notes": ev.get("notes", ""),
                        "time_spent_ms": ev.get("time_spent_ms", 0),
                        "timestamp_utc": ev.get("timestamp_utc"),
                        "timestamp_local": ev.get("timestamp_local"),
                        "event_id": ev.get("event_id"),
                        "revision_count": self.labels.get(item_id, {}).get("revision_count", 0) + 1,
                    }
                    self.skips.discard(item_id)
                elif act == "skip":
                    if item_id not in self.labels:
                        self.skips.add(item_id)

    def append_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        ts_utc, ts_local = now_timestamps()
        self.event_count += 1
        ev = {
            "event_id": self.event_count,
            "timestamp_utc": ts_utc,
            "timestamp_local": ts_local,
            "session_id": self.session_id,
            **payload,
            "prev_sha256": self.last_sha256,
        }
        canonical = json.dumps(ev, ensure_ascii=False, sort_keys=True)
        ev_hash = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
        ev["event_sha256"] = ev_hash
        self.last_sha256 = ev_hash
        with EVENTS_LOG.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(ev, ensure_ascii=False) + "\n")
        self._save_state_snapshot()
        return ev

    def _save_state_snapshot(self) -> None:
        snapshot = {
            "updated_at_utc": now_timestamps()[0],
            "total_events": self.event_count,
            "last_event_sha256": self.last_sha256,
            "labeled_count": len(self.labels),
            "skipped_count": len(self.skips),
            "labels": self.labels,
        }
        tmp = STATE_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(STATE_FILE)

    def record_label(
        self,
        item_id: str,
        human_label: str,
        notes: str = "",
        time_spent_ms: int = 0,
    ) -> dict[str, Any]:
        if item_id not in self.item_index:
            raise ValueError(f"Item desconhecido: {item_id}")
        if human_label not in VALID_LABELS:
            raise ValueError(f"Rótulo inválido: {human_label}")
        item = self.item_index[item_id]
        prev = self.labels.get(item_id, {}).get("human_label")
        action = "relabel" if prev is not None else "label"
        ev = self.append_event(
            {
                "action": action,
                "queue_id": item["queue_id"],
                "item_id": item_id,
                "report_id": item["report_id"],
                "cnpj": item["cnpj"],
                "human_label": human_label,
                "previous_label": prev,
                "notes": (notes or "").strip()[:500],
                "time_spent_ms": max(0, int(time_spent_ms or 0)),
            }
        )
        self.labels[item_id] = {
            "item_id": item_id,
            "queue_id": item["queue_id"],
            "report_id": item["report_id"],
            "cnpj": item["cnpj"],
            "human_label": human_label,
            "notes": (notes or "").strip()[:500],
            "time_spent_ms": max(0, int(time_spent_ms or 0)),
            "timestamp_utc": ev["timestamp_utc"],
            "timestamp_local": ev["timestamp_local"],
            "event_id": ev["event_id"],
            "revision_count": self.labels.get(item_id, {}).get("revision_count", 0) + 1,
        }
        self.skips.discard(item_id)
        self._save_state_snapshot()
        return ev

    def record_skip(self, item_id: str, time_spent_ms: int = 0) -> dict[str, Any]:
        if item_id not in self.item_index:
            raise ValueError(f"Item desconhecido: {item_id}")
        item = self.item_index[item_id]
        ev = self.append_event(
            {
                "action": "skip",
                "queue_id": item["queue_id"],
                "item_id": item_id,
                "report_id": item["report_id"],
                "cnpj": item["cnpj"],
                "time_spent_ms": max(0, int(time_spent_ms or 0)),
            }
        )
        if item_id not in self.labels:
            self.skips.add(item_id)
        return ev

    def get_blind_item_payload(self, item_id: str) -> dict[str, Any]:
        """Monta payload 100% CEGO com trechos literais do PDF (sem nenhum dado de classificação do LLM)."""
        item = self.item_index[item_id]
        snippets, matched_pages = self._extract_pdf_evidence(item)
        existing = self.labels.get(item_id)
        return {
            "item_id": item["item_id"],
            "queue_id": item["queue_id"],
            "queue_pos": item["queue_pos"],
            "queue_total": len(self.queues[item["queue_id"]]),
            "report_id": item["report_id"],
            "external_number": item["external_number"],
            "published_year": item["published_year"],
            "title": item["title"],
            "audited_unit": item["audited_unit"],
            "service_type": item["service_type"],
            "uf": item["uf"],
            "locality": item["locality"],
            "pdf_url": item["pdf_url"],
            "page_count": item["page_count"],
            "executive_summary": item.get("executive_summary", ""),
            "cnpj": item["cnpj"],
            "cnpj_formatted": format_cnpj(item["cnpj"]),
            "entity_name": item["entity_name"],
            "snippets": snippets,
            "matched_pages": matched_pages,
            "existing_label": existing["human_label"] if existing else None,
            "existing_notes": existing["notes"] if existing else "",
        }

    def _extract_pdf_evidence(self, item: dict[str, Any]) -> tuple[list[dict[str, Any]], list[int]]:
        """Extrai trechos reais das páginas do PDF onde o CNPJ ou o nome aparecem (100% cego)."""
        conn = connect_ro()
        try:
            report_id = item["report_id"]
            cnpj_digits = re.sub(r"\D", "", item["cnpj"])
            cnpj_fmt = format_cnpj(cnpj_digits)
            name = (item["entity_name"] or "").strip()
            anchor_quote = (item.get("_anchor_quote") or "").strip()

            pages = conn.execute(
                """
                SELECT page_number, page_text
                FROM report_pages
                WHERE report_id = ?
                ORDER BY page_number
                """,
                (report_id,),
            ).fetchall()

            sec_rows = conn.execute(
                """
                SELECT section_title, page_start, page_end
                FROM report_sections
                WHERE report_id = ?
                ORDER BY section_order
                """,
                (report_id,),
            ).fetchall()

            def _section_for_page(pnum: int) -> str:
                for sr in sec_rows:
                    ps = int(sr["page_start"] or 0)
                    pe = int(sr["page_end"] or ps)
                    if ps <= pnum <= pe and (sr["section_title"] or "").strip():
                        return str(sr["section_title"]).strip()
                return ""

            # Termos de busca no texto do PDF
            patterns: list[re.Pattern[str]] = []
            if cnpj_fmt:
                patterns.append(re.compile(re.escape(cnpj_fmt), re.IGNORECASE))
            if cnpj_digits:
                patterns.append(re.compile(re.escape(cnpj_digits), re.IGNORECASE))
                root_fmt = f"{cnpj_digits[:2]}.{cnpj_digits[2:5]}.{cnpj_digits[5:8]}"
                patterns.append(re.compile(re.escape(root_fmt), re.IGNORECASE))
            name_tokens = [w for w in re.split(r"\s+", name) if len(w) >= 4]
            name_short = " ".join(name_tokens[:3]) if len(name_tokens) >= 2 else (name if len(name) >= 5 else "")
            if name_short and len(name) <= 90:
                patterns.append(re.compile(re.escape(name_short), re.IGNORECASE))

            anchor_needle = anchor_quote[:60].strip() if len(anchor_quote) >= 25 else ""
            hl_terms = [t for t in (cnpj_fmt, cnpj_digits, name if len(name) <= 90 else "", name_short if len(name) <= 90 else "", anchor_quote[:70] if len(anchor_quote) >= 25 else "") if t]

            snippets: list[dict[str, Any]] = []
            matched_pages: list[int] = []
            seen_windows: set[tuple[int, int]] = set()

            for row in pages:
                pnum = int(row["page_number"])
                ptext = row["page_text"] or ""
                if not ptext.strip():
                    continue
                sec_title = _section_for_page(pnum)

                # Prioridade 1: se a citação literal existe na página, mostra a janela real do PDF ao redor dela
                if anchor_needle and anchor_needle.lower() in ptext.lower():
                    pos = ptext.lower().find(anchor_needle.lower())
                    start = max(0, pos - 500)
                    end = min(len(ptext), pos + len(anchor_quote) + 550)
                    key_win = (pnum, start // 300)
                    if key_win not in seen_windows:
                        seen_windows.add(key_win)
                        matched_pages.append(pnum)
                        snippets.append(
                            {
                                "page_number": pnum,
                                "section_title": sec_title,
                                "priority": 0,
                                "text": reflow_pdf_text(ptext[start:end]),
                                "highlight_terms": hl_terms,
                            }
                        )

                # Prioridade 2: todas as menções diretas de CNPJ ou nome na página
                for p_idx, pat in enumerate(patterns):
                    for m in pat.finditer(ptext):
                        start = max(0, m.start() - 480)
                        end = min(len(ptext), m.end() + 550)
                        key_win = (pnum, start // 400)
                        if key_win in seen_windows:
                            continue
                        seen_windows.add(key_win)
                        if pnum not in matched_pages:
                            matched_pages.append(pnum)
                        snippets.append(
                            {
                                "page_number": pnum,
                                "section_title": sec_title,
                                "priority": 1 + p_idx,
                                "text": reflow_pdf_text(ptext[start:end]),
                                "highlight_terms": hl_terms,
                            }
                        )
                        if len(snippets) >= 10:
                            break
                    if len(snippets) >= 10:
                        break

            # Fallback caso OCR/formatação tenha quebrado o CNPJ: usar snippets de report_entities
            if not snippets:
                ent_rows = conn.execute(
                    """
                    SELECT page_number, context_snippet
                    FROM report_entities
                    WHERE report_id = ? AND (normalized_value = ? OR raw_value LIKE ?)
                    LIMIT 5
                    """,
                    (report_id, cnpj_digits, f"%{cnpj_digits[:8]}%"),
                ).fetchall()
                for er in ent_rows:
                    pnum = int(er["page_number"] or 1)
                    if pnum not in matched_pages:
                        matched_pages.append(pnum)
                    if er["context_snippet"]:
                        snippets.append(
                            {
                                "page_number": pnum,
                                "section_title": _section_for_page(pnum),
                                "priority": 5,
                                "text": reflow_pdf_text(er["context_snippet"]),
                                "highlight_terms": hl_terms,
                            }
                        )

            if not snippets and anchor_quote:
                pnum = int(item.get("_v53_page") or 1)
                snippets.append(
                    {
                        "page_number": pnum,
                        "section_title": _section_for_page(pnum),
                        "priority": 6,
                        "text": reflow_pdf_text(anchor_quote),
                        "highlight_terms": hl_terms,
                    }
                )

            snippets.sort(key=lambda s: (s["priority"], s["page_number"]))
            matched_pages = sorted(set(matched_pages))
            return snippets[:8], matched_pages
        finally:
            conn.close()

    def get_page_text(self, report_id: int, page_number: int) -> dict[str, Any]:
        conn = connect_ro()
        try:
            row = conn.execute(
                "SELECT page_number, page_text FROM report_pages WHERE report_id = ? AND page_number = ?",
                (report_id, page_number),
            ).fetchone()
            tot = conn.execute(
                "SELECT MAX(page_number) FROM report_pages WHERE report_id = ?",
                (report_id,),
            ).fetchone()[0]
            return {
                "report_id": report_id,
                "page_number": page_number,
                "total_pages": int(tot or 0),
                "page_text": row["page_text"] if row else "(Página não encontrada no banco)",
            }
        finally:
            conn.close()

    def next_unlabeled(self, queue_id: str, include_skipped: bool = False) -> dict[str, Any] | None:
        q = self.queues.get(queue_id, [])
        for item in q:
            iid = item["item_id"]
            if iid in self.labels:
                continue
            if not include_skipped and iid in self.skips:
                continue
            return self.get_blind_item_payload(iid)
        if not include_skipped:
            for item in q:
                iid = item["item_id"]
                if iid not in self.labels:
                    return self.get_blind_item_payload(iid)
        return None

    def get_status(self) -> dict[str, Any]:
        q_stats = {}
        for qid, qlist in self.queues.items():
            labeled = [self.labels[it["item_id"]] for it in qlist if it["item_id"] in self.labels]
            skipped = sum(1 for it in qlist if it["item_id"] in self.skips and it["item_id"] not in self.labels)
            counts = {"ALVO": 0, "NAO_ALVO": 0, "INCONCLUSIVO": 0}
            times = []
            for lb in labeled:
                counts[lb["human_label"]] = counts.get(lb["human_label"], 0) + 1
                if lb.get("time_spent_ms", 0) > 0:
                    times.append(lb["time_spent_ms"])
            med_s = round(sorted(times)[len(times) // 2] / 1000.0, 1) if times else 0.0
            q_stats[qid] = {
                "total": len(qlist),
                "labeled": len(labeled),
                "skipped": skipped,
                "remaining": len(qlist) - len(labeled),
                "counts": counts,
                "median_seconds": med_s,
            }
        return {
            "session_id": self.session_id,
            "total_events": self.event_count,
            "last_event_sha256": self.last_sha256[:16],
            "queues": q_stats,
        }

    def get_history(self, limit: int = 200) -> list[dict[str, Any]]:
        """Retorna histórico em ordem reversa (mais recente primeiro), 100% cego."""
        entries = []
        for iid, lb in self.labels.items():
            item = self.item_index.get(iid)
            if not item:
                continue
            entries.append(
                {
                    "item_id": iid,
                    "queue_id": lb["queue_id"],
                    "report_id": item["report_id"],
                    "external_number": item["external_number"],
                    "published_year": item["published_year"],
                    "cnpj": format_cnpj(item["cnpj"]),
                    "entity_name": item["entity_name"],
                    "human_label": lb["human_label"],
                    "notes": lb["notes"],
                    "time_spent_ms": lb["time_spent_ms"],
                    "timestamp_local": lb["timestamp_local"],
                    "revision_count": lb.get("revision_count", 1),
                    "event_id": lb.get("event_id", 0),
                }
            )
        entries.sort(key=lambda x: x["event_id"], reverse=True)
        return entries[:limit]

    def compute_metrics(self, export_files: bool = False) -> dict[str, Any]:
        """Calcula Precisão, Revocação, Especificidade, F1, Acurácia e Kappa de Cohen vs. Padrão-Ouro Humano."""

        def _eval_binary(pairs: list[tuple[bool, bool]], seed: int = 42, n_boot: int = 2000) -> dict[str, Any]:
            n = len(pairs)
            if n == 0:
                return {"n": 0}
            tp = sum(1 for y, p in pairs if y and p)
            fp = sum(1 for y, p in pairs if (not y) and p)
            fn = sum(1 for y, p in pairs if y and (not p))
            tn = sum(1 for y, p in pairs if (not y) and (not p))
            prec = tp / (tp + fp) if (tp + fp) else 0.0
            rec = tp / (tp + fn) if (tp + fn) else 0.0
            spec = tn / (tn + fp) if (tn + fp) else 0.0
            acc = (tp + tn) / n
            f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) else 0.0
            pe = ((tp + fp) * (tp + fn) + (fn + tn) * (fp + tn)) / (n * n)
            kappa = (acc - pe) / (1.0 - pe) if (1.0 - pe) > 1e-12 else 0.0

            rng = random.Random(seed)
            b_f1, b_kappa, b_prec, b_rec = [], [], [], []
            for _ in range(n_boot):
                sample = [pairs[rng.randrange(n)] for _ in range(n)]
                btp = sum(1 for y, p in sample if y and p)
                bfp = sum(1 for y, p in sample if (not y) and p)
                bfn = sum(1 for y, p in sample if y and (not p))
                btn = sum(1 for y, p in sample if (not y) and (not p))
                bp = btp / (btp + bfp) if (btp + bfp) else 0.0
                br = btp / (btp + bfn) if (btp + bfn) else 0.0
                bf = (2 * bp * br / (bp + br)) if (bp + br) else 0.0
                ba = (btp + btn) / n
                bpe = ((btp + bfp) * (btp + bfn) + (bfn + btn) * (bfp + btn)) / (n * n)
                bk = (ba - bpe) / (1.0 - bpe) if (1.0 - bpe) > 1e-12 else 0.0
                b_prec.append(bp)
                b_rec.append(br)
                b_f1.append(bf)
                b_kappa.append(bk)

            def _ci(arr: list[float]) -> list[float]:
                s = sorted(arr)
                return [round(s[int(0.025 * len(s))], 4), round(s[int(0.975 * len(s))], 4)]

            return {
                "n": n,
                "human_positives": tp + fn,
                "human_negatives": tn + fp,
                "tp": tp,
                "fp": fp,
                "fn": fn,
                "tn": tn,
                "precision": round(prec, 4),
                "precision_ci95": _ci(b_prec),
                "recall": round(rec, 4),
                "recall_ci95": _ci(b_rec),
                "specificity": round(spec, 4),
                "f1": round(f1, 4),
                "f1_ci95": _ci(b_f1),
                "accuracy": round(acc, 4),
                "cohens_kappa": round(kappa, 4),
                "kappa_ci95": _ci(b_kappa),
            }

        def _summarize_subset(item_ids: list[str]) -> dict[str, Any]:
            total_rev = len(item_ids)
            inconc = 0
            decisive_ids = []
            for iid in item_ids:
                hl = self.labels[iid]["human_label"]
                if hl == "INCONCLUSIVO":
                    inconc += 1
                else:
                    decisive_ids.append(iid)

            lite_pairs = []
            top_pairs = []
            v53_pairs = []
            disagreements_lite = []

            for iid in decisive_ids:
                item = self.item_index[iid]
                hid = item["_hidden"]
                y_hum = self.labels[iid]["human_label"] == "ALVO"
                p_lite = bool(hid["lite_positive"])
                lite_pairs.append((y_hum, p_lite))
                if hid["top_positive"] is not None:
                    top_pairs.append((y_hum, bool(hid["top_positive"])))
                if hid["v53_role"] is not None:
                    v53_pairs.append((y_hum, bool(hid["v53_positive"])))
                if y_hum != p_lite:
                    disagreements_lite.append(
                        {
                            "item_id": iid,
                            "report_id": item["report_id"],
                            "external_number": item["external_number"],
                            "year": item["published_year"],
                            "cnpj": format_cnpj(item["cnpj"]),
                            "entity_name": item["entity_name"],
                            "human_label": self.labels[iid]["human_label"],
                            "lite_role": hid["lite_role"],
                            "lite_status": hid["lite_status"],
                            "notes": self.labels[iid]["notes"],
                        }
                    )

            return {
                "reviewed_total": total_rev,
                "decisive_total": len(decisive_ids),
                "inconclusive_count": inconc,
                "v2_2_lite_vs_human": _eval_binary(lite_pairs),
                "v2_2_top_vs_human": _eval_binary(top_pairs) if top_pairs else {"n": 0},
                "v5_3_deterministic_vs_human": _eval_binary(v53_pairs) if v53_pairs else {"n": 0},
                "disagreements_v2_2_lite": disagreements_lite[:50],
            }

        all_labeled_ids = [iid for iid in self.labels if iid in self.item_index]
        ml_ids = [iid for iid in all_labeled_ids if self.item_index[iid]["queue_id"] == "ml_658_pncp"]
        q1_ids = [iid for iid in all_labeled_ids if self.item_index[iid]["queue_id"] == "amostra_50"]
        q2_ids = [iid for iid in all_labeled_ids if self.item_index[iid]["queue_id"] == "expandida_2022_2026"]

        # Pureza específica dos 658 alvos PNCP por partição temporal (2022-2024 / 2025 / 2026)
        ml_658_purity: dict[str, Any] = {}
        for sp in ("2022_2024_treino", "2025_validacao", "2026_teste_cego"):
            sp_ids = [
                iid
                for iid in ml_ids
                if self.item_index[iid]["_hidden"].get("is_ml_658_target")
                and self.item_index[iid]["_hidden"]["split"] == sp
            ]
            dec = [iid for iid in sp_ids if self.labels[iid]["human_label"] != "INCONCLUSIVO"]
            conf = sum(1 for iid in dec if self.labels[iid]["human_label"] == "ALVO")
            ml_658_purity[sp] = {
                "reviewed": len(sp_ids),
                "decisive": len(dec),
                "confirmed_alvo": conf,
                "purity_pct": round(100.0 * conf / len(dec), 1) if dec else None,
            }

        by_split: dict[str, list[str]] = {}
        for iid in all_labeled_ids:
            sp = self.item_index[iid]["_hidden"]["split"]
            by_split.setdefault(sp, []).append(iid)

        times_s = [self.labels[iid]["time_spent_ms"] / 1000.0 for iid in all_labeled_ids if self.labels[iid].get("time_spent_ms", 0) > 0]
        timestamps = sorted(self.labels[iid]["timestamp_local"] for iid in all_labeled_ids if self.labels[iid].get("timestamp_local"))

        result = {
            "generated_at_utc": now_timestamps()[0],
            "audit_log_path": str(EVENTS_LOG),
            "audit_log_events": self.event_count,
            "audit_log_last_sha256": self.last_sha256,
            "audit_timing": {
                "first_label_local": timestamps[0] if timestamps else None,
                "last_label_local": timestamps[-1] if timestamps else None,
                "total_reading_minutes": round(sum(times_s) / 60.0, 2),
                "median_seconds_per_case": round(sorted(times_s)[len(times_s) // 2], 1) if times_s else 0.0,
            },
            "ml_658_pncp": _summarize_subset(ml_ids),
            "ml_658_purity_by_split": ml_658_purity,
            "all_reviewed": _summarize_subset(all_labeled_ids),
            "amostra_50_relatorios": _summarize_subset(q1_ids),
            "expandida_2022_2026": _summarize_subset(q2_ids),
            "by_temporal_split": {sp: _summarize_subset(ids) for sp, ids in sorted(by_split.items())},
        }

        if export_files:
            self.append_event({"action": "export_report", "reviewed_total": len(all_labeled_ids)})
            METRICS_JSON.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
            REPORT_MD.write_text(self._render_markdown_report(result), encoding="utf-8")

        return result

    def _render_markdown_report(self, m: dict[str, Any]) -> str:
        lines = [
            "# Relatório de Auditoria Humana Cega — Dataset CGU (TCC BR-ACC Audit)",
            "",
            f"- **Gerado em (UTC):** `{m['generated_at_utc']}`",
            f"- **Eventos no log auditável:** `{m['audit_log_events']}` (`SHA-256` final: `{m['audit_log_last_sha256'][:16]}...`)",
            f"- **Janela de revisão humana:** `{m['audit_timing']['first_label_local']}` até `{m['audit_timing']['last_label_local']}`",
            f"- **Tempo total de leitura:** `{m['audit_timing']['total_reading_minutes']} min` (mediana: `{m['audit_timing']['median_seconds_per_case']} s/caso`)",
            "",
        ]

        def _fmt_row(name: str, d: dict[str, Any]) -> str:
            if not d or d.get("n", 0) == 0:
                return f"| {name} | 0 | — | — | — | — | — |"
            return (
                f"| {name} | {d['n']} (VP={d['tp']}, FP={d['fp']}, FN={d['fn']}, VN={d['tn']}) | "
                f"{d['precision']*100:.1f}% | {d['recall']*100:.1f}% | {d['specificity']*100:.1f}% | "
                f"{d['f1']*100:.1f}% | {d['cohens_kappa']:.3f} |"
            )

        for label, key in [
            ("Prioridade 1 — Alvos do ML no PNCP (658 + 142 distratores cegos)", "ml_658_pncp"),
            ("Consolidado (Todas as revisões cegas)", "all_reviewed"),
            ("Amostra Estratificada (50 relatórios / 199 pares)", "amostra_50_relatorios"),
            ("Amostra Expandida Incremental (2022–2026)", "expandida_2022_2026"),
        ]:
            sec = m[key]
            lines.append(f"## {label}")
            lines.append(
                f"Revisados: **{sec['reviewed_total']}** | Decisivos (Alvo/Não-Alvo): **{sec['decisive_total']}** | Inconclusivos: **{sec['inconclusive_count']}**"
            )
            lines.append("")
            lines.append("| Extrator Avaliado vs. Humano | N (Matriz) | Precisão | Revocação | Especificidade | F1-Score | Cohen's κ |")
            lines.append("| :--- | :--- | :---: | :---: | :---: | :---: | :---: |")
            lines.append(_fmt_row("Determinístico (v5.3)", sec["v5_3_deterministic_vs_human"]))
            lines.append(_fmt_row("LLM Cascata Leve (v2.2 Flash-Lite)", sec["v2_2_lite_vs_human"]))
            lines.append(_fmt_row("LLM Referência Superior (v2.2-top Flash)", sec["v2_2_top_vs_human"]))
            lines.append("")

        return "\n".join(lines)


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="pt-BR">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>Auditoria Humana Cega — Dataset CGU (TCC)</title>
<style>
  :root {
    --bg: #0f172a; --panel: #1e293b; --panel-2: #0b1220; --border: #334155;
    --text: #f1f5f9; --muted: #94a3b8; --accent: #38bdf8;
    --red: #ef4444; --green: #22c55e; --amber: #f59e0b;
  }
  * { box-sizing: border-box; }
  body { margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif; background: var(--bg); color: var(--text); }
  header {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 12px;
    padding: 14px 20px; background: var(--panel-2); border-bottom: 1px solid var(--border); position: sticky; top: 0; z-index: 20;
  }
  .brand { font-weight: 700; font-size: 16px; display: flex; align-items: center; gap: 10px; }
  .badge { font-size: 11px; padding: 3px 8px; border-radius: 999px; background: #1d4ed8; color: #dbeafe; font-weight: 600; }
  .badge-blind { background: #7c2d12; color: #ffedd5; }
  .tabs { display: flex; gap: 8px; flex-wrap: wrap; }
  button {
    cursor: pointer; border: 1px solid var(--border); background: var(--panel); color: var(--text);
    padding: 8px 13px; border-radius: 8px; font-weight: 600; font-size: 13px; transition: 0.15s;
  }
  button:hover { border-color: var(--accent); }
  button.active { background: #0284c7; border-color: #38bdf8; color: #fff; }
  main { max-width: 1120px; margin: 18px auto; padding: 0 18px 40px; }
  .status-bar {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(170px, 1fr)); gap: 10px; margin-bottom: 16px;
  }
  .stat { background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 10px 14px; }
  .stat-label { font-size: 11px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.04em; }
  .stat-val { font-size: 20px; font-weight: 700; margin-top: 2px; }
  .progress-wrap { height: 7px; background: #0b1220; border-radius: 99px; overflow: hidden; margin-bottom: 16px; border: 1px solid var(--border); }
  .progress-fill { height: 100%; background: linear-gradient(90deg, #0284c7, #22c55e); transition: width 0.25s; }
  .card { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 18px; margin-bottom: 16px; }
  .meta-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 10px; margin-top: 12px; }
  .meta-item { background: var(--panel-2); padding: 9px 12px; border-radius: 8px; border: 1px solid #1f2937; }
  .meta-k { font-size: 11px; color: var(--muted); }
  .meta-v { font-size: 13px; font-weight: 600; margin-top: 2px; word-break: break-word; }
  .entity-box {
    display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 10px;
    padding: 12px 14px; background: #0c1930; border: 1px solid #1d4ed8; border-radius: 10px;
  }
  .entity-name { font-size: 18px; font-weight: 700; color: #fff; }
  .entity-cnpj { font-family: ui-monospace, SFMono-Regular, monospace; font-size: 14px; color: #7dd3fc; }
  .snippet {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 14px; margin-top: 10px;
    white-space: pre-wrap; font-size: 14px; line-height: 1.55; color: #e2e8f0; max-height: 360px; overflow-y: auto;
  }
  .snippet-hdr {
    display: flex; justify-content: space-between; align-items: center; margin-bottom: 8px;
    font-size: 12px; color: var(--accent); font-weight: 600;
  }
  mark { background: #fde047; color: #0f172a; padding: 0 3px; border-radius: 3px; font-weight: 700; }
  .actions {
    position: sticky; bottom: 10px; background: rgba(15, 23, 42, 0.96); backdrop-filter: blur(8px);
    border: 1px solid var(--border); border-radius: 12px; padding: 14px; box-shadow: 0 8px 30px rgba(0,0,0,0.45);
  }
  .btn-row { display: grid; grid-template-columns: 1fr 1fr 0.8fr; gap: 10px; margin-top: 10px; }
  .btn-alvo { background: #991b1b; border-color: #ef4444; color: #fff; padding: 13px; font-size: 14px; }
  .btn-alvo:hover { background: #b91c1c; }
  .btn-nao { background: #166534; border-color: #22c55e; color: #fff; padding: 13px; font-size: 14px; }
  .btn-nao:hover { background: #15803d; }
  .btn-inc { background: #92400e; border-color: #f59e0b; color: #fff; padding: 13px; font-size: 14px; }
  .btn-inc:hover { background: #b45309; }
  .sub-row { display: flex; gap: 10px; align-items: center; margin-top: 10px; flex-wrap: wrap; }
  input[type="text"] {
    flex: 1; min-width: 220px; padding: 9px 12px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--panel-2); color: var(--text); font-size: 13px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 13px; margin-top: 10px; }
  th, td { border-bottom: 1px solid var(--border); padding: 8px 10px; text-align: left; }
  th { color: var(--muted); font-size: 11px; text-transform: uppercase; }
  .pill { display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; }
  .pill-ALVO { background: #7f1d1d; color: #fecaca; }
  .pill-NAO_ALVO { background: #14532d; color: #bbf7d0; }
  .pill-INCONCLUSIVO { background: #78350f; color: #fde68a; }
  .modal-bg {
    position: fixed; inset: 0; background: rgba(0,0,0,0.72); display: none; align-items: center; justify-content: center; z-index: 50; padding: 20px;
  }
  .modal { background: var(--panel); border: 1px solid var(--border); border-radius: 12px; max-width: 960px; width: 100%; max-height: 88vh; display: flex; flex-direction: column; }
  .modal-hdr { padding: 14px 18px; border-bottom: 1px solid var(--border); display: flex; justify-content: space-between; align-items: center; gap: 10px; }
  .modal-body { padding: 16px 18px; overflow-y: auto; white-space: pre-wrap; font-size: 13.5px; line-height: 1.6; font-family: ui-monospace, SFMono-Regular, monospace; }
  .hint { font-size: 12px; color: var(--muted); }
  a { color: #38bdf8; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>Auditoria Humana Cega — CGU (TCC)</span>
    <span class="badge badge-blind">100% CEGO (sem rótulo LLM)</span>
  </div>
  <div class="tabs">
    <button id="tab-ml" class="active" onclick="switchQueue('ml_658_pncp')">Prioridade 1: ML PNCP (658 + 142 cegos)</button>
    <button id="tab-q1" onclick="switchQueue('amostra_50')">Fase 2: 50 Relatórios (199)</button>
    <button id="tab-q2" onclick="switchQueue('expandida_2022_2026')">Extra: 2022–2026 (+100/+100)</button>
    <button id="tab-hist" onclick="showView('history')">Histórico</button>
    <button id="tab-metrics" onclick="showView('metrics')">Métricas / Exportar</button>
  </div>
</header>

<main>
  <div class="status-bar" id="status-bar"></div>
  <div class="progress-wrap"><div class="progress-fill" id="progress-fill" style="width:0%"></div></div>

  <section id="view-review"></section>
  <section id="view-history" style="display:none"></section>
  <section id="view-metrics" style="display:none"></section>
</main>

<div class="modal-bg" id="page-modal">
  <div class="modal">
    <div class="modal-hdr">
      <strong id="modal-title">Página do Relatório</strong>
      <div style="display:flex; gap:8px;">
        <button onclick="shiftPage(-1)">← Página anterior</button>
        <button onclick="shiftPage(1)">Próxima página →</button>
        <button onclick="closeModal()">Fechar [Esc]</button>
      </div>
    </div>
    <div class="modal-body" id="modal-body"></div>
  </div>
</div>

<script>
let currentQueue = 'ml_658_pncp';
let currentView = 'review';
let currentItem = null;
let itemLoadedAt = Date.now();
let lastHistoryId = null;
let modalReportId = null;
let modalPageNum = 1;
let modalTotalPages = 1;

function escHtml(s) {
  return (s || '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;');
}

function highlightText(raw, terms) {
  let out = escHtml(raw || '');
  const uniq = [...new Set((terms || []).filter(t => t && t.length >= 4))].sort((a,b) => b.length - a.length);
  for (const term of uniq) {
    const safe = term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    try {
      out = out.replace(new RegExp(safe, 'gi'), m => `<mark>${m}</mark>`);
    } catch {}
  }
  return out;
}

async function fetchJson(url, opts) {
  const r = await fetch(url, opts);
  if (!r.ok) throw new Error(await r.text());
  return await r.json();
}

async function refreshStatus() {
  const st = await fetchJson('/api/status');
  const q = st.queues[currentQueue] || {total:0, labeled:0, remaining:0, skipped:0, median_seconds:0, counts:{}};
  const pct = q.total ? Math.round((q.labeled / q.total) * 1000) / 10 : 0;
  document.getElementById('progress-fill').style.width = `${pct}%`;
  const loteNum = Math.floor(q.labeled / 100) + 1;
  const loteIn = q.labeled % 100;
  document.getElementById('status-bar').innerHTML = `
    <div class="stat"><div class="stat-label">Progresso (Lote ${loteNum} de 100)</div><div class="stat-val">${q.labeled} / ${q.total} (${pct}%)</div><div class="hint">${loteIn}/100 no lote atual</div></div>
    <div class="stat"><div class="stat-label">Alvo / Não-Alvo / Inc.</div><div class="stat-val">${q.counts.ALVO||0} / ${q.counts.NAO_ALVO||0} / ${q.counts.INCONCLUSIVO||0}</div></div>
    <div class="stat"><div class="stat-label">Mediana por caso</div><div class="stat-val">${q.median_seconds} s</div></div>
    <div class="stat"><div class="stat-label">Log SHA-256</div><div class="stat-val" style="font-size:14px;font-family:monospace">${st.total_events} ev · ${st.last_event_sha256}</div></div>
  `;
}

async function switchQueue(qid) {
  currentQueue = qid;
  document.getElementById('tab-ml').classList.toggle('active', qid === 'ml_658_pncp');
  document.getElementById('tab-q1').classList.toggle('active', qid === 'amostra_50');
  document.getElementById('tab-q2').classList.toggle('active', qid === 'expandida_2022_2026');
  await showView('review');
}

async function showView(v) {
  currentView = v;
  document.getElementById('view-review').style.display = v === 'review' ? '' : 'none';
  document.getElementById('view-history').style.display = v === 'history' ? '' : 'none';
  document.getElementById('view-metrics').style.display = v === 'metrics' ? '' : 'none';
  document.getElementById('tab-hist').classList.toggle('active', v === 'history');
  document.getElementById('tab-metrics').classList.toggle('active', v === 'metrics');
  await refreshStatus();
  if (v === 'review') await loadNext();
  if (v === 'history') await loadHistory();
  if (v === 'metrics') await loadMetrics(false);
}

async function loadNext(itemId = null) {
  const url = itemId ? `/api/item?item_id=${encodeURIComponent(itemId)}` : `/api/next?queue_id=${encodeURIComponent(currentQueue)}`;
  const data = await fetchJson(url);
  currentItem = data.item;
  itemLoadedAt = Date.now();
  const box = document.getElementById('view-review');
  if (!currentItem) {
    box.innerHTML = `<div class="card"><h2>Fila concluída!</h2><p>Todos os itens desta fila foram auditados. Clique em <strong>Métricas / Exportar</strong> para ver o resultado e gerar o relatório do TCC.</p></div>`;
    return;
  }
  const it = currentItem;
  const snippetsHtml = (it.snippets || []).map((s, idx) => `
    <div class="snippet">
      <div class="snippet-hdr">
        <span>Trecho ${idx + 1} · Página ${s.page_number} de ${it.page_count || '?'}${s.section_title ? ` · Seção: <em>${escHtml(s.section_title)}</em>` : ''}</span>
        <button onclick="openPage(${it.report_id}, ${s.page_number})">Expandir página ${s.page_number}</button>
      </div>
      <div>${highlightText(s.text, s.highlight_terms)}</div>
    </div>
  `).join('') || `<div class="snippet">Nenhum trecho localizado automaticamente. Use os botões de página abaixo ou abra o PDF.</div>`;

  const pagesBtns = (it.matched_pages || []).slice(0, 12).map(p =>
    `<button onclick="openPage(${it.report_id}, ${p})">Pág. ${p}</button>`
  ).join(' ');

  const summaryHtml = it.executive_summary
    ? `<details style="margin-top:10px;background:var(--panel-2);padding:8px 12px;border-radius:8px;border:1px solid #1f2937;"><summary style="cursor:pointer;font-size:12px;color:var(--accent);font-weight:600;">Ver resumo executivo do relatório da CGU</summary><div style="margin-top:6px;font-size:13px;line-height:1.5;color:#cbd5e1;">${escHtml(it.executive_summary)}</div></details>`
    : '';

  const prevBanner = it.existing_label
    ? `<div style="margin-top:8px;padding:8px 12px;border-radius:8px;background:#1e3a5f;font-size:13px;">Revisando decisão anterior: <span class="pill pill-${it.existing_label}">${it.existing_label}</span> (alterar registra um novo evento <code>relabel</code> preservando o histórico).</div>`
    : '';

  box.innerHTML = `
    <div style="margin-bottom:12px;padding:10px 14px;border-radius:10px;background:#172554;border:1px solid #1d4ed8;font-size:13px;line-height:1.45;">
      <strong>Como validar (100% cego):</strong> Você <strong>NÃO precisa comparar com o LLM</strong> — o sistema compara suas respostas contra o LLM automaticamente na aba <em>Métricas</em>. Aqui, leia o trecho do relatório da CGU sobre este CNPJ e decida: <strong>[1] ALVO</strong> (a CGU apontou irregularidade/conluio nessa empresa) ou <strong>[0] NÃO-ALVO</strong> (empresa regular, cotação de preço, órgão público, número que não é CNPJ ou defesa acolhida).
    </div>
    <div class="card">
      <div class="entity-box">
        <div>
          <div class="entity-name">${escHtml(it.entity_name || '(Razão social não informada)')}</div>
          <div class="entity-cnpj">CNPJ: ${escHtml(it.cnpj_formatted)} · Item #${it.queue_pos} de ${it.queue_total}</div>
        </div>
        <div style="text-align:right">
          <div><strong>Relatório CGU nº ${escHtml(it.external_number)}</strong> (${it.published_year})</div>
          <div class="hint">${it.pdf_url ? `<a href="${escHtml(it.pdf_url)}" target="_blank">Abrir PDF oficial no e-Aud ↗</a>` : ''}</div>
        </div>
      </div>
      ${prevBanner}
      <div class="meta-grid">
        <div class="meta-item"><div class="meta-k">Título do Relatório</div><div class="meta-v">${escHtml(it.title)}</div></div>
        <div class="meta-item"><div class="meta-k">Unidade Auditada</div><div class="meta-v">${escHtml(it.audited_unit)}</div></div>
        <div class="meta-item"><div class="meta-k">Serviço / Localidade</div><div class="meta-v">${escHtml(it.service_type)} · ${escHtml(it.locality)} ${escHtml(it.uf)}</div></div>
      </div>
      ${summaryHtml}
      <div style="margin-top:12px;display:flex;flex-wrap:wrap;gap:6px;align-items:center;">
        <span class="hint">Páginas com menção:</span> ${pagesBtns || '<span class="hint">nenhuma automática</span>'}
        <button onclick="openPage(${it.report_id}, 1)">Abrir pág. 1</button>
      </div>
      ${snippetsHtml}
    </div>

    <div class="actions">
      <div class="hint">Pergunta objetiva: <strong>Com base no texto oficial da CGU acima, esta empresa foi apontada como alvo de irregularidade confirmada ou participante de conluio/cotação fraudada?</strong></div>
      <div class="btn-row">
        <button class="btn-alvo" onclick="submitLabel('ALVO')">[1] ALVO (Irregularidade / Conluio)</button>
        <button class="btn-nao" onclick="submitLabel('NAO_ALVO')">[0] NÃO-ALVO (Regular / Cotação / Órgão)</button>
        <button class="btn-inc" onclick="submitLabel('INCONCLUSIVO')">[2] INCONCLUSIVO</button>
      </div>
      <div class="sub-row">
        <input type="text" id="notes-input" placeholder="Observação opcional (ex.: citada apenas em pesquisa de preços)..." value="${escHtml(it.existing_notes || '')}" />
        <button onclick="skipItem()">[S] Pular</button>
        <button onclick="goBack()" ${lastHistoryId ? '' : 'disabled'}>[←] Voltar anterior</button>
      </div>
    </div>
  `;

  // Rola automaticamente cada caixa de trecho até o primeiro destaque amarelo (<mark>)
  setTimeout(() => {
    document.querySelectorAll('.snippet').forEach(el => {
      const mk = el.querySelector('mark');
      if (mk) {
        el.scrollTop = Math.max(0, mk.offsetTop - el.offsetTop - 90);
      }
    });
  }, 20);
}

async function submitLabel(label) {
  if (!currentItem) return;
  const elapsed = Date.now() - itemLoadedAt;
  const notes = (document.getElementById('notes-input')?.value || '').trim();
  lastHistoryId = currentItem.item_id;
  await fetchJson('/api/label', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({item_id: currentItem.item_id, human_label: label, notes, time_spent_ms: elapsed})
  });
  await refreshStatus();
  await loadNext();
}

async function skipItem() {
  if (!currentItem) return;
  const elapsed = Date.now() - itemLoadedAt;
  await fetchJson('/api/skip', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({item_id: currentItem.item_id, time_spent_ms: elapsed})
  });
  await refreshStatus();
  await loadNext();
}

async function goBack() {
  if (lastHistoryId) {
    await loadNext(lastHistoryId);
  }
}

async function openPage(reportId, pageNum) {
  modalReportId = reportId;
  modalPageNum = Math.max(1, pageNum);
  const data = await fetchJson(`/api/page?report_id=${reportId}&page_number=${modalPageNum}`);
  modalTotalPages = data.total_pages || modalPageNum;
  document.getElementById('modal-title').textContent = `Relatório #${reportId} — Página ${data.page_number} de ${modalTotalPages}`;
  const terms = currentItem ? [currentItem.cnpj_formatted, currentItem.cnpj, currentItem.entity_name] : [];
  document.getElementById('modal-body').innerHTML = highlightText(data.page_text, terms);
  document.getElementById('page-modal').style.display = 'flex';
}

function shiftPage(delta) {
  if (!modalReportId) return;
  const next = Math.max(1, Math.min(modalTotalPages, modalPageNum + delta));
  openPage(modalReportId, next);
}

function closeModal() {
  document.getElementById('page-modal').style.display = 'none';
}

async function loadHistory() {
  const data = await fetchJson('/api/history');
  const rows = (data.history || []).map(h => `
    <tr>
      <td style="font-family:monospace;font-size:12px">${escHtml(h.timestamp_local)}</td>
      <td>${escHtml(h.queue_id)}</td>
      <td>${escHtml(h.external_number)} (${h.published_year})</td>
      <td><strong>${escHtml(h.entity_name)}</strong><br><span class="hint">${escHtml(h.cnpj)}</span></td>
      <td><span class="pill pill-${h.human_label}">${h.human_label}</span></td>
      <td>${(h.time_spent_ms/1000).toFixed(1)}s</td>
      <td>${escHtml(h.notes || '—')}</td>
      <td><button onclick="reopenItem('${escHtml(h.item_id)}','${escHtml(h.queue_id)}')">Revisar</button></td>
    </tr>
  `).join('') || `<tr><td colspan="8" class="hint">Nenhum item auditado ainda.</td></tr>`;

  document.getElementById('view-history').innerHTML = `
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;">
        <h2 style="margin:0">Histórico de Auditoria Humana (ordem reversa)</h2>
        <span class="hint">Persistido automaticamente em <code>data/human_audit/human_audit_events.jsonl</code></span>
      </div>
      <table>
        <thead><tr><th>Data/Hora</th><th>Fila</th><th>Relatório</th><th>Empresa</th><th>Decisão</th><th>Tempo</th><th>Obs.</th><th>Ação</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
    </div>
  `;
}

async function reopenItem(itemId, qid) {
  currentQueue = qid;
  currentView = 'review';
  document.getElementById('view-review').style.display = '';
  document.getElementById('view-history').style.display = 'none';
  document.getElementById('view-metrics').style.display = 'none';
  document.getElementById('tab-hist').classList.remove('active');
  document.getElementById('tab-ml').classList.toggle('active', qid === 'ml_658_pncp');
  document.getElementById('tab-q1').classList.toggle('active', qid === 'amostra_50');
  document.getElementById('tab-q2').classList.toggle('active', qid === 'expandida_2022_2026');
  await refreshStatus();
  await loadNext(itemId);
}

function renderMetricsBlock(title, sec) {
  const row = (label, d) => {
    if (!d || !d.n) return `<tr><td>${label}</td><td colspan="6" class="hint">Sem casos decisivos nesta camada</td></tr>`;
    return `<tr>
      <td><strong>${label}</strong></td>
      <td>${d.n} <span class="hint">(VP=${d.tp}, FP=${d.fp}, FN=${d.fn}, VN=${d.tn})</span></td>
      <td>${(d.precision*100).toFixed(1)}% <span class="hint">[${(d.precision_ci95[0]*100).toFixed(1)}–${(d.precision_ci95[1]*100).toFixed(1)}]</span></td>
      <td>${(d.recall*100).toFixed(1)}% <span class="hint">[${(d.recall_ci95[0]*100).toFixed(1)}–${(d.recall_ci95[1]*100).toFixed(1)}]</span></td>
      <td>${(d.specificity*100).toFixed(1)}%</td>
      <td><strong>${(d.f1*100).toFixed(1)}%</strong></td>
      <td><strong>${d.cohens_kappa.toFixed(3)}</strong> <span class="hint">[${d.kappa_ci95[0].toFixed(2)}–${d.kappa_ci95[1].toFixed(2)}]</span></td>
    </tr>`;
  };
  return `
    <div class="card">
      <h3 style="margin-top:0">${title}</h3>
      <div class="hint">Revisados: <strong>${sec.reviewed_total}</strong> · Decisivos: <strong>${sec.decisive_total}</strong> · Inconclusivos: <strong>${sec.inconclusive_count}</strong></div>
      <table>
        <thead><tr><th>Extrator vs. Padrão-Ouro Humano</th><th>N / Matriz</th><th>Precisão (IC 95%)</th><th>Revocação (IC 95%)</th><th>Especif.</th><th>F1-Score</th><th>Cohen's κ (IC 95%)</th></tr></thead>
        <tbody>
          ${row('Determinístico (v5.3)', sec.v5_3_deterministic_vs_human)}
          ${row('LLM Cascata Leve (v2.2 Flash-Lite)', sec.v2_2_lite_vs_human)}
          ${row('LLM Referência Superior (v2.2-top Flash)', sec.v2_2_top_vs_human)}
        </tbody>
      </table>
    </div>
  `;
}

async function loadMetrics(doExport) {
  const m = await fetchJson(`/api/metrics?export=${doExport ? '1' : '0'}`);
  const msg = doExport ? `<div style="padding:10px 14px;background:#14532d;border-radius:8px;margin-bottom:12px;">Exportado com sucesso para <code>data/human_audit/human_audit_metrics_tcc.json</code> e <code>human_audit_report_tcc.md</code>!</div>` : '';
  const purityRows = Object.entries(m.ml_658_purity_by_split || {}).map(([sp, d]) => `
    <tr>
      <td><strong>${sp}</strong></td>
      <td>${d.reviewed}</td>
      <td>${d.decisive}</td>
      <td>${d.confirmed_alvo}</td>
      <td><strong>${d.purity_pct !== null ? d.purity_pct.toFixed(1) + '%' : '—'}</strong></td>
    </tr>
  `).join('');

  document.getElementById('view-metrics').innerHTML = `
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;gap:10px;flex-wrap:wrap;">
        <div>
          <h2 style="margin:0">Métricas da Auditoria Humana Cega</h2>
          <div class="hint">Tempo total: <strong>${m.audit_timing.total_reading_minutes} min</strong> · Mediana: <strong>${m.audit_timing.median_seconds_per_case} s/caso</strong> · Eventos: <strong>${m.audit_log_events}</strong></div>
        </div>
        <button class="active" onclick="loadMetrics(true)">Exportar JSON + Relatório Markdown para o TCC</button>
      </div>
    </div>
    ${msg}
    <div class="card">
      <h3 style="margin-top:0">Pureza Confirmada Manualmente dos 658 Alvos do ML (PNCP) por Partição</h3>
      <table>
        <thead><tr><th>Partição do ML</th><th>Auditados</th><th>Decisivos</th><th>Confirmados ALVO</th><th>Pureza Real (VP)</th></tr></thead>
        <tbody>${purityRows}</tbody>
      </table>
    </div>
    ${renderMetricsBlock('1. Prioridade 1 — Alvos do ML no PNCP (658 + 142 distratores cegos)', m.ml_658_pncp)}
    ${renderMetricsBlock('2. Fase 2 — Amostra Estratificada (50 Relatórios / 199 pares)', m.amostra_50_relatorios)}
    ${renderMetricsBlock('3. Consolidado Geral (Todas as revisões cegas)', m.all_reviewed)}
    ${renderMetricsBlock('4. Extra — Amostra Expandida (2022–2026)', m.expandida_2022_2026)}
  `;
}

document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape') { closeModal(); return; }
  if (currentView !== 'review' || document.getElementById('page-modal').style.display === 'flex') return;
  if (document.activeElement && document.activeElement.tagName === 'INPUT') return;
  if (e.key === '1') submitLabel('ALVO');
  else if (e.key === '0') submitLabel('NAO_ALVO');
  else if (e.key === '2') submitLabel('INCONCLUSIVO');
  else if (e.key.toLowerCase() === 's') skipItem();
  else if (e.key === 'ArrowLeft') goBack();
});

showView('review');
</script>
</body>
</html>
"""


def make_handler(store: AuditStore):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, obj: Any, status: int = 200) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, content: str) -> None:
            body = content.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path == "/":
                    self._send_html(HTML_PAGE)
                elif parsed.path == "/api/status":
                    self._send_json(store.get_status())
                elif parsed.path == "/api/next":
                    qid = qs.get("queue_id", ["amostra_50"])[0]
                    self._send_json({"item": store.next_unlabeled(qid)})
                elif parsed.path == "/api/item":
                    iid = qs.get("item_id", [""])[0]
                    if iid not in store.item_index:
                        self._send_json({"error": "item not found"}, 404)
                    else:
                        self._send_json({"item": store.get_blind_item_payload(iid)})
                elif parsed.path == "/api/page":
                    rid = int(qs.get("report_id", ["0"])[0])
                    pnum = int(qs.get("page_number", ["1"])[0])
                    store.append_event({"action": "expand_page", "report_id": rid, "page_number": pnum})
                    self._send_json(store.get_page_text(rid, pnum))
                elif parsed.path == "/api/history":
                    self._send_json({"history": store.get_history()})
                elif parsed.path == "/api/metrics":
                    do_export = qs.get("export", ["0"])[0] == "1"
                    self._send_json(store.compute_metrics(export_files=do_export))
                else:
                    self._send_json({"error": "not found"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 500)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                body = json.loads(raw.decode("utf-8"))
                if parsed.path == "/api/label":
                    ev = store.record_label(
                        item_id=str(body.get("item_id", "")),
                        human_label=str(body.get("human_label", "")),
                        notes=str(body.get("notes", "")),
                        time_spent_ms=int(body.get("time_spent_ms", 0) or 0),
                    )
                    self._send_json({"ok": True, "event": ev})
                elif parsed.path == "/api/skip":
                    ev = store.record_skip(
                        item_id=str(body.get("item_id", "")),
                        time_spent_ms=int(body.get("time_spent_ms", 0) or 0),
                    )
                    self._send_json({"ok": True, "event": ev})
                else:
                    self._send_json({"error": "not found"}, 404)
            except Exception as exc:
                self._send_json({"error": str(exc)}, 400)

    return Handler


def main() -> None:
    parser = argparse.ArgumentParser(description="Servidor local de Auditoria Humana Cega (CGU/TCC).")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--export-only", action="store_true", help="Apenas exporta métricas atuais e encerra.")
    args = parser.parse_args()

    if not DB_PATH.exists():
        print(f"Erro: banco não encontrado em {DB_PATH}", file=sys.stderr)
        sys.exit(1)

    store = AuditStore(DB_PATH)
    if args.export_only:
        res = store.compute_metrics(export_files=True)
        print(json.dumps(res["amostra_50_relatorios"], ensure_ascii=False, indent=2))
        print(f"\nExportado em:\n- {METRICS_JSON}\n- {REPORT_MD}")
        return

    store.append_event({"action": "session_start", "host": args.host, "port": args.port})
    st = store.get_status()
    print("=" * 68)
    print("  Auditoria Humana Cega — Dataset CGU (TCC BR-ACC Audit)")
    print("=" * 68)
    print(f"  URL local : http://{args.host}:{args.port}")
    print(f"  Priorid.1 : {st['queues']['ml_658_pncp']['labeled']} / {st['queues']['ml_658_pncp']['total']} (658 alvos PNCP do ML + 142 distratores cegos)")
    print(f"  Fase 2    : {st['queues']['amostra_50']['labeled']} / {st['queues']['amostra_50']['total']} (amostra estratificada 50 relatórios)")
    print(f"  Extra     : {st['queues']['expandida_2022_2026']['labeled']} / {st['queues']['expandida_2022_2026']['total']} (restante 2022–2026)")
    print(f"  Log JSONL : {EVENTS_LOG}")
    print("  Ctrl+C para encerrar (todo progresso já fica salvo a cada clique).")
    print("=" * 68)

    server = ThreadingHTTPServer((args.host, args.port), make_handler(store))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nServidor encerrado. Progresso salvo com segurança.")


if __name__ == "__main__":
    main()
