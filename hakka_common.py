#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Shared configuration helpers for the Hakka question-bank pipeline.

The build/upload scripts are direct descendants of the production Hakka scripts.
This module keeps dialect/level/category differences out of those scripts.
"""
from __future__ import annotations

import json
import os
import re
import math
from pathlib import Path
from typing import Dict, List, Any

ROOT = Path(__file__).resolve().parent
ACTIVE_PROFILE_FILE = ROOT / ".hakka_active_profile.json"

DIALECTS = {
    "hailu": {"zh": "海陸", "name": "海陸腔"},
    "sixian": {"zh": "四縣", "name": "四縣腔"},
}

LEVELS = {
    "basic": {"zh": "基礎級", "offset": 0},
    "elementary": {"zh": "初級", "offset": 18},
    "intermediate": {"zh": "中級", "offset": 36},
    "upper_intermediate": {"zh": "中高級", "offset": 54},
    "advanced": {"zh": "高級", "offset": 72},
}


def safe_text(value: Any) -> str:
    if value is None:
        return ""
    # Excel empty cells arrive from pandas as float NaN.  Do not confuse that
    # with the legitimate Hakka spelling string "nan" (e.g. 難).
    if not isinstance(value, str):
        try:
            if math.isnan(value):
                return ""
        except (TypeError, ValueError):
            pass
    return str(value).strip()


def active_profile_path() -> Path:
    env = os.environ.get("HAKKA_PROFILE_PATH", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return ACTIVE_PROFILE_FILE


def load_profile() -> Dict[str, Any]:
    path = active_profile_path()
    if not path.exists():
        # Safe fallback for importing modules before prepare is run.
        return {
            "dialect": "hailu",
            "dialect_name": DIALECTS["hailu"]["name"],
            "level": "basic",
            "level_name": LEVELS["basic"]["zh"],
            "categories": [],
            "category_map": {LEVELS["basic"]["zh"]: []},
            "lesson_map": {},
        }
    return json.loads(path.read_text(encoding="utf-8"))


def load_category_map() -> Dict[str, List[str]]:
    profile = load_profile()
    value = profile.get("category_map") or {}
    if isinstance(value, dict):
        return {
            safe_text(k): [safe_text(x) for x in v if safe_text(x)]
            for k, v in value.items()
            if safe_text(k) and isinstance(v, list)
        }
    return {}


def default_lesson_map() -> Dict[str, int]:
    profile = load_profile()
    result: Dict[str, int] = {}
    for key, value in (profile.get("lesson_map") or {}).items():
        try:
            result[safe_text(key)] = int(value)
        except (TypeError, ValueError):
            continue
    return result


def category_number(category: str) -> int:
    m = re.match(r"\s*(\d+)", safe_text(category))
    if not m:
        raise ValueError(f"分類沒有數字前綴，無法決定 lesson：{category!r}")
    n = int(m.group(1))
    if n < 1 or n > 18:
        raise ValueError(f"分類編號需為 1~18：{category!r}")
    return n


def lesson_number(level: str, category: str) -> int:
    if level not in LEVELS:
        raise ValueError(f"未知 level：{level!r}，可用：{', '.join(LEVELS)}")
    return int(LEVELS[level]["offset"]) + category_number(category)


def dialect_zh(dialect: str) -> str:
    if dialect not in DIALECTS:
        raise ValueError(f"未知 dialect：{dialect!r}，可用：{', '.join(DIALECTS)}")
    return DIALECTS[dialect]["zh"]


def dialect_name(dialect: str) -> str:
    if dialect not in DIALECTS:
        raise ValueError(f"未知 dialect：{dialect!r}")
    return DIALECTS[dialect]["name"]


def level_zh(level: str) -> str:
    if level not in LEVELS:
        raise ValueError(f"未知 level：{level!r}，可用：{', '.join(LEVELS)}")
    return LEVELS[level]["zh"]


def normalize_source_no(source_no: str, *, lex: bool = False) -> str:
    """Normalize official number for audio filenames.

    Examples (matching the official MP3 naming convention):
      18-52   -> 18-052
      1-4-1   -> 01-004-01
      lex=True with 1-4-2 -> 01-004
    """
    raw = safe_text(source_no)
    parts = [p.strip() for p in raw.split("-") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"編號格式錯誤：{source_no!r}")
    if not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"編號前兩段必須是數字：{source_no!r}")
    first = f"{int(parts[0]):02d}"
    second = f"{int(parts[1]):03d}"
    if lex:
        return f"{first}-{second}"
    rest = []
    for p in parts[2:]:
        # Official example-audio files use a two-digit example suffix (-01, -02...).
        rest.append(f"{int(p):02d}" if p.isdigit() else p)
    return "-".join([first, second, *rest])


def lex_source_no(source_no: str) -> str:
    parts = [p.strip() for p in safe_text(source_no).split("-") if p.strip()]
    if len(parts) < 2:
        raise ValueError(f"編號格式錯誤：{source_no!r}")
    return f"{int(parts[0])}-{int(parts[1])}"


def example_order(source_no: str) -> int:
    parts = [p.strip() for p in safe_text(source_no).split("-") if p.strip()]
    if len(parts) >= 3 and parts[-1].isdigit():
        return int(parts[-1])
    return 1


def audio_filename(dialect: str, level: str, source_no: str, kind: str) -> str:
    kind_map = {"word": "詞彙", "words": "詞彙", "sentence": "例句", "sentences": "例句"}
    if kind not in kind_map:
        raise ValueError(f"未知 audio kind：{kind}")
    normalized = normalize_source_no(source_no, lex=kind in {"word", "words"})
    return f"{dialect_zh(dialect)}-{level_zh(level)}-{kind_map[kind]}-{normalized}.mp3"


def firestore_lesson_path(bank_root: str, dialect: str, lesson_id: str) -> str:
    return f"{bank_root}/{dialect}/lessons/{lesson_id}"


def active_dialect() -> str:
    value = os.environ.get("HAKKA_DIALECT", "").strip()
    if value:
        return value
    return safe_text(load_profile().get("dialect")) or "hailu"


def active_level() -> str:
    value = os.environ.get("HAKKA_LEVEL", "").strip()
    if value:
        return value
    return safe_text(load_profile().get("level")) or "basic"


def lesson_doc_ref(db, bank_root: str, lesson_id: str):
    """Return Firestore DocumentReference for /{bank_root}/{dialect}/lessons/{lesson_id}."""
    dialect = active_dialect()
    return db.collection(bank_root).document(dialect).collection("lessons").document(lesson_id)


def bank_meta_ref(db, bank_root: str):
    """Return /{bank_root}/{dialect}/lessons/_meta/config/bank document."""
    return lesson_doc_ref(db, bank_root, "_meta").collection("config").document("bank")


def scoped_admin_collection(base: str) -> str:
    return f"{base}_hakka_{active_dialect()}"
