# -*- coding: utf-8 -*-
"""인증 커버리지와 정확도 리포트를 계산한다."""

import json
import os
import sqlite3

import data_catalog
import engine
import taxonomy

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
ACCURACY_PATH = os.path.join(BASE_DIR, "eval", "accuracy.json")


def _connect():
    con = sqlite3.connect(engine.DB_PATH, timeout=60)
    con.row_factory = sqlite3.Row
    return con


def _scheme_rows(con, today):
    try:
        rows = con.execute(
            "SELECT scheme, MAX(cert_type) AS cert_type, MAX(cert_end) AS cert_end, "
            "MAX(cancel_date) AS cancel_date "
            "FROM certifications WHERE is_current = 1 "
            "GROUP BY cert_key, scheme"
        ).fetchall()
    except sqlite3.OperationalError:
        rows = con.execute(
            "SELECT scheme, cert_type, cert_end, NULL AS cancel_date FROM certifications"
        ).fetchall()
    result = []
    for row in rows:
        end = (row["cert_end"] or "").strip()
        cancel = (row["cancel_date"] or "").strip()
        if cancel:
            status = "cancelled"
        elif not end:
            status = "unknown"
        elif end >= today:
            status = "valid"
        else:
            status = "expired"
        result.append({
            "scheme": row["scheme"],
            "cert_type": row["cert_type"] or "",
            "status": status,
        })
    return result


def _item_rows(rows, item):
    if not item.get("db_scheme"):
        return []
    matched = [row for row in rows if row["scheme"] == item["db_scheme"]]
    if item.get("cert_type"):
        matched = [
            row for row in matched
            if row["cert_type"] == item["cert_type"]
            or item["cert_type"] in row["cert_type"]
        ]
    return matched


def _status(item, rows):
    if not item.get("db_scheme"):
        return item["support"]
    matched = _item_rows(rows, item)
    if not matched:
        return taxonomy.SUPPORT_MISSING
    unknown = sum(1 for row in matched if row["status"] == "unknown")
    if item.get("id") == "epd-mra":
        return taxonomy.SUPPORT_PARTIAL
    if unknown * 1.0 / len(matched) > 0.005:
        return taxonomy.SUPPORT_PARTIAL
    return taxonomy.SUPPORT_FULL


def _enrich_item(item, rows):
    matched = _item_rows(rows, item)
    out = dict(item)
    out["db_count"] = len(matched)
    out["valid_count"] = sum(1 for row in matched if row["status"] == "valid")
    out["expired_count"] = sum(1 for row in matched if row["status"] == "expired")
    out["cancelled_count"] = sum(1 for row in matched if row["status"] == "cancelled")
    out["unknown_count"] = sum(1 for row in matched if row["status"] == "unknown")
    out["status"] = _status(item, rows)
    out["attributes"] = list(item["attributes"])
    return out


def _rate(part, total):
    if total == 0:
        return 0.0
    return round(part * 100.0 / total, 1)


def _summary(items):
    full = sum(1 for item in items if item["status"] == taxonomy.SUPPORT_FULL)
    partial = sum(1 for item in items if item["status"] == taxonomy.SUPPORT_PARTIAL)
    missing = sum(1 for item in items if item["status"] == taxonomy.SUPPORT_MISSING)
    out = sum(1 for item in items if item["status"] == taxonomy.SUPPORT_OUT)
    total = len(items)
    return {
        "total": total,
        "full": full,
        "partial": partial,
        "missing": missing,
        "out": out,
        "full_rate": _rate(full, total),
        "data_rate": _rate(full + partial, total),
    }


def certification_catalog(q="", scope="", attribute="", support=""):
    con = _connect()
    rows = _scheme_rows(con, engine.today())
    con.close()

    items = [_enrich_item(item, rows) for item in taxonomy.CERT_CATALOG]
    needle = (q or "").strip().upper()
    if needle:
        filtered = []
        for item in items:
            haystack = " ".join(
                [item["name"], item["organization"], item["basis"]] + item["aliases"]
            ).upper()
            if needle in haystack:
                filtered.append(item)
        items = filtered
    if scope:
        items = [item for item in items if item["scope"] == scope]
    if attribute:
        items = [item for item in items if attribute in item["attributes"]]
    if support:
        items = [item for item in items if item["status"] == support]
    return {
        "query": q or "",
        "filters": {
            "scopes": taxonomy.SCOPES,
            "attributes": taxonomy.ATTRIBUTES,
            "supports": [
                taxonomy.SUPPORT_FULL,
                taxonomy.SUPPORT_PARTIAL,
                taxonomy.SUPPORT_MISSING,
                taxonomy.SUPPORT_OUT,
            ],
        },
        "count": len(items),
        "items": items,
    }


def coverage():
    con = _connect()
    rows = _scheme_rows(con, engine.today())
    con.close()

    items = [_enrich_item(item, rows) for item in taxonomy.CERT_CATALOG]
    primary = [item for item in items if item["primary"]]
    by_scope = []
    for scope in taxonomy.SCOPES:
        scoped = [item for item in items if item["scope"] == scope]
        by_scope.append({
            "scope": scope,
            "summary": _summary(scoped),
            "items": scoped,
        })

    domestic = [item for item in items if item["scope"] != taxonomy.SCOPE_INTERNATIONAL]
    claims = []
    for name, meta in taxonomy.CLAIM_TAXONOMY.items():
        claims.append({
            "claim": name,
            "subcategory": meta["subcategory"],
            "attributes": meta["attributes"],
            "verification": meta["verification"],
            "schemes": meta["schemes"],
            "needed": meta["needed"],
        })

    return {
        "primary": {
            "label": "핵심 제품/자재 인증 5종",
            "summary": _summary(primary),
            "items": primary,
        },
        "by_scope": by_scope,
        "domestic": {
            "label": "국내 친환경 관련 인증",
            "summary": _summary(domestic),
        },
        "all": {
            "label": "분류한 인증 전체",
            "summary": _summary(items),
            "items": items,
        },
        "filters": {
            "scopes": taxonomy.SCOPES,
            "attributes": taxonomy.ATTRIBUTES,
            "supports": [
                taxonomy.SUPPORT_FULL,
                taxonomy.SUPPORT_PARTIAL,
                taxonomy.SUPPORT_MISSING,
                taxonomy.SUPPORT_OUT,
            ],
        },
        "claims": claims,
        "unable_reasons": taxonomy.UNABLE_REASONS,
        "data_types": data_catalog.catalog(),
    }


def accuracy():
    if not os.path.isfile(ACCURACY_PATH):
        return {
            "available": False,
            "message": "아직 정확도 평가를 실행하지 않았습니다. python evaluate.py 를 실행하세요.",
        }
    with open(ACCURACY_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    data["available"] = True
    return data
