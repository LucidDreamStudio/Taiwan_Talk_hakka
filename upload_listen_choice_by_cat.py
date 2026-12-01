# -*- coding: utf-8 -*-
"""
upload_listen_choice_by_cat_v2.py

將 Listen Choice CSV 上傳至新版客語題庫，並同步建立後台索引。

遊戲題庫：
    hakka_lesson/{dialect}/lessons/{lesson_id}/listen_choice/{question_id}

後台索引：
    question_admin_index_v1/{language_key}__listen_choice__{question_id}

安全規則：
1. 完全不寫入 tw_lesson。
2. 客語標音／漢字／音檔干擾項必須來自其他小分類。
3. 義項干擾項必須來自其他小分類。
4. 不接受空白補位、重複選項或錯誤 correct_index。
5. 同一 import_key 重新匯入沿用原 question_id。
6. 舊文件沒有 import_key 時，依 target lex_id＋sense_id 嘗試配對。
7. manual_override=true 時不覆蓋正式遊戲內容。
8. 同步建立 question_admin_index_v1、Lesson 摘要與題型 Catalog。
9. lookup 由 target lex_id 直接建立；後端以頂層 lookup 為即時釋義來源。
10. Firestore 不允許陣列直接包陣列；選項分類改存為陣列中的 map。
11. Firestore 每批最多嘗試寫入 400 次；若請求總大小超過限制，會自動拆半重試。
"""

from __future__ import annotations

import argparse
import os
import time
import hashlib
import json
import math
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd

try:
    from google.api_core.exceptions import InvalidArgument
except ImportError:
    InvalidArgument = None

try:
    import firebase_admin
    from firebase_admin import credentials, firestore
except ImportError:
    firebase_admin = None
    credentials = None
    firestore = None




# =========================================================
# Firestore transient-error retry helpers
# =========================================================
FIRESTORE_MAX_ATTEMPTS = 5
FIRESTORE_RETRY_DELAYS = (2, 4, 8, 16)
FIRESTORE_TRANSIENT_ERROR_NAMES = {
    "DeadlineExceeded",
    "ServiceUnavailable",
    "InternalServerError",
    "Aborted",
    "ResourceExhausted",
}


def is_transient_firestore_error(exc: Exception) -> bool:
    """Return True for retryable Firestore/gRPC failures such as 503/504."""
    if type(exc).__name__ in FIRESTORE_TRANSIENT_ERROR_NAMES:
        return True

    message = str(exc).lower()
    return any(fragment in message for fragment in (
        "deadline exceeded",
        "statuscode.deadline_exceeded",
        "service unavailable",
        "statuscode.unavailable",
        "internal server error",
        "statuscode.internal",
        "resource exhausted",
        "statuscode.resource_exhausted",
        "statuscode.aborted",
        "503",
        "504",
        "rst_stream",
        "goaway",
        "connection reset",
        "connection aborted",
        "temporarily unavailable",
    ))


def _firestore_retry_delay(attempt_index: int) -> int:
    return FIRESTORE_RETRY_DELAYS[min(attempt_index, len(FIRESTORE_RETRY_DELAYS) - 1)]


def stream_collection_with_retry(collection_ref, *, label: str = ""):
    """
    Materialize a Firestore collection stream with retry.

    A stream can fail after iteration has already started, so each retry restarts
    the read from the beginning and only returns after a complete successful read.
    """
    prefix = f"{label}：" if label else ""
    for attempt in range(FIRESTORE_MAX_ATTEMPTS):
        try:
            return list(collection_ref.stream())
        except Exception as exc:
            if not is_transient_firestore_error(exc) or attempt >= FIRESTORE_MAX_ATTEMPTS - 1:
                raise
            delay = _firestore_retry_delay(attempt)
            print(
                f"   ⚠️ {prefix}Firestore 暫時性讀取錯誤 "
                f"({type(exc).__name__}: {exc})；{delay} 秒後重試 "
                f"[{attempt + 2}/{FIRESTORE_MAX_ATTEMPTS}]"
            )
            time.sleep(delay)


SERVICE_ACCOUNT_JSON = "taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json"
DEFAULT_SRC_ROOT = "listen"
DEFAULT_WORD_AUDIO_MANIFEST = "words_audio_manifest.json"

DEFAULT_BANK_ROOT = "hakka_lesson"
DEFAULT_QUESTION_COLLECTION = "listen_choice"
DEFAULT_ADMIN_INDEX_COLLECTION = "question_admin_index_v1"
DEFAULT_LESSON_INDEX_COLLECTION = "question_admin_lesson_index_v1"
DEFAULT_CATALOG_COLLECTION = "question_admin_catalog_v1"

DEFAULT_LANGUAGE_KEY = "hakka"
DEFAULT_LANGUAGE_CODE = "hak-TW"
DEFAULT_LANGUAGE_NAME = "客語"

DEFAULT_BATCH_WRITE_LIMIT = 400
GAME_DOCUMENT_VERSION = 2
SOURCE_SCHEMA_VERSION = "2"

from hakka_common import load_category_map, default_lesson_map, lesson_doc_ref, bank_meta_ref, firestore_lesson_path
CATEGORY_MAP = load_category_map()

LESSON_ORDER_BY_SMALL = default_lesson_map()

REQUIRED_COLUMNS = {
    "lex_id", "sense_id", "hanji", "hakka", "lex_audio",
    "hakka_options", "hakka_options_hanji", "hakka_options_audio",
    "hakka_option_lex_ids", "hakka_option_categories",
    "hakka_correct_index",
    "meaning", "meaning_options",
    "meaning_option_lex_ids", "meaning_option_sense_ids",
    "meaning_option_categories", "meaning_correct_index",
    "big_category", "small_category",
}

def safe_str(value: Any) -> str:
    if value is None:
        return ""
    try:
        if isinstance(value, float) and math.isnan(value):
            return ""
    except Exception:
        pass
    text = str(value).strip()
    return "" if text.lower() in {"", "none", "null"} else text

def safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(str(value).strip())
    except Exception:
        return default

def normalize_search_text(value: Any) -> str:
    text = unicodedata.normalize("NFC", safe_str(value)).lower()
    text = (
        text.replace("’", "'").replace("‘", "'").replace("`", "'")
        .replace("–", "-").replace("—", "-")
    )
    return re.sub(r"\s+", " ", text).strip()

def build_search_terms(*values: Any, max_terms: int = 350) -> List[str]:
    terms: List[str] = []
    seen: Set[str] = set()

    def add(value: str) -> None:
        value = normalize_search_text(value)
        if value and value not in seen and len(terms) < max_terms:
            seen.add(value)
            terms.append(value)

    for raw in values:
        text = normalize_search_text(raw)
        if not text:
            continue
        add(text)
        compact = re.sub(r"\s+", "", text)
        if compact:
            add(compact)
            for size in range(1, min(6, len(compact)) + 1):
                for start in range(0, len(compact) - size + 1):
                    add(compact[start:start + size])
        words = [
            word for word in re.split(
                r"[\s\-_/，。！？、；：,.!?;:()\[\]{}]+",
                text,
            ) if word
        ]
        for word in words:
            add(word)
        for width in (2, 3):
            for start in range(0, len(words) - width + 1):
                add(" ".join(words[start:start + width]))
    return terms

def safe_doc_id(*parts: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", "__".join(parts))

def parse_json_list(value: Any, field_name: str) -> List[str]:
    if isinstance(value, list):
        return [safe_str(item) for item in value]
    text = safe_str(value)
    if not text:
        return []
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field_name} 不是合法 JSON 陣列：{text[:120]}") from exc
    if not isinstance(parsed, list):
        raise ValueError(f"{field_name} 必須是 JSON 陣列")
    return [safe_str(item) for item in parsed]

def load_json_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        print(f"⚠️ 找不到 JSON：{path}，將使用空資料。")
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"JSON 根節點必須是 object：{path}")
    return data

def ensure_firestore(service_account_path: str):
    if firebase_admin is None or credentials is None or firestore is None:
        raise RuntimeError("尚未安裝 firebase-admin，請先執行：pip install firebase-admin")
    if not firebase_admin._apps:
        credential = credentials.Certificate(service_account_path)
        firebase_admin.initialize_app(credential)
    return firestore.client()

def parse_lesson_filters(values: Sequence[str]) -> Set[int]:
    result: Set[int] = set()
    for raw in values or []:
        text = safe_str(raw).lower()
        if not text:
            continue
        match = re.fullmatch(r"(?:lesson)?(\d+)", text)
        if not match:
            raise ValueError(f"lesson 格式錯誤：{raw!r}；請使用 15 或 lesson15")
        number = int(match.group(1))
        if number <= 0:
            raise ValueError(f"lesson 必須大於 0：{raw!r}")
        result.add(number)
    return result

def load_lesson_order_map(path_text: str) -> Dict[str, int]:
    path_text = safe_str(path_text)
    if not path_text:
        return dict(LESSON_ORDER_BY_SMALL)
    raw = load_json_file(Path(path_text))
    result: Dict[str, int] = {}
    for small_category, order in raw.items():
        name = safe_str(small_category)
        try:
            number = int(order)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"lesson map 序號錯誤：{name}={order!r}") from exc
        if not name or number <= 0:
            raise ValueError(f"lesson map 內容錯誤：{small_category!r}={order!r}")
        result[name] = number
    return result

def build_indices() -> Tuple[Dict[str, int], Dict[str, int]]:
    big_to_group: Dict[str, int] = {}
    small_to_section: Dict[str, int] = {}
    group_index = 1
    section_index = 1
    for big, smalls in CATEGORY_MAP.items():
        big_to_group[big] = group_index
        for small in smalls:
            small_to_section[small] = section_index
            section_index += 1
        group_index += 1
    return big_to_group, small_to_section

def audio_manifest_lookup(filename: Any, manifest: Mapping[str, Any]) -> Dict[str, Any]:
    name = safe_str(filename)
    if not name:
        return {"name": "", "gs": "", "url": "", "present": False}
    stem = Path(name).stem.lower()
    raw = manifest.get(stem, {})
    if not isinstance(raw, Mapping):
        raw = {}
    gs = safe_str(raw.get("gs"))
    url = safe_str(raw.get("url"))
    return {"name": name, "gs": gs, "url": url, "present": bool(gs or url)}

def extract_lookup(document: Mapping[str, Any]) -> Mapping[str, Any]:
    for field_name in ("lookup", "lookup_v1", "lookup_v2"):
        value = document.get(field_name)
        if isinstance(value, Mapping) and value:
            return value
    return {}

def lookup_index_fields(document: Mapping[str, Any]) -> Dict[str, Any]:
    lookup = extract_lookup(document)
    zones = lookup.get("zones", [])
    if not isinstance(zones, list):
        zones = []
    errors = lookup.get("errors", [])
    if not isinstance(errors, list):
        errors = []
    token_count = 0
    for zone in zones:
        if isinstance(zone, Mapping):
            tokens = zone.get("tokens", [])
            if isinstance(tokens, list):
                token_count += len(tokens)
    lookup_present = bool(lookup) and bool(zones or lookup.get("generated_at") or lookup.get("enabled"))
    return {
        "lookup_present": lookup_present,
        "lookup_status": "ready" if lookup_present else "not_generated",
        "lookup_version": lookup.get("version", 0),
        "lookup_zone_count": len(zones),
        "lookup_token_count": token_count,
        "lookup_error_count": len(errors),
        "lookup_has_error": len(errors) > 0,
    }

def extract_seq(question_id: str, document: Mapping[str, Any]) -> int:
    seq = safe_int(document.get("seq"), 0)
    if seq > 0:
        return seq
    match = re.search(r"-(\d+)$", question_id)
    return int(match.group(1)) if match else 0


def visible_char_count(value: Any) -> int:
    text = unicodedata.normalize("NFC", safe_str(value))
    return sum(
        1
        for ch in text
        if not ch.isspace()
        and not unicodedata.category(ch).startswith(("P", "Z", "C"))
    )


def normalize_option_text(value: Any) -> str:
    return normalize_search_text(value).replace(" ", "")


def parse_json_nested_string_lists(
    value: Any,
    field_name: str,
) -> List[List[str]]:
    text = safe_str(value)
    if not text:
        return []

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{field_name} 不是合法 JSON 二維陣列：{text[:120]}"
        ) from exc

    if not isinstance(parsed, list):
        raise ValueError(f"{field_name} 必須是 JSON 二維陣列")

    result: List[List[str]] = []
    for index, item in enumerate(parsed):
        if not isinstance(item, list):
            raise ValueError(
                f"{field_name}[{index}] 必須是陣列"
            )
        result.append([
            safe_str(value)
            for value in item
            if safe_str(value)
        ])

    return result


def find_csv_files(src_root: Path) -> List[Path]:
    return sorted(
        path
        for path in src_root.rglob("*.csv")
        if not path.name.startswith("_")
        and "_gui_backups" not in path.parts
    )


def deterministic_import_key(item: Mapping[str, Any]) -> str:
    supplied = safe_str(item.get("import_key"))
    if supplied:
        return supplied

    raw = "|".join([
        safe_str(item.get("small_category")),
        safe_str(item.get("lex_id")),
        safe_str(item.get("sense_id")),
    ])
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]
    return f"listen_{digest}"


def row_source_signature(item: Mapping[str, Any]) -> str:
    return "|".join([
        safe_str(item.get("lex_id")),
        safe_str(item.get("sense_id")),
    ])


def existing_source_signature(document: Mapping[str, Any]) -> str:
    lex = document.get("lex", {})
    if not isinstance(lex, Mapping):
        lex = {}

    return "|".join([
        safe_str(document.get("target_lex_id") or lex.get("id")),
        safe_str(document.get("target_sense_id") or lex.get("sense_id")),
    ])


def _validate_other_topic_categories(
    category_lists: Sequence[Sequence[str]],
    *,
    current_small: str,
    correct_index: int,
    field_name: str,
) -> None:
    for index, categories in enumerate(category_lists):
        if index == correct_index:
            continue

        normalized = {
            safe_str(topic)
            for topic in categories
            if safe_str(topic)
        }

        if not normalized:
            raise ValueError(
                f"{field_name}[{index}] 缺少干擾項來源主題"
            )

        if current_small in normalized:
            raise ValueError(
                f"{field_name}[{index}] 仍包含本題主題 {current_small!r}"
            )


def read_question_rows(
    csv_files: Sequence[Path],
    include_big: Set[str],
    include_small: Set[str],
    exclude_big: Set[str],
    exclude_small: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    seen_import_keys: Set[str] = set()

    for csv_path in csv_files:
        dataframe = pd.read_csv(
            csv_path,
            dtype=str,
            keep_default_na=False,
        )

        missing = sorted(
            REQUIRED_COLUMNS - set(dataframe.columns)
        )
        if missing:
            raise ValueError(
                f"{csv_path} 缺少欄位：{missing}"
            )

        for row_number, row in dataframe.iterrows():
            raw = {
                column: safe_str(row.get(column))
                for column in dataframe.columns
            }

            big = safe_str(raw.get("big_category"))
            small = safe_str(raw.get("small_category"))

            if include_big and big not in include_big:
                continue
            if include_small and small not in include_small:
                continue
            if big in exclude_big or small in exclude_small:
                continue

            try:
                hakka_options = parse_json_list(
                    raw.get("hakka_options"),
                    "hakka_options",
                )
                hakka_hanji = parse_json_list(
                    raw.get("hakka_options_hanji"),
                    "hakka_options_hanji",
                )
                hakka_audio = parse_json_list(
                    raw.get("hakka_options_audio"),
                    "hakka_options_audio",
                )
                hakka_lex_ids = parse_json_list(
                    raw.get("hakka_option_lex_ids"),
                    "hakka_option_lex_ids",
                )
                hakka_categories = parse_json_nested_string_lists(
                    raw.get("hakka_option_categories"),
                    "hakka_option_categories",
                )

                meaning_options = parse_json_list(
                    raw.get("meaning_options"),
                    "meaning_options",
                )
                meaning_lex_ids = parse_json_list(
                    raw.get("meaning_option_lex_ids"),
                    "meaning_option_lex_ids",
                )
                meaning_sense_ids = parse_json_list(
                    raw.get("meaning_option_sense_ids"),
                    "meaning_option_sense_ids",
                )
                meaning_categories = parse_json_nested_string_lists(
                    raw.get("meaning_option_categories"),
                    "meaning_option_categories",
                )

                hakka_correct_index = safe_int(
                    raw.get("hakka_correct_index"),
                    -1,
                )
                meaning_correct_index = safe_int(
                    raw.get("meaning_correct_index"),
                    -1,
                )

                hakka_lengths = {
                    len(hakka_options),
                    len(hakka_hanji),
                    len(hakka_audio),
                    len(hakka_lex_ids),
                    len(hakka_categories),
                }
                if hakka_lengths != {2}:
                    raise ValueError(
                        "客語標音選項相關陣列必須全部為 2 筆："
                        f"hakka={len(hakka_options)}, "
                        f"hanji={len(hakka_hanji)}, "
                        f"audio={len(hakka_audio)}, "
                        f"lex_ids={len(hakka_lex_ids)}, "
                        f"categories={len(hakka_categories)}"
                    )

                meaning_lengths = {
                    len(meaning_options),
                    len(meaning_lex_ids),
                    len(meaning_sense_ids),
                    len(meaning_categories),
                }
                if meaning_lengths != {3}:
                    raise ValueError(
                        "義項選項相關陣列必須全部為 3 筆："
                        f"meaning={len(meaning_options)}, "
                        f"lex_ids={len(meaning_lex_ids)}, "
                        f"sense_ids={len(meaning_sense_ids)}, "
                        f"categories={len(meaning_categories)}"
                    )

                if not 0 <= hakka_correct_index < 2:
                    raise ValueError("hakka_correct_index 超出範圍")
                if not 0 <= meaning_correct_index < 3:
                    raise ValueError("meaning_correct_index 超出範圍")

                if any(not value for value in hakka_options):
                    raise ValueError("hakka_options 不可有空白")
                if any(not value for value in hakka_hanji):
                    raise ValueError("hakka_options_hanji 不可有空白")
                if any(not value for value in hakka_lex_ids):
                    raise ValueError("hakka_option_lex_ids 不可有空白")
                if any(not value for value in meaning_options):
                    raise ValueError("meaning_options 不可有空白")
                if any(not value for value in meaning_lex_ids):
                    raise ValueError("meaning_option_lex_ids 不可有空白")
                if any(not value for value in meaning_sense_ids):
                    raise ValueError("meaning_option_sense_ids 不可有空白")

                if len({normalize_option_text(value) for value in hakka_options}) != 2:
                    raise ValueError("客語標音選項文字重複")
                if len({normalize_option_text(value) for value in hakka_hanji}) != 2:
                    raise ValueError("客語標音題型的漢字選項重複")
                if len({normalize_option_text(value) for value in meaning_options}) != 3:
                    raise ValueError("義項選項文字重複")

                target_lex_id = safe_str(raw.get("lex_id"))
                target_sense_id = safe_str(raw.get("sense_id"))
                target_hanji = safe_str(raw.get("hanji"))
                target_hakka = safe_str(raw.get("hakka"))
                target_meaning = safe_str(raw.get("meaning"))

                if hakka_lex_ids[hakka_correct_index] != target_lex_id:
                    raise ValueError("客語標音正解 option lex_id 與目標 lex_id 不一致")
                if hakka_options[hakka_correct_index] != target_hakka:
                    raise ValueError("hakka_options 正解文字與目標客語標音不一致")
                if hakka_hanji[hakka_correct_index] != target_hanji:
                    raise ValueError("hakka_options_hanji 正解文字與目標漢字不一致")

                if meaning_lex_ids[meaning_correct_index] != target_lex_id:
                    raise ValueError("義項正解 option lex_id 與目標 lex_id 不一致")
                if meaning_sense_ids[meaning_correct_index] != target_sense_id:
                    raise ValueError("義項正解 sense_id 與目標 sense_id 不一致")
                if meaning_options[meaning_correct_index] != target_meaning:
                    raise ValueError("meaning_options 正解文字與 meaning 不一致")

                _validate_other_topic_categories(
                    hakka_categories,
                    current_small=small,
                    correct_index=hakka_correct_index,
                    field_name="hakka_option_categories",
                )
                _validate_other_topic_categories(
                    meaning_categories,
                    current_small=small,
                    correct_index=meaning_correct_index,
                    field_name="meaning_option_categories",
                )

                if any(
                    lex_id == target_lex_id
                    for index, lex_id in enumerate(hakka_lex_ids)
                    if index != hakka_correct_index
                ):
                    raise ValueError("客語標音干擾項不可使用目標 lex_id")

                if any(
                    lex_id == target_lex_id
                    for index, lex_id in enumerate(meaning_lex_ids)
                    if index != meaning_correct_index
                ):
                    raise ValueError("義項干擾項不可使用目標 lex_id")

                raw.update({
                    "hakka_options": hakka_options,
                    "hakka_options_hanji": hakka_hanji,
                    "hakka_options_audio": hakka_audio,
                    "hakka_option_lex_ids": hakka_lex_ids,
                    "hakka_option_categories": hakka_categories,
                    "meaning_options": meaning_options,
                    "meaning_option_lex_ids": meaning_lex_ids,
                    "meaning_option_sense_ids": meaning_sense_ids,
                    "meaning_option_categories": meaning_categories,
                    "hakka_correct_index": hakka_correct_index,
                    "meaning_correct_index": meaning_correct_index,
                    "hakka_length_diffs": parse_json_list(
                        raw.get("hakka_length_diffs"),
                        "hakka_length_diffs",
                    ) if safe_str(raw.get("hakka_length_diffs")) else [],
                    "meaning_length_diffs": parse_json_list(
                        raw.get("meaning_length_diffs"),
                        "meaning_length_diffs",
                    ) if safe_str(raw.get("meaning_length_diffs")) else [],
                })

                raw["import_key"] = deterministic_import_key(raw)
                raw["schema_version"] = (
                    safe_str(raw.get("schema_version"))
                    or SOURCE_SCHEMA_VERSION
                )
                raw["status"] = (
                    safe_str(raw.get("status"))
                    or "active"
                )
                raw["question_type"] = (
                    safe_str(raw.get("question_type"))
                    or "listen_choice"
                )
                raw["_source_csv"] = str(csv_path)
                raw["_source_row"] = row_number + 2

                if raw["import_key"] in seen_import_keys:
                    continue

                seen_import_keys.add(raw["import_key"])
                rows.append(raw)

            except Exception as exc:
                errors.append({
                    "source_csv": str(csv_path),
                    "source_row": row_number + 2,
                    "big_category": big,
                    "small_category": small,
                    "lex_id": safe_str(raw.get("lex_id")),
                    "sense_id": safe_str(raw.get("sense_id")),
                    "error": str(exc),
                })

    return rows, errors



def firestore_category_groups(
    groups: Any,
) -> List[Dict[str, List[str]]]:
    """
    Firestore 不允許 Array 直接包含 Array。

    原始：
        [["獸類"], ["生活用品", "生活勞動"]]

    轉成：
        [
            {"categories": ["獸類"]},
            {"categories": ["生活用品", "生活勞動"]},
        ]
    """
    result: List[Dict[str, List[str]]] = []

    if not isinstance(groups, list):
        return result

    for group in groups:
        if not isinstance(group, list):
            group = [group]

        categories: List[str] = []
        seen = set()

        for value in group:
            category = safe_str(value)
            if not category or category in seen:
                continue

            seen.add(category)
            categories.append(category)

        result.append({
            "categories": categories,
        })

    return result


def build_lookup(
    question_id: str,
    lex_id: str,
    sense_id: str,
    hanji: str,
    hakka: str,
    audio_name: str,
) -> Dict[str, Any]:
    base_token = {
        "lex_id": lex_id,
        "sense_id": sense_id,
        "hanji": hanji,
        "hakka": hakka,
        "audio": audio_name,
        "can_lookup": bool(lex_id),
    }

    zones = []
    for key, display, text in (
        ("prompt_hanji", "hanji", hanji),
        ("prompt_hakka", "hakka", hakka),
    ):
        token = {
            **base_token,
            "id": f"{question_id}_{key}_0",
            "text": text,
            "theme_token_index": 0,
        }
        zones.append({
            "key": key,
            "display": display,
            "text": text,
            "source_field": "lex",
            "tokens": [token],
            "token_count": 1,
            "lookup_token_count": int(bool(lex_id)),
            "missing_lex_indexes": [] if lex_id else [0],
            "missing_lex_count": 0 if lex_id else 1,
        })

    return {
        "enabled": True,
        "version": 1,
        "source": "listen_choice_uploader_v2_lookup",
        "zones": zones,
        "audit": {
            "status": "PASS" if lex_id else "WARN",
            "rules_version": 2,
            "matched_by": "target_lex_id",
        },
    }


def build_game_payload(
    row: Mapping[str, Any],
    word_audio_manifest: Mapping[str, Any],
    question_id: str,
    lesson_id: str,
    lesson_order: int,
    seq: int,
    group_id: str,
    section_id: str,
    question_collection: str,
) -> Dict[str, Any]:
    target_lex_id = safe_str(row.get("lex_id"))
    target_sense_id = safe_str(row.get("sense_id"))
    target_hanji = safe_str(row.get("hanji"))
    target_hakka = safe_str(row.get("hakka"))
    target_meaning = safe_str(row.get("meaning"))

    target_audio = audio_manifest_lookup(
        row.get("lex_audio"),
        word_audio_manifest,
    )

    hakka_audio_objects = [
        audio_manifest_lookup(filename, word_audio_manifest)
        for filename in row["hakka_options_audio"]
    ]

    status = safe_str(row.get("status")) or "active"
    big = safe_str(row.get("big_category"))
    small = safe_str(row.get("small_category"))
    difficulty = max(1, safe_int(row.get("difficulty"), 2))

    hakka_length_diffs = [
        safe_int(value, 0)
        for value in row.get("hakka_length_diffs", [])
    ]
    meaning_length_diffs = [
        safe_int(value, 0)
        for value in row.get("meaning_length_diffs", [])
    ]

    options = {
        "hakka": list(row["hakka_options"]),
        "hakka_hanji": list(row["hakka_options_hanji"]),
        "hakka_audio_names": [
            item["name"] for item in hakka_audio_objects
        ],
        "hakka_audio_filenames": [
            item["name"] for item in hakka_audio_objects
        ],
        "hakka_audio_gs": [
            item["gs"] for item in hakka_audio_objects
        ],
        "hakka_audio_urls": [
            item["url"] for item in hakka_audio_objects
        ],
        "hakka_correct_index": int(row["hakka_correct_index"]),

        # 舊前端可能讀 meaning；新版同時保留 meaning_options。
        "meaning": list(row["meaning_options"]),
        "meaning_options": list(row["meaning_options"]),
        "meaning_correct_text": target_meaning,
        "meaning_correct_index": int(row["meaning_correct_index"]),

        "hakka_option_lex_ids": list(row["hakka_option_lex_ids"]),
        "hakka_option_categories": firestore_category_groups(
            row["hakka_option_categories"]
        ),
        "meaning_option_lex_ids": list(row["meaning_option_lex_ids"]),
        "meaning_option_sense_ids": list(row["meaning_option_sense_ids"]),
        "meaning_option_categories": firestore_category_groups(
            row["meaning_option_categories"]
        ),
        "hakka_length_diffs": hakka_length_diffs,
        "meaning_length_diffs": meaning_length_diffs,
        "distractor_source_rule": "other_small_category_nearest_length",
    }

    lex = {
        "id": target_lex_id,
        "sense_id": target_sense_id,
        "hanji": target_hanji,
        "hakka": target_hakka,
        "audio_name": target_audio["name"],
        "filename": target_audio["name"],
        "audio": target_audio["gs"],
        "audio_url": target_audio["url"],
        "audio_present": target_audio["present"],
    }

    return {
        "kind": "listenchoice",
        "published": status == "active",
        "status": status,
        "version": GAME_DOCUMENT_VERSION,
        "difficulty": difficulty,
        "title": f"{small} {seq}" if small else f"{lesson_id}-{seq}",
        "big_category": big,
        "small_category": small,
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "group_id": group_id,
        "section_id": section_id,
        "seq": seq,
        "tags": [f"topic/{big}", f"topic/{small}"],
        "target_lex_id": target_lex_id,
        "target_sense_id": target_sense_id,
        "lex": lex,
        "options": options,
        "lookup": build_lookup(
            question_id=question_id,
            lex_id=target_lex_id,
            sense_id=target_sense_id,
            hanji=target_hanji,
            hakka=target_hakka,
            audio_name=target_audio["name"],
        ),
    }


def merge_payload_with_existing_enrichment(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    merged = dict(source_payload)
    if not existing:
        return merged

    # 正式 options、lex、lookup 由目前 CSV 重建。
    # lookup 是後端正式讀取欄位，不保留舊值覆蓋本次重建結果。
    # 只保留其他流程可能使用的相容欄位。
    for field_name in ("lookup_v1", "lookup_v2"):
        if field_name in existing and field_name not in source_payload:
            merged[field_name] = existing[field_name]

    return merged


def build_game_document_patch(
    row: Mapping[str, Any],
    payload: Mapping[str, Any],
    question_id: str,
    bank_root: str,
    question_collection: str,
    language_key: str,
    language_code: str,
    language_name: str,
    existing: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    now = firestore.SERVER_TIMESTAMP
    manual_override = bool(
        (existing or {}).get("manual_override", False)
    )

    patch: Dict[str, Any] = {
        "question_id": question_id,
        "import_key": safe_str(row.get("import_key")),
        "source_schema_version": (
            safe_str(row.get("schema_version"))
            or SOURCE_SCHEMA_VERSION
        ),
        "source_question_type": (
            safe_str(row.get("question_type"))
            or "listen_choice"
        ),
        "question_type": question_collection,
        "bank_root": bank_root,
        "language_key": language_key,
        "language_code": language_code,
        "language_name": language_name,
        "source_snapshot": dict(payload),
        "source_imported_at": now,
        "updated_at": now,
    }

    if existing is None:
        patch.update(payload)
        patch["manual_override"] = False
        patch["deleted"] = False
        patch["created_at"] = now
    elif not manual_override:
        patch.update(
            merge_payload_with_existing_enrichment(
                payload,
                existing,
            )
        )

    return patch


def current_payload_for_index(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Mapping[str, Any]:
    if existing and bool(
        existing.get("manual_override", False)
    ):
        return existing

    return merge_payload_with_existing_enrichment(
        source_payload,
        existing,
    )


def build_admin_index_document(
    row: Mapping[str, Any],
    source_payload: Mapping[str, Any],
    current_payload: Mapping[str, Any],
    question_id: str,
    source_path: str,
    bank_root: str,
    question_collection: str,
    language_key: str,
    language_code: str,
    language_name: str,
    manual_override: bool,
) -> Dict[str, Any]:
    lex = current_payload.get("lex", {})
    if not isinstance(lex, Mapping):
        lex = source_payload.get("lex", {})

    options = current_payload.get("options", {})
    if not isinstance(options, Mapping):
        options = source_payload.get("options", {})

    lesson_id = (
        safe_str(current_payload.get("lesson_id"))
        or safe_str(source_payload.get("lesson_id"))
    )
    lesson_order = safe_int(
        current_payload.get(
            "lesson_order",
            source_payload.get("lesson_order", 0),
        ),
        0,
    )
    seq = safe_int(
        current_payload.get(
            "seq",
            source_payload.get("seq", 0),
        ),
        0,
    )
    big = (
        safe_str(current_payload.get("big_category"))
        or safe_str(source_payload.get("big_category"))
    )
    small = (
        safe_str(current_payload.get("small_category"))
        or safe_str(source_payload.get("small_category"))
    )
    status = (
        safe_str(current_payload.get("status"))
        or "active"
    )
    published = bool(
        current_payload.get(
            "published",
            status == "active",
        )
    )
    deleted = bool(
        current_payload.get("deleted", False)
    )

    hanji = safe_str(lex.get("hanji"))
    hakka = safe_str(lex.get("hakka"))
    target_lex_id = safe_str(
        current_payload.get("target_lex_id")
        or lex.get("id")
    )
    target_sense_id = safe_str(
        current_payload.get("target_sense_id")
        or lex.get("sense_id")
    )

    meaning_options = options.get("meaning_options", [])
    if not isinstance(meaning_options, list):
        meaning_options = []

    meaning_correct_index = safe_int(
        options.get("meaning_correct_index"),
        0,
    )
    mandarin = (
        safe_str(meaning_options[meaning_correct_index])
        if 0 <= meaning_correct_index < len(meaning_options)
        else safe_str(options.get("meaning_correct_text"))
    )

    hakka_options = options.get("hakka", [])
    if not isinstance(hakka_options, list):
        hakka_options = []

    hakka_audio_gs = options.get("hakka_audio_gs", [])
    if not isinstance(hakka_audio_gs, list):
        hakka_audio_gs = []

    hakka_audio_urls = options.get("hakka_audio_urls", [])
    if not isinstance(hakka_audio_urls, list):
        hakka_audio_urls = []

    option_audio_present_count = 0
    for index in range(max(len(hakka_audio_gs), len(hakka_audio_urls))):
        gs = (
            safe_str(hakka_audio_gs[index])
            if index < len(hakka_audio_gs)
            else ""
        )
        url = (
            safe_str(hakka_audio_urls[index])
            if index < len(hakka_audio_urls)
            else ""
        )
        option_audio_present_count += int(bool(gs or url))

    lookup_fields = lookup_index_fields(current_payload)
    search_values = [
        hanji,
        hakka,
        mandarin,
        *[safe_str(value) for value in hakka_options],
        *[safe_str(value) for value in meaning_options],
    ]

    distractor_topics = []
    for field_name in (
        "hakka_option_categories",
        "meaning_option_categories",
    ):
        values = options.get(field_name, [])
        if isinstance(values, list):
            for category_group in values:
                if isinstance(category_group, Mapping):
                    categories = category_group.get(
                        "categories",
                        [],
                    )
                elif isinstance(category_group, list):
                    categories = category_group
                else:
                    categories = []

                if isinstance(categories, list):
                    for topic in categories:
                        topic = safe_str(topic)
                        if topic and topic != small:
                            distractor_topics.append(topic)

    return {
        "index_version": 2,
        "question_id": question_id,
        "import_key": safe_str(row.get("import_key")),
        "language_key": language_key,
        "language_code": language_code,
        "language_name": language_name,
        "bank_root": bank_root,
        "question_type": question_collection,
        "source_question_type": (
            safe_str(row.get("question_type"))
            or "listen_choice"
        ),
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "difficulty": safe_int(
            current_payload.get("difficulty", 2),
            2,
        ),
        "big_category": big,
        "small_category": small,
        "source_path": source_path,
        "target_lex_id": target_lex_id,
        "target_sense_id": target_sense_id,
        "hanji": hanji,
        "hakka": hakka,
        "mandarin": mandarin,
        "search_hanji": normalize_search_text(hanji),
        "search_hakka": normalize_search_text(hakka),
        "search_mandarin": normalize_search_text(mandarin),
        "search_blob": normalize_search_text(" ".join(search_values)),
        "search_terms": build_search_terms(
            *search_values,
            question_id,
        ),
        "sort_key": (
            f"{lesson_order:06d}|"
            f"{question_collection}|"
            f"{seq:08d}"
        ),
        "audio_filename": safe_str(
            lex.get("filename")
            or lex.get("audio_name")
        ),
        "audio_present": bool(
            lex.get("audio")
            or lex.get("audio_url")
        ),
        "option_count": (
            len(hakka_options)
            + len(meaning_options)
        ),
        "option_audio_present_count": (
            option_audio_present_count
        ),
        "option_audio_missing_count": max(
            len(hakka_options)
            - option_audio_present_count,
            0,
        ),
        "distractor_source_rule": safe_str(
            options.get("distractor_source_rule")
        ),
        "distractor_topics": sorted(set(distractor_topics)),
        "other_topic_distractors_valid": True,
        "hakka_length_diffs": options.get(
            "hakka_length_diffs",
            [],
        ),
        "meaning_length_diffs": options.get(
            "meaning_length_diffs",
            [],
        ),
        **lookup_fields,
        "status": status,
        "published": published,
        "deleted": deleted,
        "manual_override": manual_override,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


def load_existing_lesson_questions(collection_ref):
    by_import_key: Dict[
        str,
        Tuple[Any, Dict[str, Any]],
    ] = {}
    by_signature: Dict[
        str,
        Tuple[Any, Dict[str, Any]],
    ] = {}
    max_seq = 0

    for snapshot in stream_collection_with_retry(collection_ref, label="讀取既有 ListenChoice 題目"):
        document = snapshot.to_dict() or {}
        import_key = safe_str(
            document.get("import_key")
        )
        if import_key:
            by_import_key[import_key] = (
                snapshot.reference,
                document,
            )

        signature = existing_source_signature(document)
        if signature:
            by_signature.setdefault(
                signature,
                (
                    snapshot.reference,
                    document,
                ),
            )

        max_seq = max(
            max_seq,
            extract_seq(snapshot.id, document),
        )

    return by_import_key, by_signature, max_seq



# =========================================================
# Firestore 安全批次提交
# =========================================================
def is_batch_too_big_error(exc: Exception) -> bool:
    """判斷是否為 Firestore 單次 Commit 請求過大的錯誤。"""
    message = str(exc).lower()
    message_match = any(
        fragment in message
        for fragment in (
            "transaction too big",
            "request too large",
            "request payload size exceeds",
            "maximum request size",
        )
    )

    if InvalidArgument is None:
        return message_match

    return isinstance(exc, InvalidArgument) and message_match


def commit_set_operations(
    db,
    operations: Sequence[Tuple[Any, Mapping[str, Any], bool]],
    *,
    label: str = "",
) -> None:
    """
    Commit Firestore set operations safely.

    - Oversized requests are split immediately.
    - Retryable 503/504/gRPC failures are retried with exponential backoff.
    - If a multi-write batch times out twice, it is split into smaller batches so
      one slow Firestore commit does not abort the whole uploader.
    """
    if not operations:
        return

    prefix = f"{label}：" if label else ""

    def split_and_retry(reason: str) -> None:
        if len(operations) <= 1:
            raise RuntimeError(reason)
        midpoint = len(operations) // 2
        if len(operations) >= 4 and midpoint % 2 == 1:
            midpoint -= 1
        if midpoint <= 0:
            midpoint = 1

        left = operations[:midpoint]
        right = operations[midpoint:]
        print(
            f"   ⚠️ {prefix}{len(operations)} 次寫入{reason}；"
            f"自動拆成 {len(left)} + {len(right)} 次重試"
        )
        commit_set_operations(db, left, label=label)
        commit_set_operations(db, right, label=label)

    for attempt in range(FIRESTORE_MAX_ATTEMPTS):
        batch = db.batch()
        for document_ref, document_data, merge in operations:
            batch.set(document_ref, dict(document_data), merge=merge)

        try:
            batch.commit()
            return
        except Exception as exc:
            if is_batch_too_big_error(exc):
                if len(operations) <= 1:
                    raise
                split_and_retry("的資料量過大")
                return

            if not is_transient_firestore_error(exc):
                raise

            # Large batches that time out repeatedly are more reliable when split.
            if len(operations) > 1 and attempt >= 1:
                split_and_retry("連續遇到 Firestore 暫時性逾時")
                return

            if attempt >= FIRESTORE_MAX_ATTEMPTS - 1:
                raise

            delay = _firestore_retry_delay(attempt)
            print(
                f"   ⚠️ {prefix}Firestore 暫時性寫入錯誤 "
                f"({type(exc).__name__}: {exc})；{delay} 秒後重試 "
                f"[{attempt + 2}/{FIRESTORE_MAX_ATTEMPTS}]"
            )
            time.sleep(delay)


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "上傳 Listen Choice 至 hakka_lesson，"
            "並同步建立後台索引。"
        )
    )

    parser.add_argument(
        "--service-account",
        default=SERVICE_ACCOUNT_JSON,
    )
    parser.add_argument(
        "--src-root",
        default=DEFAULT_SRC_ROOT,
    )
    parser.add_argument(
        "--word-audio-manifest",
        default=DEFAULT_WORD_AUDIO_MANIFEST,
    )
    parser.add_argument(
        "--lesson-map",
        default="",
    )

    parser.add_argument(
        "--bank-root",
        default=DEFAULT_BANK_ROOT,
    )
    parser.add_argument(
        "--question-collection",
        default=DEFAULT_QUESTION_COLLECTION,
    )
    parser.add_argument(
        "--admin-index-collection",
        default=DEFAULT_ADMIN_INDEX_COLLECTION,
    )
    parser.add_argument(
        "--lesson-index-collection",
        default=DEFAULT_LESSON_INDEX_COLLECTION,
    )
    parser.add_argument(
        "--catalog-collection",
        default=DEFAULT_CATALOG_COLLECTION,
    )

    parser.add_argument(
        "--language-key",
        default=DEFAULT_LANGUAGE_KEY,
    )
    parser.add_argument(
        "--language-code",
        default=DEFAULT_LANGUAGE_CODE,
    )
    parser.add_argument(
        "--language-name",
        default=DEFAULT_LANGUAGE_NAME,
    )

    parser.add_argument(
        "--include-big",
        nargs="*",
        default=[],
    )
    parser.add_argument(
        "--include-small",
        nargs="*",
        default=[],
    )
    parser.add_argument(
        "--include-lesson",
        nargs="*",
        default=[],
    )
    parser.add_argument(
        "--exclude-big",
        nargs="*",
        default=[],
    )
    parser.add_argument(
        "--exclude-small",
        nargs="*",
        default=[],
    )
    parser.add_argument(
        "--batch-writes",
        "--batch-size",
        dest="batch_writes",
        type=int,
        default=DEFAULT_BATCH_WRITE_LIMIT,
        help=(
            "Firestore 每次 commit 的目標寫入次數；每題會寫入正式題目與"
            "後台索引共 2 次。預設 400；若資料總量超過 Firestore 限制，"
            "程式會自動拆半重試。--batch-size 保留為相容別名。"
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
    )
    args = parser.parse_args()

    if not 2 <= args.batch_writes <= 400:
        raise ValueError(
            "--batch-writes 必須介於 2 到 400；每題會雙寫 2 次"
        )

    if safe_str(args.bank_root) == "tw_lesson":
        raise ValueError(
            "安全中止：這支 Listen Choice uploader "
            "不允許寫入 tw_lesson"
        )

    src_root = Path(args.src_root)
    if not src_root.exists():
        raise FileNotFoundError(
            f"找不到來源資料夾：{src_root}"
        )

    csv_files = find_csv_files(src_root)
    if not csv_files:
        raise FileNotFoundError(
            f"{src_root} 內找不到可上傳 CSV"
        )

    rows, validation_errors = read_question_rows(
        csv_files=csv_files,
        include_big=set(args.include_big),
        include_small=set(args.include_small),
        exclude_big=set(args.exclude_big),
        exclude_small=set(args.exclude_small),
    )

    if validation_errors:
        error_path = (
            src_root
            / "_listen_upload_validation_errors.json"
        )
        error_path.write_text(
            json.dumps(
                validation_errors,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(
            f"⚠️ 上傳前排除 {len(validation_errors)} 題："
            f"{error_path}"
        )

    if not rows:
        print("⚠️ 篩選及驗證後沒有 Listen Choice 題目。")
        return

    lesson_map = load_lesson_order_map(args.lesson_map)
    include_lesson_orders = parse_lesson_filters(
        args.include_lesson
    )
    word_audio_manifest = load_json_file(
        Path(args.word_audio_manifest)
    )
    big_to_group, small_to_section = build_indices()

    grouped_rows: Dict[
        str,
        List[Dict[str, Any]],
    ] = defaultdict(list)
    skipped_unknown: Dict[str, int] = defaultdict(int)

    for row in rows:
        small = safe_str(row.get("small_category"))
        lesson_order = lesson_map.get(small)

        if lesson_order is None:
            skipped_unknown[small or "（空白）"] += 1
            continue

        if (
            include_lesson_orders
            and lesson_order not in include_lesson_orders
        ):
            continue

        grouped_rows[
            f"lesson{lesson_order}"
        ].append(row)

    if skipped_unknown:
        print("\n⚠️ 略過沒有 lesson 對照的分類：")
        for category, count in sorted(
            skipped_unknown.items()
        ):
            print(f"   {category!r}: {count} 筆")

    if not grouped_rows:
        print("⚠️ 指定條件下沒有可上傳 Listen Choice 題目。")
        return

    for values in grouped_rows.values():
        values.sort(
            key=lambda item: safe_str(
                item.get("import_key")
            )
        )

    selected_count = sum(
        len(values)
        for values in grouped_rows.values()
    )

    print("==> Listen Choice CSV：")
    for path in csv_files:
        print(f"   {path}")

    print("\n==> 新遊戲題庫：")
    print(
        f"   {args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print(
        f"==> 後台索引："
        f"{args.admin_index_collection}/{{index_id}}"
    )
    print(
        f"==> Lesson 摘要："
        f"{args.lesson_index_collection}"
    )
    print(
        f"==> 題型 Catalog："
        f"{args.catalog_collection}"
    )
    print(
        "==> 所有干擾項必須來自其他小分類，"
        "並由產生器依字數接近程度選取。"
    )
    print("==> 舊 tw_lesson 不會被寫入。")
    print(f"==> 題目數：{selected_count}")
    print(
        f"==> Firestore 每批最多寫入：{args.batch_writes} 次"
        "（每題 2 次；若總資料量過大會自動拆半）"
    )

    if args.dry_run:
        shown = 0
        errors: List[Dict[str, Any]] = []

        for lesson_id in sorted(
            grouped_rows,
            key=lambda value: int(
                value.replace("lesson", "")
            ),
        ):
            lesson_order = int(
                lesson_id.replace("lesson", "")
            )

            for seq, row in enumerate(
                grouped_rows[lesson_id],
                start=1,
            ):
                big = safe_str(
                    row.get("big_category")
                )
                small = safe_str(
                    row.get("small_category")
                )
                question_id = (
                    f"{lesson_id}-{seq}"
                )

                try:
                    payload = build_game_payload(
                        row=row,
                        word_audio_manifest=(
                            word_audio_manifest
                        ),
                        question_id=question_id,
                        lesson_id=lesson_id,
                        lesson_order=lesson_order,
                        seq=seq,
                        group_id=(
                            f"group-"
                            f"{big_to_group.get(big, 0)}"
                        ),
                        section_id=(
                            f"s"
                            f"{small_to_section.get(small, 0)}"
                        ),
                        question_collection=(
                            args.question_collection
                        ),
                    )

                    if shown < 12:
                        options = payload["options"]
                        hakka_preview = " / ".join(
                            f"{hanji}＝{hakka}"
                            for hanji, hakka in zip(
                                options["hakka_hanji"],
                                options["hakka"],
                            )
                        )
                        meaning_preview = " / ".join(
                            options["meaning_options"]
                        )
                        print(
                            f"   [DRY] "
                            f"{firestore_lesson_path(args.bank_root, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/"
                            f"{args.question_collection}/"
                            f"{question_id}  "
                            f"{payload['lex']['hanji']}｜"
                            f"客語標音：{hakka_preview}｜"
                            f"義項：{meaning_preview}"
                        )
                        shown += 1

                except Exception as exc:
                    errors.append({
                        "import_key": safe_str(
                            row.get("import_key")
                        ),
                        "lesson_id": lesson_id,
                        "error": str(exc),
                    })

        if selected_count > shown:
            print("   ...其餘題目省略")

        if errors:
            error_path = (
                src_root
                / "_listen_dry_run_errors.json"
            )
            error_path.write_text(
                json.dumps(
                    errors,
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(
                f"⚠️ Dry run 驗證失敗 {len(errors)} 題："
                f"{error_path}"
            )
        else:
            print(
                "✅ Listen Choice 格式、其他主題來源"
                "及選項唯一性驗證通過。"
            )

        print(
            "✅ Dry run 完成，未連線 Firebase、"
            "未寫入任何資料。"
        )
        return

    print("\n🔌 連線 Firebase...")
    db = ensure_firestore(args.service_account)
    admin_index_ref = db.collection(
        args.admin_index_collection
    )

    pending_writes: List[
        Tuple[Any, Mapping[str, Any], bool]
    ] = []

    created = 0
    updated = 0
    legacy_matched = 0
    manual_preserved = 0
    successful = 0

    errors: List[Dict[str, Any]] = []
    lesson_stats: Dict[str, Dict[str, Any]] = {}
    catalog_stats: Dict[
        Tuple[str, str],
        Dict[str, Any],
    ] = {}

    lesson_ids = sorted(
        grouped_rows,
        key=lambda value: int(
            value.replace("lesson", "")
        ),
    )

    for lesson_id in lesson_ids:
        lesson_order = int(
            lesson_id.replace("lesson", "")
        )
        collection_ref = (
            lesson_doc_ref(db, args.bank_root, lesson_id)
            .collection(args.question_collection)
        )

        print(
            f"==> {lesson_id}/"
            f"{args.question_collection} "
            f"({len(grouped_rows[lesson_id])} 題)"
        )

        (
            by_import_key,
            by_signature,
            max_seq,
        ) = load_existing_lesson_questions(
            collection_ref
        )

        for row in grouped_rows[lesson_id]:
            import_key = safe_str(
                row.get("import_key")
            )
            signature = row_source_signature(row)

            existing_pair = (
                by_import_key.get(import_key)
            )
            matched_legacy = False

            if existing_pair is None:
                existing_pair = (
                    by_signature.get(signature)
                )
                matched_legacy = (
                    existing_pair is not None
                )

            if existing_pair:
                game_ref, existing_document = (
                    existing_pair
                )
                question_id = game_ref.id
                seq = extract_seq(
                    question_id,
                    existing_document,
                )

                if seq <= 0:
                    max_seq += 1
                    seq = max_seq

                if matched_legacy:
                    legacy_matched += 1

            else:
                max_seq += 1
                seq = max_seq
                question_id = (
                    f"{lesson_id}-{seq}"
                )
                game_ref = (
                    collection_ref.document(question_id)
                )
                existing_document = None

            big = safe_str(
                row.get("big_category")
            )
            small = safe_str(
                row.get("small_category")
            )

            try:
                source_payload = build_game_payload(
                    row=row,
                    word_audio_manifest=(
                        word_audio_manifest
                    ),
                    question_id=question_id,
                    lesson_id=lesson_id,
                    lesson_order=lesson_order,
                    seq=seq,
                    group_id=(
                        f"group-"
                        f"{big_to_group.get(big, 0)}"
                    ),
                    section_id=(
                        f"s"
                        f"{small_to_section.get(small, 0)}"
                    ),
                    question_collection=(
                        args.question_collection
                    ),
                )

                game_patch = build_game_document_patch(
                    row=row,
                    payload=source_payload,
                    question_id=question_id,
                    bank_root=args.bank_root,
                    question_collection=(
                        args.question_collection
                    ),
                    language_key=args.language_key,
                    language_code=args.language_code,
                    language_name=args.language_name,
                    existing=existing_document,
                )

                manual_override = bool(
                    (existing_document or {}).get(
                        "manual_override",
                        False,
                    )
                )

                current_payload = (
                    current_payload_for_index(
                        source_payload,
                        existing_document,
                    )
                )

                index_id = safe_doc_id(
                    args.language_key,
                    args.question_collection,
                    question_id,
                )
                index_ref = admin_index_ref.document(
                    index_id
                )

                index_document = (
                    build_admin_index_document(
                        row=row,
                        source_payload=source_payload,
                        current_payload=current_payload,
                        question_id=question_id,
                        source_path=game_ref.path,
                        bank_root=args.bank_root,
                        question_collection=(
                            args.question_collection
                        ),
                        language_key=args.language_key,
                        language_code=args.language_code,
                        language_name=args.language_name,
                        manual_override=manual_override,
                    )
                )

                lesson_stat = lesson_stats.setdefault(
                    lesson_id,
                    {
                        "lesson_order": lesson_order,
                        "bigs": set(),
                        "smalls": set(),
                        "count": 0,
                        "published": 0,
                        "audio_missing": 0,
                        "lookup_missing": 0,
                    },
                )
                catalog_stat = (
                    catalog_stats.setdefault(
                        (
                            lesson_id,
                            args.question_collection,
                        ),
                        {
                            "lesson_order": lesson_order,
                            "bigs": set(),
                            "smalls": set(),
                            "pairs": set(),
                            "count": 0,
                            "published": 0,
                            "audio_missing": 0,
                            "lookup_missing": 0,
                        },
                    )
                )

                big_value = safe_str(
                    index_document.get(
                        "big_category"
                    )
                )
                small_value = safe_str(
                    index_document.get(
                        "small_category"
                    )
                )

                for stat in (
                    lesson_stat,
                    catalog_stat,
                ):
                    if big_value:
                        stat["bigs"].add(big_value)
                    if small_value:
                        stat["smalls"].add(
                            small_value
                        )

                    stat["count"] += 1
                    stat["published"] += int(
                        bool(
                            index_document.get(
                                "published"
                            )
                        )
                    )
                    stat["audio_missing"] += int(
                        not bool(
                            index_document.get(
                                "audio_present"
                            )
                        )
                    )
                    stat["lookup_missing"] += int(
                        not bool(
                            index_document.get(
                                "lookup_present"
                            )
                        )
                    )

                if big_value or small_value:
                    catalog_stat["pairs"].add(
                        f"{big_value}|||{small_value}"
                    )

            except Exception as exc:
                errors.append({
                    "import_key": import_key,
                    "question_id": question_id,
                    "lesson_id": lesson_id,
                    "error": str(exc),
                })
                continue

            pending_writes.append(
                (game_ref, game_patch, True)
            )
            pending_writes.append(
                (index_ref, index_document, True)
            )
            successful += 1

            if existing_document is None:
                created += 1
            else:
                updated += 1
                if manual_override:
                    manual_preserved += 1

            virtual_document = {
                **(existing_document or {}),
                **game_patch,
            }
            by_import_key[import_key] = (
                game_ref,
                virtual_document,
            )
            by_signature[signature] = (
                game_ref,
                virtual_document,
            )

            if len(pending_writes) >= args.batch_writes:
                commit_set_operations(
                    db,
                    pending_writes,
                    label=(
                        f"{lesson_id}/"
                        f"{args.question_collection}"
                    ),
                )
                pending_writes = []
                print(
                    f"   已完成 "
                    f"{successful}/{selected_count} 題"
                )

    if pending_writes:
        commit_set_operations(
            db,
            pending_writes,
            label="最後一批題目",
        )

    summary_operations: List[
        Tuple[Any, Mapping[str, Any], bool]
    ] = []

    for lesson_id, stat in lesson_stats.items():
        lesson_ref = (
            db.collection(
                args.lesson_index_collection
            )
            .document(
                safe_doc_id(
                    args.language_key,
                    lesson_id,
                )
            )
        )

        lesson_patch = {
            "language_key": args.language_key,
            "language_code": args.language_code,
            "language_name": args.language_name,
            "bank_root": args.bank_root,
            "lesson_id": lesson_id,
            "lesson_order": stat["lesson_order"],
            "big_categories": firestore.ArrayUnion(
                sorted(stat["bigs"])
            ),
            "small_categories": firestore.ArrayUnion(
                sorted(stat["smalls"])
            ),
            "question_type_counts": {
                args.question_collection: (
                    stat["count"]
                ),
            },
            "question_type_labels": {
                args.question_collection: "聽音選擇題",
            },
            "published_counts": {
                args.question_collection: (
                    stat["published"]
                ),
            },
            "audio_missing_counts": {
                args.question_collection: (
                    stat["audio_missing"]
                ),
            },
            "lookup_missing_counts": {
                args.question_collection: (
                    stat["lookup_missing"]
                ),
            },
            "updated_at": firestore.SERVER_TIMESTAMP,
        }

        summary_operations.append(
            (lesson_ref, lesson_patch, True)
        )

    for (
        lesson_id,
        question_type,
    ), stat in catalog_stats.items():
        catalog_ref = (
            db.collection(
                args.catalog_collection
            )
            .document(
                safe_doc_id(
                    args.language_key,
                    lesson_id,
                    question_type,
                )
            )
        )

        catalog_patch = {
            "language_key": args.language_key,
            "language_code": args.language_code,
            "language_name": args.language_name,
            "bank_root": args.bank_root,
            "lesson_id": lesson_id,
            "lesson_order": stat["lesson_order"],
            "question_type": question_type,
            "question_type_label": "聽音選擇題",
            "big_categories": sorted(
                stat["bigs"]
            ),
            "small_categories": sorted(
                stat["smalls"]
            ),
            "category_pairs": sorted(
                stat["pairs"]
            ),
            "total_count": stat["count"],
            "published_count": stat["published"],
            "audio_missing_count": (
                stat["audio_missing"]
            ),
            "lookup_missing_count": (
                stat["lookup_missing"]
            ),
            "updated_at": firestore.SERVER_TIMESTAMP,
        }

        summary_operations.append(
            (catalog_ref, catalog_patch, True)
        )

    if summary_operations:
        commit_set_operations(
            db,
            summary_operations,
            label="摘要索引",
        )

    bank_meta_doc = (
        bank_meta_ref(db, args.bank_root)
    )
    bank_meta_doc.set(
        {
            "bank_root": args.bank_root,
            "language_key": args.language_key,
            "language_code": args.language_code,
            "language_name": args.language_name,
            "question_collections": {
                args.question_collection: True,
            },
            "admin_index_collection": (
                args.admin_index_collection
            ),
            "last_import_question_type": (
                args.question_collection
            ),
            "last_import_success_count": successful,
            "last_import_error_count": len(errors),
            "updated_at": firestore.SERVER_TIMESTAMP,
        },
        merge=True,
    )

    if errors:
        error_path = (
            src_root
            / "_listen_upload_errors.json"
        )
        error_path.write_text(
            json.dumps(
                errors,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(
            f"⚠️ 有 {len(errors)} 題未上傳："
            f"{error_path}"
        )

    print("\n✅ Listen Choice 上傳完成")
    print(f"   新增：{created}")
    print(f"   更新：{updated}")
    print(
        f"   舊文件內容簽章配對："
        f"{legacy_matched}"
    )
    print(
        f"   保留後台人工內容："
        f"{manual_preserved}"
    )
    print(f"   成功：{successful}")
    print(f"   失敗：{len(errors)}")
    print(
        f"   遊戲路徑："
        f"{args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/"
        f"{{question_id}}"
    )
    print(
        f"   後台索引："
        f"{args.admin_index_collection}"
    )
    print(
        f"   Lesson 摘要："
        f"{args.lesson_index_collection}"
    )
    print(
        f"   題型 Catalog："
        f"{args.catalog_collection}"
    )


if __name__ == "__main__":
    main()
