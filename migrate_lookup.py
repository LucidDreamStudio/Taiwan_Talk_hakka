# -*- coding: utf-8 -*-
"""
migrate_lookup.py

目的：
- 只讀新版 Theme Bank：
    hakka_lesson/{dialect}/lessons/{lesson_id}/theme_bank_v2/{doc_id}
- 只在既有題目文件新增／更新 lookup_v2
- 絕不讀取、清除或修改舊版 theme_bank
- 絕不覆蓋或刪除舊版 lookup_v1
- 查字切分 100% 以 theme_bank_v2 現有切分為準
- 不重新切字、不猜切字
- lex_id 空白的 token 仍保留，但 can_lookup=false
- 預設 dry-run，只產生報表
- 指定 lesson 才處理

Firestore 寫入位置：
  hakka_lesson/{dialect}/lessons/{lesson_id}/{題型 collection}/{題目 doc_id}.lookup_v2

預設處理 collection：
  speak
  audio_fill_choice
  mcq
  typein
  listen_choice
  quad_pack
  wordtile

預設跳過：
  speakMCQ

使用範例：

# dry-run lesson15
python migrate_lookup.py --lessons lesson15

# dry-run lesson1~lesson105
python migrate_lookup.py --lesson-start 1 --lesson-end 105

# 寫入 PASS
python migrate_lookup.py --lessons lesson15 --write

# 寫入 PASS + 安全 WARN（包含人工設為空白 lex_id 的 token）
python migrate_lookup.py --lessons lesson15 --write --write-warn

# 覆蓋已存在的 lookup_v2；不影響 lookup_v1
python migrate_lookup.py \
  --lessons lesson15 \
  --write \
  --write-warn \
  --overwrite-lookup
"""


import argparse
import csv
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import firebase_admin
from firebase_admin import credentials, firestore
from hakka_common import lesson_doc_ref, firestore_lesson_path, active_dialect


SERVICE_ACCOUNT_JSON = "taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json"
ROOT_COLLECTION = "hakka_lesson"

DEFAULT_TARGET_COLLECTIONS = [
    "speak",
    "audio_fill_choice",
    "mcq",
    "typein",
    "listen_choice",
    "quad_pack",
    "wordtile",
]

DEFAULT_SKIP_COLLECTIONS = [
    "speakMCQ",
]

DEFAULT_THEME_COLLECTIONS = ["theme_bank"]

NEW_THEME_COLLECTION = "theme_bank"
NEW_LOOKUP_FIELD = "lookup"
OLD_THEME_COLLECTION = "theme_bank_v1"
OLD_LOOKUP_FIELD = "lookup_v1"


# =========================
# Firebase
# =========================

def ensure_client(sa_path: str):
    if not firebase_admin._apps:
        cred = credentials.Certificate(sa_path)
        firebase_admin.initialize_app(cred)
    return firestore.client()


# =========================
# Normalize / Helpers
# =========================

_PUNCT_RE = re.compile(
    r"[，。！？、,.!?;；:：\s　「」『』（）()【】\[\]《》〈〉\-—_]+"
)


def clean_str(v: Any) -> str:
    if v is None:
        return ""
    return str(v).strip()


def norm_text(s: Any) -> str:
    """
    句子比對用：
    - 去空白
    - 去常見標點
    - lowercase
    - 不做語意轉換
    """
    if s is None:
        return ""
    x = str(s).strip()
    x = _PUNCT_RE.sub("", x)
    return x.lower()


def as_list(v: Any) -> List[Any]:
    if isinstance(v, list):
        return v

    if isinstance(v, str):
        text = v.strip()
        if not text:
            return []

        try:
            parsed = json.loads(text)
            if isinstance(parsed, list):
                return parsed
        except Exception:
            return []

    return []


def join_tokens(tokens: List[Any]) -> str:
    return "".join(clean_str(x) for x in tokens if clean_str(x))


def get_nested(d: Dict[str, Any], *path: str) -> Any:
    cur: Any = d

    for p in path:
        if not isinstance(cur, dict):
            return None
        cur = cur.get(p)

    return cur


def theme_pack_signature(pack: Dict[str, Any]) -> str:
    arr = []

    for t in pack.get("tokens") or []:
        arr.append({
            "hanji": clean_str(t.get("hanji")),
            "hakka": clean_str(t.get("hakka")),
            "lex_id": clean_str(t.get("lex_id")),
            "audio": clean_str(t.get("audio")),
        })

    return json.dumps(arr, ensure_ascii=False, sort_keys=True)


def is_safe_warn_code(code: str) -> bool:
    """
    允許寫入的 WARN：
    - 切分已經完全對上 theme_bank_v2
    - 只是部分 token 沒 lex_id，所以該 token can_lookup=false
    - 或 quad 部分 item 找不到，但已成功建立部分 token；這個預設不建議寫，故不列安全
    """
    if not code:
        return False

    codes = set(x.strip() for x in str(code).split("|") if x.strip())

    safe_codes = {
        "SOME_TOKENS_NO_LEX_ID",
    }

    return bool(codes) and codes.issubset(safe_codes)


# =========================
# ThemeBank index
# =========================

def extract_theme_tokens(
    doc_id: str,
    data: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """
    從 theme_bank / theme_bank_v2 文件抽出標準切分。

    支援常見結構：
      content.sentence_text_hanji
      content.sentence_text_hakka
      content.token_hanji
      content.target_tokens
      content.token_lex_ids
      content.token_audio

    也支援舊結構：
      token_hanji
      target_tokens
      token_lex_ids
      token_audio
    """
    content = data.get("content") or {}
    example = data.get("example") or {}

    hanji_text = (
        clean_str(content.get("sentence_text_hanji"))
        or clean_str(content.get("text_hanji"))
        or clean_str(data.get("sentence_text_hanji"))
        or clean_str(data.get("hanji"))
        or clean_str(example.get("hanji"))
    )

    hakka_text = (
        clean_str(content.get("sentence_text_hakka"))
        or clean_str(content.get("text_hakka"))
        or clean_str(data.get("sentence_text_hakka"))
        or clean_str(data.get("hakka"))
        or clean_str(example.get("hakka"))
    )

    token_hanji = (
        as_list(content.get("token_hanji"))
        or as_list(data.get("token_hanji"))
    )

    target_tokens = (
        as_list(content.get("target_tokens"))
        or as_list(data.get("target_tokens"))
    )

    token_lex_ids = (
        as_list(content.get("token_lex_ids"))
        or as_list(data.get("token_lex_ids"))
    )

    token_audio = (
        as_list(content.get("token_audio"))
        or as_list(content.get("token_audio_filenames"))
        or as_list(content.get("token_audio_names"))
        or as_list(data.get("token_audio"))
        or as_list(data.get("token_audio_filenames"))
    )

    if not token_hanji and not target_tokens:
        return None

    if not token_lex_ids:
        return None

    # 嚴格要求這三個長度一致
    if not (len(token_hanji) == len(target_tokens) == len(token_lex_ids)):
        return {
            "valid": False,
            "doc_id": doc_id,
            "reason": "THEME_ARRAY_LENGTH_MISMATCH",
            "hanji_text": hanji_text,
            "hakka_text": hakka_text,
            "token_hanji": token_hanji,
            "target_tokens": target_tokens,
            "token_lex_ids": token_lex_ids,
            "token_audio": token_audio,
        }

    tokens = []

    for i in range(len(token_hanji)):
        hanji = clean_str(token_hanji[i])
        hakka = clean_str(target_tokens[i])
        lex_id = clean_str(token_lex_ids[i])
        audio = clean_str(token_audio[i]) if i < len(token_audio) else ""

        tokens.append({
            "id_suffix": str(i),
            "hanji": hanji,
            "hakka": hakka,
            "lex_id": lex_id,
            "audio": audio,
        })

    return {
        "valid": True,
        "doc_id": doc_id,
        "hanji_text": hanji_text,
        "hakka_text": hakka_text,
        "hanji_norm": norm_text(hanji_text),
        "hakka_norm": norm_text(hakka_text),
        "hanji_join_norm": norm_text(join_tokens(token_hanji)),
        "hakka_join_norm": norm_text(join_tokens(target_tokens)),
        "tokens": tokens,
    }


def add_theme_index_key(
    index: Dict[str, Dict[str, Any]],
    issues: List[Dict[str, Any]],
    key: str,
    pack: Dict[str, Any],
    lesson_id: str,
    theme_collection: str,
    doc_id: str,
    text_value: str,
    text_type: str,
) -> None:
    """
    duplicate 規則：
    - 同一句重複，但 token pack 完全一樣 → 允許
    - 同一句重複，但 token pack 不一樣 → 標記 ambiguous，不准自動 match
    """
    existing = index.get(key)

    if not existing:
        index[key] = pack
        return

    if existing.get("ambiguous") is True:
        existing_paths = existing.setdefault("ambiguous_paths", [])
        existing_paths.append(pack.get("theme_path", ""))
        return

    if theme_pack_signature(existing) == theme_pack_signature(pack):
        # 完全一樣，不算錯
        return

    issues.append({
        "lesson_id": lesson_id,
        "theme_collection": theme_collection,
        "doc_id": doc_id,
        "status": "FAIL",
        "code": f"THEME_DUPLICATE_{text_type.upper()}_WITH_DIFFERENT_TOKENS",
        "message": "theme_bank_v2 有重複文字，但切分或 lex_id 不同，不能自動判定唯一切分；此文字已標記 ambiguous，不會自動寫入 lookup_v2",
        "text": text_value,
        "existing_theme_path": existing.get("theme_path", ""),
        "current_theme_path": pack.get("theme_path", ""),
    })

    index[key] = {
        "ambiguous": True,
        "text": text_value,
        "text_type": text_type,
        "reason": f"THEME_DUPLICATE_{text_type.upper()}_WITH_DIFFERENT_TOKENS",
        "ambiguous_paths": [
            existing.get("theme_path", ""),
            pack.get("theme_path", ""),
        ],
    }


def build_theme_index(
    db,
    lesson_id: str,
    theme_collections: List[str],
) -> Tuple[Dict[str, Dict[str, Any]], List[Dict[str, Any]]]:
    """
    回傳：
      index: normalized sentence/token text -> theme token pack
      issues: theme 自身資料問題
    """
    index: Dict[str, Dict[str, Any]] = {}
    issues: List[Dict[str, Any]] = []

    found_any_collection = False

    for col in theme_collections:
        col_ref = lesson_doc_ref(db, ROOT_COLLECTION, lesson_id).collection(col)
        docs = list(col_ref.stream())

        if not docs:
            continue

        found_any_collection = True

        for snap in docs:
            data = snap.to_dict() or {}
            pack = extract_theme_tokens(snap.id, data)

            if pack is None:
                issues.append({
                    "lesson_id": lesson_id,
                    "theme_collection": col,
                    "doc_id": snap.id,
                    "status": "SKIP",
                    "code": "THEME_NO_TOKEN_DATA",
                    "message": "theme doc 沒有可用 token_hanji / target_tokens / token_lex_ids",
                })
                continue

            if not pack.get("valid"):
                issues.append({
                    "lesson_id": lesson_id,
                    "theme_collection": col,
                    "doc_id": snap.id,
                    "status": "FAIL",
                    "code": pack.get("reason", "THEME_INVALID"),
                    "message": "theme doc token 陣列長度不一致",
                    "hanji_text": pack.get("hanji_text", ""),
                    "hakka_text": pack.get("hakka_text", ""),
                    "token_hanji_len": len(pack.get("token_hanji") or []),
                    "target_tokens_len": len(pack.get("target_tokens") or []),
                    "token_lex_ids_len": len(pack.get("token_lex_ids") or []),
                })
                continue

            # theme 自己也要確認 token 串起來能覆蓋句子。
            # 注意：這裡不檢查 lex_id 是否為空，因為無 lex_id token 仍可顯示但不可點。
            if pack["hanji_text"] and pack["hanji_norm"] != pack["hanji_join_norm"]:
                issues.append({
                    "lesson_id": lesson_id,
                    "theme_collection": col,
                    "doc_id": snap.id,
                    "status": "FAIL",
                    "code": "THEME_HANJI_TOKEN_COVERAGE_MISMATCH",
                    "message": "theme doc 的 token_hanji 串起來無法覆蓋 sentence_text_hanji",
                    "hanji_text": pack["hanji_text"],
                    "token_joined": join_tokens([t["hanji"] for t in pack["tokens"]]),
                })
                continue

            if pack["hakka_text"] and pack["hakka_norm"] != pack["hakka_join_norm"]:
                issues.append({
                    "lesson_id": lesson_id,
                    "theme_collection": col,
                    "doc_id": snap.id,
                    "status": "FAIL",
                    "code": "THEME_HAKKA_TOKEN_COVERAGE_MISMATCH",
                    "message": "theme doc 的 target_tokens 串起來無法覆蓋 sentence_text_hakka",
                    "hakka_text": pack["hakka_text"],
                    "token_joined": join_tokens([t["hakka"] for t in pack["tokens"]]),
                })
                continue

            pack["theme_collection"] = col
            pack["theme_path"] = snap.reference.path

            # 句子 key
            if pack["hanji_norm"]:
                add_theme_index_key(
                    index=index,
                    issues=issues,
                    key=f"hanji::{pack['hanji_norm']}",
                    pack=pack,
                    lesson_id=lesson_id,
                    theme_collection=col,
                    doc_id=snap.id,
                    text_value=pack["hanji_text"],
                    text_type="hanji",
                )

            if pack["hakka_norm"]:
                add_theme_index_key(
                    index=index,
                    issues=issues,
                    key=f"hakka::{pack['hakka_norm']}",
                    pack=pack,
                    lesson_id=lesson_id,
                    theme_collection=col,
                    doc_id=snap.id,
                    text_value=pack["hakka_text"],
                    text_type="hakka",
                )

    if not found_any_collection:
        issues.append({
            "lesson_id": lesson_id,
            "theme_collection": ",".join(theme_collections),
            "doc_id": "",
            "status": "FAIL",
            "code": "NO_THEME_COLLECTION_FOUND",
            "message": "指定 lesson 找不到 theme_bank/theme_bank_v2 collection",
        })

    return index, issues


# =========================
# Question text extraction
# =========================

def candidate_text_zones(
    collection: str,
    data: Dict[str, Any],
) -> List[Dict[str, str]]:
    """
    只抓「題目區會顯示的客語文字」候選。
    華語不產生 lookup。
    """
    zones: List[Dict[str, str]] = []

    content_h = clean_str(get_nested(data, "content", "sentence_text_hanji"))
    content_t = clean_str(get_nested(data, "content", "sentence_text_hakka"))

    example_h = clean_str(get_nested(data, "example", "hanji"))
    example_t = clean_str(get_nested(data, "example", "hakka"))

    data_prompt_h = clean_str(get_nested(data, "data", "prompt_hanji"))
    data_prompt_t = clean_str(get_nested(data, "data", "prompt_hakka"))

    # typein 有 prompt mask，但 mask 是挖空，不適合拿來做完整查字。
    # 所以仍然優先使用 content / example 的完整句子。
    if content_h:
        zones.append({
            "key": "prompt_hanji",
            "display": "hanji",
            "text": content_h,
            "source_field": "content.sentence_text_hanji",
        })

    if content_t:
        zones.append({
            "key": "prompt_hakka",
            "display": "hakka",
            "text": content_t,
            "source_field": "content.sentence_text_hakka",
        })

    if not content_h and example_h:
        zones.append({
            "key": "prompt_hanji",
            "display": "hanji",
            "text": example_h,
            "source_field": "example.hanji",
        })

    if not content_t and example_t:
        zones.append({
            "key": "prompt_hakka",
            "display": "hakka",
            "text": example_t,
            "source_field": "example.hakka",
        })

    if not content_h and not example_h and data_prompt_h:
        zones.append({
            "key": "prompt_hanji",
            "display": "hanji",
            "text": data_prompt_h,
            "source_field": "data.prompt_hanji",
        })

    if not content_t and not example_t and data_prompt_t:
        zones.append({
            "key": "prompt_hakka",
            "display": "hakka",
            "text": data_prompt_t,
            "source_field": "data.prompt_hakka",
        })

    # 去重
    seen = set()
    out = []

    for z in zones:
        sig = (z["key"], z["display"], norm_text(z["text"]))
        if sig in seen:
            continue
        seen.add(sig)
        out.append(z)

    return out


def has_mandarin_text(data: Dict[str, Any]) -> bool:
    candidates = [
        get_nested(data, "data", "prompt_mandarin"),
        get_nested(data, "example", "mandarin"),
        get_nested(data, "content", "text_mandarin"),
        get_nested(data, "content", "sentence_text_mandarin"),
    ]

    return any(clean_str(x) for x in candidates)


# =========================
# lookup_v2 builders
# =========================

def make_zone_from_theme(
    question_doc_id: str,
    zone: Dict[str, str],
    theme_pack: Dict[str, Any],
) -> Dict[str, Any]:
    """
    注意：
    - 無 lex_id 的 token 仍保留
    - can_lookup = false
    - 前端不要畫底線、不要點擊
    """
    display = zone["display"]

    tokens = []
    missing_lex_indexes = []

    for i, t in enumerate(theme_pack["tokens"]):
        lex_id = clean_str(t.get("lex_id"))
        audio = clean_str(t.get("audio"))
        hanji = clean_str(t.get("hanji"))
        hakka = clean_str(t.get("hakka"))

        token_text = hanji if display == "hanji" else hakka
        can_lookup = bool(lex_id)

        if not can_lookup:
            missing_lex_indexes.append(i)

        tokens.append({
            "id": f"{question_doc_id}_{zone['key']}_{i}",
            "text": token_text,
            "hanji": hanji,
            "hakka": hakka,
            "lex_id": lex_id,
            "audio": audio,
            "can_lookup": can_lookup,
            "theme_token_index": i,
        })

    return {
        "key": zone["key"],
        "display": display,
        "text": zone["text"],
        "source_field": zone["source_field"],
        "theme_path": theme_pack.get("theme_path", ""),
        "tokens": tokens,
        "token_count": len(tokens),
        "lookup_token_count": sum(1 for t in tokens if t["can_lookup"]),
        "missing_lex_indexes": missing_lex_indexes,
        "missing_lex_count": len(missing_lex_indexes),
    }


def build_lookup_for_sentence_doc(
    lesson_id: str,
    collection: str,
    doc_id: str,
    data: Dict[str, Any],
    theme_index: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    path = f"{firestore_lesson_path(ROOT_COLLECTION, active_dialect(), lesson_id)}/{collection}/{doc_id}"

    zones = candidate_text_zones(collection, data)
    mandarin_exists = has_mandarin_text(data)

    if not zones:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "SKIP",
            "action": "NO_WRITE",
            "code": "NO_TAIWANESE_DISPLAY_TEXT_ZONE",
            "message": "找不到可與 theme_bank_v2 對應的客語漢字/客語標音題目文字；若只有華語則不做查字",
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
            "mandarin_exists": mandarin_exists,
        }

    lookup_zones = []
    failures = []
    warn_codes = []

    for z in zones:
        key = f"{z['display']}::{norm_text(z['text'])}"
        theme_pack = theme_index.get(key)

        if not theme_pack:
            failures.append({
                "zone_key": z["key"],
                "display": z["display"],
                "source_field": z["source_field"],
                "text": z["text"],
                "code": "NO_MATCH_IN_THEME_BANK_V2",
            })
            continue

        if theme_pack.get("ambiguous") is True:
            failures.append({
                "zone_key": z["key"],
                "display": z["display"],
                "source_field": z["source_field"],
                "text": z["text"],
                "code": "AMBIGUOUS_THEME_BANK_V2_MATCH",
                "ambiguous_paths": ",".join(theme_pack.get("ambiguous_paths") or []),
            })
            continue

        # 再做一次覆蓋確認：theme tokens 串起來必須等於這題文字。
        if z["display"] == "hanji":
            joined = join_tokens([t["hanji"] for t in theme_pack["tokens"]])
        else:
            joined = join_tokens([t["hakka"] for t in theme_pack["tokens"]])

        if norm_text(joined) != norm_text(z["text"]):
            failures.append({
                "zone_key": z["key"],
                "display": z["display"],
                "source_field": z["source_field"],
                "text": z["text"],
                "token_joined": joined,
                "code": "THEME_TOKEN_COVERAGE_NOT_EQUAL_TO_QUESTION_TEXT",
            })
            continue

        built_zone = make_zone_from_theme(doc_id, z, theme_pack)

        if built_zone.get("missing_lex_count", 0) > 0:
            warn_codes.append("SOME_TOKENS_NO_LEX_ID")

        lookup_zones.append(built_zone)

    if not lookup_zones:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "FAIL",
            "action": "NO_WRITE",
            "code": "|".join(sorted(set(f["code"] for f in failures))) if failures else "NO_LOOKUP_ZONE_BUILT",
            "message": json.dumps(failures, ensure_ascii=False),
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
            "mandarin_exists": mandarin_exists,
        }

    token_count = sum(len(z["tokens"]) for z in lookup_zones)
    lookup_token_count = sum(z.get("lookup_token_count", 0) for z in lookup_zones)
    missing_lex_count = sum(z.get("missing_lex_count", 0) for z in lookup_zones)

    # 如果有 zone 失敗，但至少一個 zone 成功 → WARN
    # 如果只是缺 lex_id → WARN
    final_codes = []

    if failures:
        final_codes.append("PARTIAL_ZONE_FAILURE")
    final_codes.extend(warn_codes)

    final_codes = sorted(set(final_codes))

    status = "PASS" if not final_codes else "WARN"

    lookup = {
        "enabled": True,
        "version": 2,
        "schema_version": 2,
        "source": "theme_bank_v2_exact_match_migration_v1",
        "zones": lookup_zones,
        "audit": {
            "status": status,
            "rules_version": 3,
            "matched_by": "exact_normalized_sentence_text",
        },
    }

    return lookup, {
        "path": path,
        "lesson_id": lesson_id,
        "collection": collection,
        "doc_id": doc_id,
        "status": status,
        "action": "WRITE_IF_ENABLED",
        "code": "|".join(final_codes),
        "message": "" if not failures else json.dumps(failures, ensure_ascii=False),
        "zone_count": len(lookup_zones),
        "token_count": token_count,
        "lookup_token_count": lookup_token_count,
        "missing_lex_count": missing_lex_count,
        "mandarin_exists": mandarin_exists,
    }


def build_lookup_for_listen_choice(
    lesson_id: str,
    collection: str,
    doc_id: str,
    data: Dict[str, Any],
    theme_index: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    path = f"{firestore_lesson_path(ROOT_COLLECTION, active_dialect(), lesson_id)}/{collection}/{doc_id}"

    lex = data.get("lex") or {}

    hanji = clean_str(lex.get("hanji"))
    hakka = clean_str(lex.get("hakka"))

    if not hanji and not hakka:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "SKIP",
            "action": "NO_WRITE",
            "code": "LISTEN_NO_LEX_TEXT",
            "message": "listen_choice 沒有 lex.hanji / lex.hakka",
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
        }

    theme_pack = None
    matched_display = None
    matched_text = None

    if hanji:
        theme_pack = theme_index.get(f"hanji::{norm_text(hanji)}")
        matched_display = "hanji"
        matched_text = hanji

    if not theme_pack and hakka:
        theme_pack = theme_index.get(f"hakka::{norm_text(hakka)}")
        matched_display = "hakka"
        matched_text = hakka

    if not theme_pack:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "FAIL",
            "action": "NO_WRITE",
            "code": "LISTEN_LEX_NOT_FOUND_IN_THEME_BANK_V2",
            "message": f"listen_choice lex 找不到 theme_bank_v2 對應：hanji={hanji}, hakka={hakka}",
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
        }
    
    if theme_pack.get("ambiguous") is True:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "FAIL",
            "action": "NO_WRITE",
            "code": "AMBIGUOUS_THEME_BANK_V2_MATCH",
            "message": f"listen_choice lex 對到 theme_bank_v2 重複文字，無法自動判定：hanji={hanji}, hakka={hakka}, paths={theme_pack.get('ambiguous_paths')}",
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
        }

    zone = {
        "key": "target_lex",
        "display": matched_display,
        "text": matched_text,
        "source_field": "lex.hanji" if matched_display == "hanji" else "lex.hakka",
    }

    built_zone = make_zone_from_theme(doc_id, zone, theme_pack)

    missing_lex_count = built_zone.get("missing_lex_count", 0)
    status = "WARN" if missing_lex_count > 0 else "PASS"
    code = "SOME_TOKENS_NO_LEX_ID" if missing_lex_count else ""

    lookup = {
        "enabled": True,
        "version": 2,
        "schema_version": 2,
        "source": "theme_bank_v2_exact_match_migration_v1",
        "zones": [built_zone],
        "audit": {
            "status": status,
            "rules_version": 3,
            "matched_by": "listen_lex_to_theme_bank_v2",
        },
    }

    return lookup, {
        "path": path,
        "lesson_id": lesson_id,
        "collection": collection,
        "doc_id": doc_id,
        "status": status,
        "action": "WRITE_IF_ENABLED",
        "code": code,
        "message": "",
        "zone_count": 1,
        "token_count": built_zone.get("token_count", 0),
        "lookup_token_count": built_zone.get("lookup_token_count", 0),
        "missing_lex_count": missing_lex_count,
        "missing_lex_indexes": ",".join(map(str, built_zone.get("missing_lex_indexes") or [])),
    }


def build_lookup_for_quad_pack(
    lesson_id: str,
    collection: str,
    doc_id: str,
    data: Dict[str, Any],
    theme_index: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    path = f"{firestore_lesson_path(ROOT_COLLECTION, active_dialect(), lesson_id)}/{collection}/{doc_id}"

    items = data.get("items") or []

    if not isinstance(items, list) or not items:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "SKIP",
            "action": "NO_WRITE",
            "code": "QUAD_NO_ITEMS",
            "message": "quad_pack 沒有 items",
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
        }

    tokens = []
    failures = []
    missing_lex_indexes = []

    for i, item in enumerate(items):
        if not isinstance(item, dict):
            failures.append({
                "index": i,
                "code": "QUAD_ITEM_NOT_OBJECT",
            })
            continue

        hanji = clean_str(item.get("hanji"))
        hakka = clean_str(item.get("hakka"))

        theme_pack = None

        if hanji:
            theme_pack = theme_index.get(f"hanji::{norm_text(hanji)}")

        if not theme_pack and hakka:
            theme_pack = theme_index.get(f"hakka::{norm_text(hakka)}")

        if not theme_pack:
            failures.append({
                "index": i,
                "hanji": hanji,
                "hakka": hakka,
                "code": "QUAD_ITEM_NOT_FOUND_IN_THEME_BANK_V2",
            })
            continue

        if theme_pack.get("ambiguous") is True:
            failures.append({
                "index": i,
                "hanji": hanji,
                "hakka": hakka,
                "code": "AMBIGUOUS_THEME_BANK_V2_MATCH",
                "ambiguous_paths": ",".join(theme_pack.get("ambiguous_paths") or []),
            })
            continue

        # quad item 理論上是單詞，所以 theme_pack 應該只有一個 token。
        if len(theme_pack["tokens"]) != 1:
            failures.append({
                "index": i,
                "hanji": hanji,
                "hakka": hakka,
                "code": "QUAD_ITEM_THEME_MATCH_NOT_SINGLE_TOKEN",
                "theme_path": theme_pack.get("theme_path", ""),
                "theme_token_count": len(theme_pack["tokens"]),
            })
            continue

        t = theme_pack["tokens"][0]
        lex_id = clean_str(t.get("lex_id"))
        can_lookup = bool(lex_id)

        if not can_lookup:
            missing_lex_indexes.append(i)

        tokens.append({
            "id": f"{doc_id}_items_{i}",
            "text": clean_str(t.get("hanji")),
            "hanji": clean_str(t.get("hanji")),
            "hakka": clean_str(t.get("hakka")),
            "lex_id": lex_id,
            "audio": clean_str(t.get("audio")),
            "can_lookup": can_lookup,
            "theme_token_index": 0,
            "quad_item_index": i,
            "theme_path": theme_pack.get("theme_path", ""),
        })

    if not tokens:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "FAIL",
            "action": "NO_WRITE",
            "code": "|".join(sorted(set(f["code"] for f in failures))) if failures else "QUAD_NO_LOOKUP_TOKENS",
            "message": json.dumps(failures, ensure_ascii=False),
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
        }

    zone = {
        "key": "items",
        "display": "both",
        "text": "",
        "source_field": "items",
        "tokens": tokens,
        "token_count": len(tokens),
        "lookup_token_count": sum(1 for t in tokens if t["can_lookup"]),
        "missing_lex_indexes": missing_lex_indexes,
        "missing_lex_count": len(missing_lex_indexes),
    }

    missing_lex_count = len(missing_lex_indexes)

    final_codes = []

    if failures:
        final_codes.append("PARTIAL_QUAD_ITEM_FAILURE")

    if missing_lex_count:
        final_codes.append("SOME_TOKENS_NO_LEX_ID")

    final_codes = sorted(set(final_codes))

    status = "PASS" if not final_codes else "WARN"
    code = "|".join(final_codes)

    lookup = {
        "enabled": True,
        "version": 2,
        "schema_version": 2,
        "source": "theme_bank_v2_exact_match_migration_v1",
        "zones": [zone],
        "audit": {
            "status": status,
            "rules_version": 3,
            "matched_by": "quad_items_to_theme_bank_v2",
        },
    }

    return lookup, {
        "path": path,
        "lesson_id": lesson_id,
        "collection": collection,
        "doc_id": doc_id,
        "status": status,
        "action": "WRITE_IF_ENABLED",
        "code": code,
        "message": "" if not failures else json.dumps(failures, ensure_ascii=False),
        "zone_count": 1,
        "token_count": len(tokens),
        "lookup_token_count": sum(1 for t in tokens if t["can_lookup"]),
        "missing_lex_count": missing_lex_count,
        "missing_lex_indexes": ",".join(map(str, missing_lex_indexes)),
    }


def build_lookup_for_doc(
    lesson_id: str,
    collection: str,
    doc_id: str,
    data: Dict[str, Any],
    theme_index: Dict[str, Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], Dict[str, Any]]:
    path = f"{firestore_lesson_path(ROOT_COLLECTION, active_dialect(), lesson_id)}/{collection}/{doc_id}"

    if collection in DEFAULT_SKIP_COLLECTIONS:
        return None, {
            "path": path,
            "lesson_id": lesson_id,
            "collection": collection,
            "doc_id": doc_id,
            "status": "SKIP",
            "action": "NO_WRITE",
            "code": "COLLECTION_SKIPPED",
            "message": "collection 設定為跳過",
            "zone_count": 0,
            "token_count": 0,
            "lookup_token_count": 0,
            "missing_lex_count": 0,
        }

    if collection == "listen_choice":
        return build_lookup_for_listen_choice(
            lesson_id=lesson_id,
            collection=collection,
            doc_id=doc_id,
            data=data,
            theme_index=theme_index,
        )

    if collection == "quad_pack":
        return build_lookup_for_quad_pack(
            lesson_id=lesson_id,
            collection=collection,
            doc_id=doc_id,
            data=data,
            theme_index=theme_index,
        )

    return build_lookup_for_sentence_doc(
        lesson_id=lesson_id,
        collection=collection,
        doc_id=doc_id,
        data=data,
        theme_index=theme_index,
    )


# =========================
# Report writers
# =========================

def write_csv(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    if not rows:
        path.write_text("", encoding="utf-8")
        return

    keys = []

    for r in rows:
        for k in r.keys():
            if k not in keys:
                keys.append(k)

    with path.open("w", newline="", encoding="utf-8-sig") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()

        for r in rows:
            w.writerow(r)


def write_jsonl(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    with path.open("w", encoding="utf-8") as f:
        for r in rows:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")


def make_summary(detail_rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    bucket: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for r in detail_rows:
        key = (r.get("lesson_id", ""), r.get("collection", ""))

        if key not in bucket:
            bucket[key] = {
                "lesson_id": key[0],
                "collection": key[1],
                "total": 0,
                "pass": 0,
                "warn": 0,
                "fail": 0,
                "skip": 0,
                "write_candidates": 0,
                "written": 0,
                "token_count": 0,
                "lookup_token_count": 0,
                "missing_lex_count": 0,
            }

        b = bucket[key]
        b["total"] += 1

        st = r.get("status")

        if st == "PASS":
            b["pass"] += 1
        elif st == "WARN":
            b["warn"] += 1
        elif st == "FAIL":
            b["fail"] += 1
        elif st == "SKIP":
            b["skip"] += 1

        if r.get("action") in ("WRITE_IF_ENABLED", "WRITTEN"):
            b["write_candidates"] += 1

        if r.get("action") == "WRITTEN":
            b["written"] += 1

        b["token_count"] += int(r.get("token_count") or 0)
        b["lookup_token_count"] += int(r.get("lookup_token_count") or 0)
        b["missing_lex_count"] += int(r.get("missing_lex_count") or 0)

    return list(bucket.values())


# =========================
# CLI
# =========================

def parse_lessons(args) -> List[str]:
    lessons = []

    for x in args.lessons or []:
        x = str(x).strip()

        if not x:
            continue

        if x.startswith("lesson"):
            lessons.append(x)
        else:
            lessons.append(f"lesson{x}")

    if args.lesson_start is not None and args.lesson_end is not None:
        for i in range(args.lesson_start, args.lesson_end + 1):
            lessons.append(f"lesson{i}")

    out = []
    seen = set()

    for l in lessons:
        if l not in seen:
            out.append(l)
            seen.add(l)

    return out


def should_write_row(row: Dict[str, Any], args) -> bool:
    status = row.get("status")
    code = row.get("code") or ""

    if status == "PASS":
        return True

    if status == "WARN" and args.write_warn:
        # 安全 WARN 才寫。
        # 也就是只有 SOME_TOKENS_NO_LEX_ID。
        return is_safe_warn_code(code)

    return False


def main():
    ap = argparse.ArgumentParser()

    ap.add_argument("--service-account", default=SERVICE_ACCOUNT_JSON)

    ap.add_argument("--lessons", nargs="*", default=[])
    ap.add_argument("--lesson-start", type=int, default=None)
    ap.add_argument("--lesson-end", type=int, default=None)

    ap.add_argument("--target-collections", nargs="*", default=DEFAULT_TARGET_COLLECTIONS)
    ap.add_argument("--theme-collections", nargs="*", default=DEFAULT_THEME_COLLECTIONS, help="安全版固定只能是 theme_bank_v2")

    ap.add_argument("--out-dir", default="lookup_v2_reports")

    ap.add_argument("--write", action="store_true")
    ap.add_argument("--overwrite-lookup", action="store_true", help="只覆蓋 lookup_v2；不影響 lookup_v1")
    ap.add_argument("--write-warn", action="store_true", help="寫入安全 WARN，例如 token 的 lex_id 為空白、can_lookup=false")

    args = ap.parse_args()

    # ===== 硬性安全保護 =====
    # 這支程式只允許讀取 theme_bank_v2，避免誤把舊版 theme_bank
    # 當成來源，也避免使用錯誤參數後產生混合索引。
    requested_theme_collections = [
        clean_str(x) for x in (args.theme_collections or []) if clean_str(x)
    ]

    if requested_theme_collections != [NEW_THEME_COLLECTION]:
        print("❌ 安全中止：這支程式只允許 --theme-collections theme_bank_v2")
        print(f"   目前收到：{requested_theme_collections}")
        print(f"   舊版 {OLD_THEME_COLLECTION} 完全不會被讀取。")
        sys.exit(2)

    lessons = parse_lessons(args)

    if not lessons:
        print("❌ 請指定 lesson，例如 --lessons lesson1 或 --lesson-start 1 --lesson-end 5")
        sys.exit(1)

    run_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_dir = Path(args.out_dir) / run_id
    out_dir.mkdir(parents=True, exist_ok=True)

    db = ensure_client(args.service_account)

    detail_rows: List[Dict[str, Any]] = []
    theme_issue_rows: List[Dict[str, Any]] = []
    preview_rows: List[Dict[str, Any]] = []

    write_count = 0
    batch = db.batch()
    batch_count = 0

    print("🚀 開始 lookup_v2 migration（安全新版）")
    print(f"🛡️ 來源限定：{ROOT_COLLECTION}/{{dialect}}/lessons/{{lesson}}/theme_bank_v2")
    print("🛡️ 寫入限定：題目文件的 lookup_v2")
    print("🛡️ 舊版 theme_bank 與 lookup_v1 不會被讀寫或刪除")
    print(f"   lessons: {lessons}")
    print(f"   target_collections: {args.target_collections}")
    print(f"   theme_collections: {args.theme_collections}")
    print(f"   mode: {'WRITE' if args.write else 'DRY-RUN'}")
    print(f"   write_warn: {args.write_warn}")
    print(f"   overwrite_lookup: {args.overwrite_lookup}")
    print(f"   out_dir: {out_dir}")

    for lesson_id in lessons:
        print(f"\n==> 處理 {lesson_id}")

        theme_index, theme_issues = build_theme_index(
            db=db,
            lesson_id=lesson_id,
            theme_collections=args.theme_collections,
        )

        theme_issue_rows.extend(theme_issues)

        print(f"   theme index keys: {len(theme_index)}")

        if not theme_index:
            detail_rows.append({
                "path": firestore_lesson_path(ROOT_COLLECTION, active_dialect(), lesson_id),
                "lesson_id": lesson_id,
                "collection": "",
                "doc_id": "",
                "status": "FAIL",
                "action": "NO_WRITE",
                "code": "EMPTY_THEME_INDEX",
                "message": "theme_bank_v2 索引為空，該 lesson 不處理",
                "zone_count": 0,
                "token_count": 0,
                "lookup_token_count": 0,
                "missing_lex_count": 0,
            })
            continue

        for collection in args.target_collections:
            print(f"   掃 collection: {collection}")

            col_ref = (
                lesson_doc_ref(db, ROOT_COLLECTION, lesson_id).collection(collection)
            )

            docs = list(col_ref.stream())

            if not docs:
                detail_rows.append({
                    "path": f"{firestore_lesson_path(ROOT_COLLECTION, active_dialect(), lesson_id)}/{collection}",
                    "lesson_id": lesson_id,
                    "collection": collection,
                    "doc_id": "",
                    "status": "SKIP",
                    "action": "NO_WRITE",
                    "code": "COLLECTION_EMPTY_OR_NOT_FOUND",
                    "message": "collection 無資料或不存在",
                    "zone_count": 0,
                    "token_count": 0,
                    "lookup_token_count": 0,
                    "missing_lex_count": 0,
                })
                continue

            for snap in docs:
                data = snap.to_dict() or {}
                path = snap.reference.path

                if data.get(NEW_LOOKUP_FIELD) and not args.overwrite_lookup:
                    row = {
                        "path": path,
                        "lesson_id": lesson_id,
                        "collection": collection,
                        "doc_id": snap.id,
                        "status": "SKIP",
                        "action": "NO_WRITE",
                        "code": "LOOKUP_V2_ALREADY_EXISTS",
                        "message": "已存在 lookup_v2；若要覆蓋新版 lookup_v2 請加 --overwrite-lookup（lookup_v1 不受影響）",
                        "zone_count": 0,
                        "token_count": 0,
                        "lookup_token_count": 0,
                        "missing_lex_count": 0,
                    }
                    detail_rows.append(row)

                    preview_rows.append({
                        "path": path,
                        "status": "SKIP",
                        "action": "NO_WRITE",
                        "code": "LOOKUP_V2_ALREADY_EXISTS",
                    })
                    continue

                lookup, row = build_lookup_for_doc(
                    lesson_id=lesson_id,
                    collection=collection,
                    doc_id=snap.id,
                    data=data,
                    theme_index=theme_index,
                )

                row["path"] = path

                if lookup is None:
                    detail_rows.append(row)
                    preview_rows.append({
                        "path": path,
                        "status": row.get("status"),
                        "action": "NO_WRITE",
                        "code": row.get("code"),
                        "message": row.get("message"),
                        "report": row,
                    })
                    continue

                write_this = should_write_row(row, args)

                preview_rows.append({
                    "path": path,
                    "status": row.get("status"),
                    "action": "WRITE" if write_this else "NO_WRITE",
                    "lookup_v2": lookup,
                    "report": row,
                })

                if args.write and write_this:
                    batch.update(snap.reference, {
                        NEW_LOOKUP_FIELD: lookup,
                        "lookup_v2_migration_version": 1,
                        "lookup_v2_migrated_at": firestore.SERVER_TIMESTAMP,
                        "lookup_v2_source_collection": NEW_THEME_COLLECTION,
                    })

                    batch_count += 1
                    write_count += 1
                    row["action"] = "WRITTEN"

                    if batch_count >= 400:
                        batch.commit()
                        batch = db.batch()
                        batch_count = 0

                detail_rows.append(row)

    if args.write and batch_count > 0:
        batch.commit()

    summary_rows = make_summary(detail_rows)

    write_csv(out_dir / "summary.csv", summary_rows)
    write_csv(out_dir / "detail_report.csv", detail_rows)
    write_csv(out_dir / "theme_issues.csv", theme_issue_rows)
    write_jsonl(out_dir / "preview.jsonl", preview_rows)

    print("\n✅ 完成")
    print(f"   mode: {'WRITE' if args.write else 'DRY-RUN'}")
    print(f"   written: {write_count}")
    print(f"   summary: {out_dir / 'summary.csv'}")
    print(f"   detail: {out_dir / 'detail_report.csv'}")
    print(f"   theme issues: {out_dir / 'theme_issues.csv'}")
    print(f"   preview: {out_dir / 'preview.jsonl'}")


if __name__ == "__main__":
    main()