"""Core sanctions-screening logic extracted from the original Streamlit app.

This module is UI-agnostic: it loads/merges the sanction databases, normalizes
and enriches the data, and exposes a `screen()` function returning plain Python
dicts that any transport layer (FastAPI, CLI, tests) can serialize.

The DataFrame is loaded once at module import and cached for the lifetime of the
serverless instance (re-used across warm invocations).
"""

from __future__ import annotations

import os
import re
import threading
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

import pandas as pd
import requests
from rapidfuzz import fuzz, process

# =========================
# 0) 编号类识别正则 (ID-token regexes)
# =========================
IMO_ONLY_RE = re.compile(r"^\d{7}$")
MMSI_ONLY_RE = re.compile(r"^\d{9}$")
IMO_TOKEN_RE = re.compile(r"\bIMO\D*([0-9]{7})\b", re.I)
MMSI_TOKEN_RE = re.compile(r"\bMMSI\D*([0-9]{9})\b", re.I)

# Remote fallbacks (mirror the original Streamlit app).
GLOBAL_CSV_URL = "https://raw.githubusercontent.com/benkiwsun/sanctions-screening-tool/main/global_sanctions_database.csv"
CHINA_CSV_URL = "https://raw.githubusercontent.com/benkiwsun/sanctions-screening-tool/main/china_mfa_sanctions_database.csv"

GLOBAL_CSV_NAME = "global_sanctions_database.csv"
CHINA_CSV_NAME = "china_mfa_sanctions_database.csv"
SYNC_TIME_NAME = "sync_time.txt"  # UTC time of the last successful fetch, written by the workflows

# Columns we always guarantee exist on the working DataFrame.
ENSURE_COLS = ["Aliases", "Programs", "Country", "Source_Agency", "Type", "Details", "IMO", "MMSI"]
NORM_COLS = ["Name", "Aliases", "Programs", "Country", "Source_Agency", "Type", "Details", "IMO", "MMSI"]
OUTPUT_COLS = ["Score", "Name", "Aliases", "IMO", "MMSI", "Source_Agency", "Programs", "Country", "Type", "Details"]

# Only these columns are needed at runtime. Reading a subset keeps the ~33 MB /
# 100k-row global database well within the serverless memory budget and speeds
# up the cold-start parse. Unlisted columns (Remarks, Addresses, UID, ...) are
# skipped.
USECOLS = {"Name", "Aliases", "Type", "Programs", "Country", "Details", "IMO", "MMSI", "Source_Agency"}

BEIJING_TZ = timezone(timedelta(hours=8))


# =========================
# helpers
# =========================
def _norm_series(s: pd.Series) -> pd.Series:
    return s.fillna("").astype(str).str.strip()


def _safe_upper(x: str) -> str:
    return (x or "").strip().upper()


def extract_imo(text: str) -> str:
    if not text:
        return ""
    m = IMO_TOKEN_RE.search(str(text))
    return m.group(1) if m else ""


def extract_mmsi(text: str) -> str:
    if not text:
        return ""
    m = MMSI_TOKEN_RE.search(str(text))
    return m.group(1) if m else ""


# =========================
# 名称匹配（忽略标点、空格、全角/半角差异）
# =========================
def _norm_name(text: str) -> str:
    """'Huawei  Technologies Co.,Ltd.' -> 'HUAWEI TECHNOLOGIES CO LTD'；分号是别名分隔符，予以保留"""
    text = unicodedata.normalize("NFKC", str(text)).upper().replace(";", " ; ")
    return " ".join(re.sub(r"[^\w;]|_", " ", text).split())

def _add_match_columns(df: pd.DataFrame) -> pd.DataFrame:
    df["__norm_text"] = [_norm_name(t) for t in df["__search_text"]]
    df["__compact_text"] = [t.replace(" ", "") for t in df["__norm_text"]]
    return df

def match_names(df: pd.DataFrame, q_up: str, threshold: int) -> pd.DataFrame:
    """包含匹配 + 模糊匹配，返回得分最高的 10 条"""
    q_norm = " ".join(_norm_name(q_up).replace(";", " ").split())
    q_key = q_norm.replace(" ", "")

    # 轨 1：包含匹配。原文包含，或忽略标点、空格后包含
    mask = df["__search_text"].astype(str).str.contains(re.escape(q_up), na=False).to_numpy(dtype=bool).copy()
    if q_key:
        pattern = " ?".join(map(re.escape, q_key))
        if re.search("[A-Z0-9]", q_key):  # 英文须对齐单词边界，避免跨单词拼出误命中
            pattern = r"(?<!\S)" + pattern + r"(?!\S)"
        pattern = re.compile(pattern)
        norm_texts = df["__norm_text"].tolist()
        for i, compact in enumerate(df["__compact_text"].tolist()):
            if not mask[i] and q_key in compact:
                mask[i] = q_norm in norm_texts[i] or pattern.search(norm_texts[i]) is not None

    scores = {}
    names, aliases = df["Name"].tolist(), df["Aliases"].tolist()
    for i in mask.nonzero()[0].tolist():
        full_names = [str(names[i])] + str(aliases[i]).split(";")
        exact = any(q_up == n.strip() or (q_key and q_key == _norm_name(n).replace(" ", "")) for n in full_names)
        scores[i] = 100.0 if exact else 99.0

    # 轨 2：模糊匹配。原文与去标点文本各算一次，取高分
    fuzzy = {}
    for query, column in ((q_up, "__search_text"), (q_norm, "__norm_text")):
        if query:
            for _, score, i in process.extract(query, df[column].astype(str).tolist(), scorer=fuzz.WRatio,
                                               limit=15, score_cutoff=threshold):
                if i not in scores:
                    fuzzy[i] = max(fuzzy.get(i, 0.0), round(score, 1))
    scores.update(fuzzy)

    top = sorted(scores, key=lambda i: -scores[i])[:10]
    if not top:
        return pd.DataFrame()
    result = df.iloc[top].drop(columns=["__norm_text", "__compact_text"]).copy()
    result["Score"] = [scores[i] for i in top]
    return result


def _candidate_paths(file_name: str) -> List[Path]:
    """Return likely on-disk locations for a bundled CSV.

    Vercel places `includeFiles` relative to the project root, but the function's
    CWD is not guaranteed, so we probe several sensible locations.
    """
    here = Path(__file__).resolve()
    roots = [
        Path.cwd(),
        here.parent,            # /api
        here.parent.parent,     # project root
        Path("/var/task"),      # Vercel lambda task root
        Path("/var/task/api"),
    ]
    seen: set[str] = set()
    out: List[Path] = []
    for r in roots:
        p = (r / file_name)
        key = str(p)
        if key not in seen:
            seen.add(key)
            out.append(p)
    return out


def _local_path(file_name: str) -> Optional[Path]:
    for p in _candidate_paths(file_name):
        if p.exists():
            return p
    return None


# =========================
# 1) Data loading (local file first, GitHub fallback)
# =========================
def _usecols(col: str) -> bool:
    return col in USECOLS


def _fetch_csv(file_name: str, url: str) -> pd.DataFrame:
    local = _local_path(file_name)
    if local is not None:
        try:
            return pd.read_csv(local, dtype=str, low_memory=False, usecols=_usecols)
        except Exception:
            pass
    try:
        resp = requests.get(url, timeout=60)
        resp.raise_for_status()
        head = resp.text[:200].lstrip().lower()
        if head.startswith("<!doctype html") or head.startswith("<html"):
            return pd.DataFrame()
        from io import BytesIO

        return pd.read_csv(BytesIO(resp.content), dtype=str, low_memory=False, usecols=_usecols)
    except Exception:
        return pd.DataFrame()


def _build_dataframe() -> pd.DataFrame:
    df_global = _fetch_csv(GLOBAL_CSV_NAME, GLOBAL_CSV_URL)
    df_china = _fetch_csv(CHINA_CSV_NAME, CHINA_CSV_URL)

    frames = [d for d in (df_global, df_china) if not d.empty]
    if not frames:
        return pd.DataFrame(columns=NORM_COLS + ["__search_text"])

    df = pd.concat(frames, ignore_index=True)

    # Ensure required columns exist.
    for c in ENSURE_COLS:
        if c not in df.columns:
            df[c] = ""

    # Normalize text columns.
    for c in NORM_COLS:
        df[c] = _norm_series(df[c])

    df["Name"] = df["Name"].str.upper()

    # Backfill IMO / MMSI from a combined text blob where missing.
    blob_for_id = (df["Name"] + " ; " + df["Aliases"] + " ; " + df["Details"]).astype(str)
    df.loc[df["IMO"].eq(""), "IMO"] = blob_for_id[df["IMO"].eq("")].apply(extract_imo)
    df.loc[df["MMSI"].eq(""), "MMSI"] = blob_for_id[df["MMSI"].eq("")].apply(extract_mmsi)

    df["__search_text"] = (
        df["Name"] + " ; " + df["Aliases"] + " ; " + df["Details"]
    ).astype(str).str.upper()

    return _add_match_columns(df)


_DF: Optional[pd.DataFrame] = None
_DF_LOCK = threading.Lock()


def get_dataframe() -> pd.DataFrame:
    """Lazily build & cache the merged DataFrame (thread-safe).

    Never raises: on any failure it returns (and caches) an empty DataFrame so
    the API degrades gracefully instead of returning HTTP 500.
    """
    global _DF
    if _DF is None:
        with _DF_LOCK:
            if _DF is None:
                try:
                    _DF = _build_dataframe()
                except Exception:
                    _DF = pd.DataFrame(columns=NORM_COLS + ["__search_text"])
    return _DF


@lru_cache(maxsize=1)
def get_source_counts() -> Dict[str, int]:
    df = get_dataframe()
    if df.empty or "Source_Agency" not in df.columns:
        return {}
    return {str(k): int(v) for k, v in df["Source_Agency"].value_counts().to_dict().items()}


def get_sync_time() -> str:
    """Beijing time of the last successful data fetch.

    Vercel resets bundled files' mtime to a fixed 2018 date, so the workflows
    record the time in SYNC_TIME_NAME; mtime is only the local-dev fallback.
    """
    stamp = _local_path(SYNC_TIME_NAME)
    try:
        if stamp is not None:
            utc = datetime.fromisoformat(stamp.read_text().strip().replace("Z", "+00:00"))
            return utc.astimezone(BEIJING_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    local = _local_path(GLOBAL_CSV_NAME)
    try:
        if local is not None:
            mtime = os.path.getmtime(local)
            return datetime.fromtimestamp(mtime, tz=BEIJING_TZ).strftime("%Y-%m-%d %H:%M")
    except Exception:
        pass
    return datetime.now(BEIJING_TZ).strftime("%Y-%m-%d %H:%M")


# =========================
# 2) Conclusion rating (shared with UI)
# =========================
def is_uflpa_only(results_df: pd.DataFrame) -> bool:
    """精确命中只来自 UFLPA 清单（后果是禁止输美，并非交易制裁）；其他名单只要有 90 分以上的命中就不算"""
    strong = results_df[results_df["Score"] >= 90]
    return not strong.empty and strong["Source_Agency"].astype(str).str.contains("UFLPA", regex=False).all()


def rate_conclusion(max_score: Optional[float], hit_count: int, uflpa_only: bool = False) -> Dict[str, str]:
    """Map the top score to a rating level + human-readable conclusion."""
    if max_score is None:
        return {
            "level": "clear",
            "conclusion": "系统结论：未命中，建议放行",
        }
    if max_score == 100 and uflpa_only:
        return {
            "level": "hit",
            "conclusion": "系统结论：命中涉疆法案（UFLPA）清单，禁止输美，请注意！",
        }
    if max_score == 100:
        return {
            "level": "hit",
            "conclusion": "系统结论：命中制裁，限制交易，请注意！",
        }
    if max_score >= 90:
        return {
            "level": "suspected",
            "conclusion": f"系统结论：发现 {hit_count} 条疑似命中，需要进一步排查",
        }
    if max_score >= 80:
        return {
            "level": "low",
            "conclusion": f"系统结论：发现 {hit_count} 条低度相关，请进一步检查",
        }
    return {
        "level": "below_threshold",
        "conclusion": "系统结论：未发现疑似命中，相似度均低于设定阈值。建议放行交易。",
    }


# =========================
# 3) Screening engine (3-stage match)
# =========================
def _rows_to_records(results_df: pd.DataFrame) -> List[Dict[str, Any]]:
    cols = [c for c in OUTPUT_COLS if c in results_df.columns]
    records: List[Dict[str, Any]] = []
    for _, row in results_df[cols].iterrows():
        rec: Dict[str, Any] = {}
        for c in cols:
            val = row.get(c, "")
            if c == "Score":
                rec[c] = float(val)
            else:
                sval = "" if val is None else str(val)
                rec[c] = "" if sval.lower() in ("nan", "none") else sval
        records.append(rec)
    return records


def screen(query: str, threshold: int = 90) -> Dict[str, Any]:
    """Run the 3-stage screening and return a JSON-serializable result."""
    df = get_dataframe()
    total_records = int(len(df))
    source_counts = get_source_counts()
    sync_time = get_sync_time()

    base: Dict[str, Any] = {
        "query": query,
        "threshold": threshold,
        "total_records": total_records,
        "source_counts": source_counts,
        "sync_time": sync_time,
    }

    if df.empty:
        return {
            **base,
            "level": "error",
            "conclusion": "数据库为空：请先确认已生成并提供数据库文件。",
            "max_score": None,
            "hit_count": 0,
            "results": [],
        }

    q = (query or "").strip()
    if not q:
        return {
            **base,
            "level": "empty_query",
            "conclusion": "请输入筛查关键词。",
            "max_score": None,
            "hit_count": 0,
            "results": [],
        }

    q_up = _safe_upper(q)
    results_df = pd.DataFrame()

    # ----- Engine 1: strong logical match (pure numeric IMO/MMSI & exact) -----
    if IMO_ONLY_RE.match(q) and "IMO" in df.columns:
        hit = df[_norm_series(df["IMO"]) == q]
        if not hit.empty:
            results_df = hit.copy()
            results_df["Score"] = 100.0

    if results_df.empty and MMSI_ONLY_RE.match(q) and "MMSI" in df.columns:
        hit = df[_norm_series(df["MMSI"]) == q]
        if not hit.empty:
            results_df = hit.copy()
            results_df["Score"] = 100.0

    if results_df.empty:
        imo = extract_imo(q)
        if imo and "IMO" in df.columns:
            hit = df[_norm_series(df["IMO"]) == imo]
            if not hit.empty:
                results_df = hit.copy()
                results_df["Score"] = 100.0

    # ----- Engine 2: name "contains + fuzzy" dual track -----
    if results_df.empty:
        results_df = match_names(df, q_up, threshold)

    # ----- Result assembly -----
    if results_df.empty:
        rating = rate_conclusion(None, 0)
        return {
            **base,
            "level": rating["level"],
            "conclusion": rating["conclusion"],
            "max_score": None,
            "hit_count": 0,
            "results": [],
        }

    # Cap displayed rows to 10 (matches original UI).
    results_df = results_df.head(10)
    max_score = float(results_df["Score"].max())
    hit_count = int(len(results_df))
    rating = rate_conclusion(max_score, hit_count, is_uflpa_only(results_df))

    return {
        **base,
        "level": rating["level"],
        "conclusion": rating["conclusion"],
        "max_score": max_score,
        "hit_count": hit_count,
        "results": _rows_to_records(results_df),
    }
