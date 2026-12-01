# -*- coding: utf-8 -*-
"""
upload_speak_by_cat_v2.py

用途
----
將 speak/<大分類>/<小分類>.csv 上傳到新版語言專屬題庫，
並同步建立題庫後台索引、Lesson 摘要與題型 Catalog。

客語預設遊戲路徑：
    hakka_lesson/lesson15/speak/lesson15-1

後台索引：
    question_admin_index_v1_hakka_{dialect}/hakka__speak__lesson15-1

Lesson 摘要：
    question_admin_lesson_index_v1_hakka_{dialect}/hakka__lesson15

題型 Catalog：
    question_admin_catalog_v1_hakka_{dialect}/hakka__lesson15__speak

設計原則
--------
1. 完全不寫入舊的 tw_lesson。
2. 保留 Speak 遊戲端原本的 lex / example / content 格式。
3. 每題同步寫入 question_admin_index_v1。
4. 同一 import_key 重新匯入時沿用原 question_id。
5. 舊 Speak 文件沒有 import_key 時，會用內容簽章嘗試對回原文件。
6. manual_override=true 時不覆蓋正式遊戲內容，只更新 source_snapshot。
7. 重新匯入時保留 lookup、lookup_v1、lookup_v2，以及既有擴充欄位。
8. 預設只允許例句漢字數 4～20 字；只計 CJK，標點和空白不算。
9. Dry run 不連線 Firebase。
10. 可用 --include-lesson 15 只處理 lesson15。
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
from typing import (
    Any,
    Dict,
    Iterable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Tuple,
)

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
# 預設設定
# =========================================================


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


SERVICE_ACCOUNT_JSON = (
    "taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json"
)

DEFAULT_SRC_ROOT = "speak"
DEFAULT_SENTENCE_AUDIO_MANIFEST = "sentence_audio_manifest.json"
DEFAULT_WORD_AUDIO_MANIFEST = "words_audio_manifest.json"

DEFAULT_BANK_ROOT = "hakka_lesson"
DEFAULT_QUESTION_COLLECTION = "speak"

DEFAULT_ADMIN_INDEX_COLLECTION = "question_admin_index_v1"
DEFAULT_LESSON_INDEX_COLLECTION = "question_admin_lesson_index_v1"
DEFAULT_CATALOG_COLLECTION = "question_admin_catalog_v1"

DEFAULT_LANGUAGE_KEY = "hakka"
DEFAULT_LANGUAGE_CODE = "hak-TW"
DEFAULT_LANGUAGE_NAME = "客語"

DEFAULT_MIN_EX_HANJI = 4
DEFAULT_MAX_EX_HANJI = 20
DEFAULT_BATCH_WRITE_LIMIT = 400

GAME_DOCUMENT_VERSION = 2
SOURCE_SCHEMA_VERSION = "2"


from hakka_common import load_category_map, default_lesson_map, lesson_doc_ref, bank_meta_ref, firestore_lesson_path
CATEGORY_MAP = load_category_map()


LESSON_ORDER_BY_SMALL = default_lesson_map()


REQUIRED_COLUMNS = {
    "lex_id",
    "sense_id",
    "lex_hanji",
    "lex_hakka",
    "lex_audio",
    "ex_hanji",
    "ex_hakka",
    "ex_huayu",
    "ex_audio",
    "target_tokens",
    "token_hanji",
    "token_lex_ids",
    "token_audio",
    "big_category",
    "small_category",
}


_CJK_RE = re.compile(
    r"[\u3400-\u4DBF\u4E00-\u9FFF"
    r"\uF900-\uFAFF"
    r"\U00020000-\U0002A6DF"
    r"\U0002A700-\U0002B73F"
    r"\U0002B740-\U0002B81F"
    r"\U0002B820-\U0002CEAF"
    r"\U0002CEB0-\U0002EBEF"
    r"\U00030000-\U0003134F"
    r"]"
)


# =========================================================
# 一般工具
# =========================================================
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


def strip_bracket_notes(value: Any) -> str:
    text = safe_str(value)
    text = re.sub(r"【[^】]*】", "", text)
    text = re.sub(r"\[[^\]]*\]", "", text)
    return " ".join(text.split()).strip()


def normalize_search_text(value: Any) -> str:
    text = unicodedata.normalize("NFC", safe_str(value)).lower()
    text = (
        text.replace("’", "'")
        .replace("‘", "'")
        .replace("`", "'")
        .replace("–", "-")
        .replace("—", "-")
    )
    return re.sub(r"\s+", " ", text).strip()


def build_search_terms(
    *values: Any,
    max_terms: int = 350,
) -> List[str]:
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
            word
            for word in re.split(
                r"[\s\-_/，。！？、；：,.!?;:()\[\]{}]+",
                text,
            )
            if word
        ]

        for word in words:
            add(word)

        for width in (2, 3):
            for start in range(0, len(words) - width + 1):
                add(" ".join(words[start:start + width]))

    return terms


def safe_doc_id(*parts: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", "__".join(parts))


def safe_index_id(
    language_key: str,
    question_collection: str,
    question_id: str,
) -> str:
    return safe_doc_id(
        language_key,
        question_collection,
        question_id,
    )


def han_char_count(value: Any) -> int:
    return len(_CJK_RE.findall(safe_str(value)))


def parse_json_list(
    value: Any,
    field_name: str,
) -> List[str]:
    if isinstance(value, list):
        return [safe_str(item) for item in value]

    text = safe_str(value)
    if not text:
        return []

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{field_name} 不是合法 JSON 陣列：{text[:120]}"
        ) from exc

    if not isinstance(parsed, list):
        raise ValueError(f"{field_name} 必須是 JSON 陣列")

    # 空字串必須保留，因為人工設定為不可查的 token 會使用 ""。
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
            raise ValueError(
                f"lesson map 序號錯誤：{name}={order!r}"
            ) from exc

        if not name or number <= 0:
            raise ValueError(
                f"lesson map 內容錯誤：{small_category!r}={order!r}"
            )

        result[name] = number

    return result


def parse_lesson_filters(values: Sequence[str]) -> Set[int]:
    result: Set[int] = set()

    for raw in values or []:
        text = safe_str(raw).lower()
        if not text:
            continue

        match = re.fullmatch(r"(?:lesson)?(\d+)", text)
        if not match:
            raise ValueError(
                f"lesson 格式錯誤：{raw!r}；請使用 15 或 lesson15"
            )

        number = int(match.group(1))
        if number <= 0:
            raise ValueError(f"lesson 必須大於 0：{raw!r}")

        result.add(number)

    return result


def audio_manifest_lookup(
    filename: Any,
    manifest: Mapping[str, Any],
) -> Dict[str, Any]:
    name = safe_str(filename)
    if not name:
        return {
            "name": "",
            "gs": "",
            "url": "",
            "present": False,
        }

    stem = Path(name).stem.lower()
    raw = manifest.get(stem, {})
    if not isinstance(raw, Mapping):
        raw = {}

    gs = safe_str(raw.get("gs"))
    url = safe_str(raw.get("url"))

    return {
        "name": name,
        "gs": gs,
        "url": url,
        "present": bool(gs or url),
    }


def ensure_firestore(service_account_path: str):
    if firebase_admin is None or credentials is None or firestore is None:
        raise RuntimeError(
            "尚未安裝 firebase-admin，請先執行："
            "pip install firebase-admin"
        )

    if not firebase_admin._apps:
        credential = credentials.Certificate(service_account_path)
        firebase_admin.initialize_app(credential)

    return firestore.client()


def extract_seq(
    question_id: str,
    document: Mapping[str, Any],
) -> int:
    seq = safe_int(document.get("seq"), 0)
    if seq > 0:
        return seq

    match = re.search(r"-(\d+)$", question_id)
    return int(match.group(1)) if match else 0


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


# =========================================================
# CSV 與穩定來源識別
# =========================================================
def find_csv_files(src_root: Path) -> List[Path]:
    return sorted(
        path
        for path in src_root.rglob("*.csv")
        if not path.name.startswith("_")
        and "_gui_backups" not in path.parts
    )


def source_signature_from_values(
    lex_id: Any,
    sense_id: Any,
    ex_hanji: Any,
    ex_hakka: Any,
    ex_audio: Any,
    small_category: Any,
) -> str:
    parts = [
        normalize_search_text(lex_id),
        normalize_search_text(sense_id),
        normalize_search_text(strip_bracket_notes(ex_hanji)),
        normalize_search_text(strip_bracket_notes(ex_hakka)),
        normalize_search_text(Path(safe_str(ex_audio)).stem),
        normalize_search_text(small_category),
    ]

    return "|".join(parts)


def row_source_signature(row: Mapping[str, Any]) -> str:
    return source_signature_from_values(
        row.get("lex_id"),
        row.get("sense_id"),
        row.get("ex_hanji"),
        row.get("ex_hakka"),
        row.get("ex_audio"),
        row.get("small_category"),
    )


def existing_source_signature(document: Mapping[str, Any]) -> str:
    lex = document.get("lex", {})
    if not isinstance(lex, Mapping):
        lex = {}

    example = document.get("example", {})
    if not isinstance(example, Mapping):
        example = {}

    return source_signature_from_values(
        document.get("target_lex_id") or lex.get("id"),
        document.get("target_sense_id") or lex.get("sense_id"),
        example.get("hanji"),
        example.get("hakka"),
        example.get("filename"),
        document.get("small_category"),
    )


def deterministic_import_key(row: Mapping[str, Any]) -> str:
    supplied = safe_str(row.get("import_key"))
    if supplied:
        return supplied

    signature = row_source_signature(row)
    digest = hashlib.sha1(
        signature.encode("utf-8")
    ).hexdigest()[:24]

    return f"speak_{digest}"


def deterministic_source_example_id(
    row: Mapping[str, Any],
) -> str:
    supplied = safe_str(row.get("source_example_id"))
    if supplied:
        return supplied

    digest = hashlib.sha1(
        row_source_signature(row).encode("utf-8")
    ).hexdigest()[:24]

    return f"speak_ex_{digest}"


def read_question_rows(
    csv_files: Sequence[Path],
    include_big: Set[str],
    include_small: Set[str],
    exclude_big: Set[str],
    exclude_small: Set[str],
    min_ex_hanji: int,
    max_ex_hanji: int,
) -> Tuple[List[Dict[str, str]], int]:
    rows: List[Dict[str, str]] = []
    seen_import_keys: Set[str] = set()
    skipped_length = 0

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
            item = {
                column: safe_str(row.get(column))
                for column in dataframe.columns
            }

            big = safe_str(item.get("big_category"))
            small = safe_str(item.get("small_category"))

            if include_big and big not in include_big:
                continue
            if include_small and small not in include_small:
                continue
            if big in exclude_big or small in exclude_small:
                continue

            count = han_char_count(item.get("ex_hanji"))

            if min_ex_hanji > 0 and count < min_ex_hanji:
                skipped_length += 1
                continue

            if max_ex_hanji > 0 and count > max_ex_hanji:
                skipped_length += 1
                continue

            import_key = deterministic_import_key(item)
            if import_key in seen_import_keys:
                continue

            item["import_key"] = import_key
            item["source_example_id"] = (
                deterministic_source_example_id(item)
            )
            item["schema_version"] = (
                safe_str(item.get("schema_version"))
                or SOURCE_SCHEMA_VERSION
            )
            item["question_type"] = (
                safe_str(item.get("question_type"))
                or "speak_example"
            )
            item["status"] = (
                safe_str(item.get("status"))
                or "active"
            )
            item["_source_csv"] = str(csv_path)
            item["_source_row"] = str(row_number + 2)

            seen_import_keys.add(import_key)
            rows.append(item)

    return rows, skipped_length


# =========================================================
# Speak 文件內容
# =========================================================
def validate_token_arrays(
    target_tokens: List[str],
    token_hanji: List[str],
    token_lex_ids: List[str],
    token_audio: List[str],
) -> None:
    lengths = {
        len(target_tokens),
        len(token_hanji),
        len(token_lex_ids),
        len(token_audio),
    }

    if len(lengths) != 1:
        raise ValueError(
            "Speak token 陣列長度不一致："
            f"target_tokens={len(target_tokens)}, "
            f"token_hanji={len(token_hanji)}, "
            f"token_lex_ids={len(token_lex_ids)}, "
            f"token_audio={len(token_audio)}"
        )


def build_game_payload(
    row: Mapping[str, Any],
    sentence_manifest: Mapping[str, Any],
    word_manifest: Mapping[str, Any],
    lesson_id: str,
    lesson_order: int,
    seq: int,
    big: str,
    small: str,
    group_id: str,
    section_id: str,
    question_collection: str,
) -> Dict[str, Any]:
    lex_hanji = strip_bracket_notes(row.get("lex_hanji"))
    lex_hakka = strip_bracket_notes(row.get("lex_hakka"))
    ex_hanji = strip_bracket_notes(row.get("ex_hanji"))
    ex_hakka = strip_bracket_notes(row.get("ex_hakka"))
    ex_mandarin = strip_bracket_notes(row.get("ex_huayu"))

    count = han_char_count(ex_hanji)
    if count < 1:
        raise ValueError("ex_hanji 沒有可用漢字")

    target_tokens = parse_json_list(
        row.get("target_tokens"),
        "target_tokens",
    )
    token_hanji = parse_json_list(
        row.get("token_hanji"),
        "token_hanji",
    )
    token_lex_ids = parse_json_list(
        row.get("token_lex_ids"),
        "token_lex_ids",
    )
    token_audio_names = parse_json_list(
        row.get("token_audio"),
        "token_audio",
    )

    validate_token_arrays(
        target_tokens,
        token_hanji,
        token_lex_ids,
        token_audio_names,
    )

    lex_audio = audio_manifest_lookup(
        row.get("lex_audio"),
        word_manifest,
    )
    example_audio = audio_manifest_lookup(
        row.get("ex_audio"),
        sentence_manifest,
    )

    token_audio_objects: List[Dict[str, Any]] = []
    token_audio_urls: List[str] = []
    token_audio_gs: List[str] = []

    for filename in token_audio_names:
        audio = audio_manifest_lookup(
            filename,
            word_manifest,
        )
        token_audio_objects.append(audio)
        token_audio_urls.append(audio["url"])
        token_audio_gs.append(audio["gs"])

    status = safe_str(row.get("status")) or "active"

    lex_id = safe_str(row.get("lex_id"))
    sense_id = safe_str(row.get("sense_id"))

    return {
        "kind": question_collection,
        "published": status == "active",
        "status": status,
        "version": GAME_DOCUMENT_VERSION,
        "title": f"{small} {seq}",
        "big_category": big,
        "small_category": small,
        "tags": [
            f"topic/{big}",
            f"topic/{small}",
        ],
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "group_id": group_id,
        "section_id": section_id,
        "seq": seq,
        "target_lex_id": lex_id,
        "target_sense_id": sense_id,
        "source_example_id": safe_str(
            row.get("source_example_id")
        ),
        "lex": {
            "id": lex_id,
            "sense_id": sense_id,
            "hanji": lex_hanji,
            "hakka": lex_hakka,
            "audio": lex_audio["gs"],
            "audio_url": lex_audio["url"],
            "filename": lex_audio["name"],
            "audio_present": lex_audio["present"],
        },
        "example": {
            "hanji": ex_hanji,
            "hakka": ex_hakka,
            "mandarin": ex_mandarin,
            "audio": example_audio["gs"],
            "audio_url": example_audio["url"],
            "filename": example_audio["name"],
            "audio_present": example_audio["present"],
            "hanji_char_count": count,
        },
        "content": {
            "sentence_text_hanji": ex_hanji,
            "sentence_text_hakka": ex_hakka,
            "sentence_text_mandarin": ex_mandarin,
            "sentence_audio_gs": example_audio["gs"],
            "sentence_audio_url": example_audio["url"],
            "sentence_audio_filename": example_audio["name"],
            "target_tokens": target_tokens,
            "token_hanji": token_hanji,
            "token_lex_ids": token_lex_ids,
            # 保留舊欄位：原本是音檔名稱陣列。
            "token_audio": token_audio_names,
            # 新增解析後 URL，舊遊戲不使用也不受影響。
            "token_audio_urls": token_audio_urls,
            "token_audio_gs": token_audio_gs,
            "token_audio_objects": token_audio_objects,
            "audio": {
                "lex_gs": lex_audio["gs"],
                "lex_url": lex_audio["url"],
                "ex_gs": example_audio["gs"],
                "ex_url": example_audio["url"],
            },
        },
    }


def merge_map(
    old_value: Any,
    new_value: Any,
) -> Dict[str, Any]:
    result: Dict[str, Any] = {}

    if isinstance(old_value, Mapping):
        result.update(dict(old_value))

    if isinstance(new_value, Mapping):
        result.update(dict(new_value))

    return result


def merge_payload_with_existing_enrichment(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """
    CSV 新資料為主，但保留其他流程補上的欄位。

    特別保留：
    - lookup / lookup_v1 / lookup_v2
    - lex / example / content 內 CSV 未管理的擴充欄位
    """
    merged: Dict[str, Any] = dict(source_payload)

    if not existing:
        return merged

    for map_field in ("lex", "example", "content", "data"):
        old_map = existing.get(map_field)
        new_map = source_payload.get(map_field)

        if isinstance(old_map, Mapping) or isinstance(new_map, Mapping):
            merged[map_field] = merge_map(
                old_map,
                new_map,
            )

    # 即時釋義目前實際可能在頂層 lookup。
    for field_name in ("lookup", "lookup_v1", "lookup_v2"):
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
            or "speak_example"
        ),
        "question_type": question_collection,
        "kind": question_collection,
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

    # manual_override=true 時不覆蓋遊戲內容。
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


def extract_lookup(
    document: Mapping[str, Any],
) -> Mapping[str, Any]:
    candidates = [
        document.get("lookup"),
        document.get("lookup_v2"),
        document.get("lookup_v1"),
    ]

    content = document.get("content", {})
    if isinstance(content, Mapping):
        candidates.append(content.get("lookup"))

    for candidate in candidates:
        if isinstance(candidate, Mapping) and candidate:
            return candidate

    return {}


def lookup_index_fields(
    document: Mapping[str, Any],
) -> Dict[str, Any]:
    lookup = extract_lookup(document)

    zones = lookup.get("zones", [])
    if not isinstance(zones, list):
        zones = []

    errors = lookup.get("errors", [])
    if not isinstance(errors, list):
        errors = []

    lookup_present = bool(lookup) and bool(
        zones
        or lookup.get("tokens")
        or lookup.get("generated_at")
        or lookup.get("enabled") is True
        or safe_str(lookup.get("status"))
        in {"ready", "completed", "pass"}
    )

    lookup_status = safe_str(lookup.get("status"))
    if not lookup_status:
        audit = lookup.get("audit", {})
        if isinstance(audit, Mapping):
            lookup_status = safe_str(audit.get("status"))

    if not lookup_status:
        lookup_status = (
            "ready"
            if lookup_present
            else "not_generated"
        )

    return {
        "lookup_present": lookup_present,
        "lookup_status": lookup_status,
        "lookup_version": (
            lookup.get("version")
            or lookup.get("schema_version")
            or 0
        ),
        "lookup_zone_count": len(zones),
        "lookup_error_count": len(errors),
        "lookup_has_error": len(errors) > 0,
    }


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
    example = current_payload.get("example", {})
    if not isinstance(example, Mapping):
        example = source_payload.get("example", {})

    lex = current_payload.get("lex", {})
    if not isinstance(lex, Mapping):
        lex = source_payload.get("lex", {})

    content = current_payload.get("content", {})
    if not isinstance(content, Mapping):
        content = source_payload.get("content", {})

    hanji = safe_str(example.get("hanji"))
    hakka = safe_str(example.get("hakka"))
    mandarin = safe_str(example.get("mandarin"))

    big = (
        safe_str(current_payload.get("big_category"))
        or safe_str(source_payload.get("big_category"))
    )
    small = (
        safe_str(current_payload.get("small_category"))
        or safe_str(source_payload.get("small_category"))
    )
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

    audio_filename = (
        safe_str(example.get("filename"))
        or safe_str(content.get("sentence_audio_filename"))
    )
    audio_present = bool(
        example.get("audio")
        or example.get("audio_url")
        or content.get("sentence_audio_gs")
        or content.get("sentence_audio_url")
    )

    lookup_fields = lookup_index_fields(
        current_payload
    )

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
            or "speak_example"
        ),
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "big_category": big,
        "small_category": small,
        "source_path": source_path,
        "source_example_id": (
            safe_str(current_payload.get("source_example_id"))
            or safe_str(row.get("source_example_id"))
        ),
        "target_lex_id": (
            safe_str(current_payload.get("target_lex_id"))
            or safe_str(lex.get("id"))
            or safe_str(row.get("lex_id"))
        ),
        "target_sense_id": (
            safe_str(current_payload.get("target_sense_id"))
            or safe_str(lex.get("sense_id"))
            or safe_str(row.get("sense_id"))
        ),
        "hanji": hanji,
        "hakka": hakka,
        "mandarin": mandarin,
        "search_hanji": normalize_search_text(hanji),
        "search_hakka": normalize_search_text(hakka),
        "search_mandarin": normalize_search_text(mandarin),
        "search_blob": normalize_search_text(
            " ".join([hanji, hakka, mandarin])
        ),
        "search_terms": build_search_terms(
            hanji,
            hakka,
            mandarin,
            question_id,
        ),
        "sort_key": (
            f"{lesson_order:06d}|"
            f"{question_collection}|"
            f"{seq:08d}"
        ),
        "hanji_char_count": han_char_count(hanji),
        "audio_filename": audio_filename,
        "audio_present": audio_present,
        "lex_audio_present": bool(
            lex.get("audio")
            or lex.get("audio_url")
        ),
        "token_count": len(
            content.get("target_tokens", [])
            if isinstance(
                content.get("target_tokens"),
                list,
            )
            else []
        ),
        "token_lex_missing_count": sum(
            1
            for value in (
                content.get("token_lex_ids", [])
                if isinstance(
                    content.get("token_lex_ids"),
                    list,
                )
                else []
            )
            if not safe_str(value)
        ),
        "option_count": 0,
        "option_audio_present_count": 0,
        "option_audio_missing_count": 0,
        **lookup_fields,
        "status": status,
        "published": published,
        "deleted": deleted,
        "manual_override": manual_override,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


# =========================================================
# 既有題目與穩定 ID
# =========================================================
def load_existing_lesson_questions(
    collection_ref,
) -> Tuple[
    Dict[str, Tuple[Any, Dict[str, Any]]],
    Dict[str, Tuple[Any, Dict[str, Any]]],
    int,
]:
    by_import_key: Dict[
        str,
        Tuple[Any, Dict[str, Any]],
    ] = {}
    by_signature: Dict[
        str,
        Tuple[Any, Dict[str, Any]],
    ] = {}
    max_seq = 0

    for snapshot in stream_collection_with_retry(collection_ref, label="讀取既有 Speak 題目"):
        document = snapshot.to_dict() or {}

        import_key = safe_str(
            document.get("import_key")
        )
        if import_key:
            by_import_key[import_key] = (
                snapshot.reference,
                document,
            )

        signature = existing_source_signature(
            document
        )
        if signature and signature.strip("|"):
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
            "上傳 Speak 至 hakka_lesson，"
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
        "--sentence-audio-manifest",
        default=DEFAULT_SENTENCE_AUDIO_MANIFEST,
    )
    parser.add_argument(
        "--word-audio-manifest",
        default=DEFAULT_WORD_AUDIO_MANIFEST,
    )
    parser.add_argument(
        "--lesson-map",
        default="",
        help="可選 JSON：小分類→lesson 序號",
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
        help="例如：--include-lesson 15 或 lesson15",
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
        "--min-ex-hanji",
        type=int,
        default=DEFAULT_MIN_EX_HANJI,
        help="例句最少漢字數；只計 CJK，0 表示不限制",
    )
    parser.add_argument(
        "--max-ex-hanji",
        type=int,
        default=DEFAULT_MAX_EX_HANJI,
        help="例句最多漢字數；只計 CJK，預設 20，0 表示不限制",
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

    if (
        args.min_ex_hanji > 0
        and args.max_ex_hanji > 0
        and args.min_ex_hanji > args.max_ex_hanji
    ):
        raise ValueError(
            "--min-ex-hanji 不可大於 --max-ex-hanji"
        )

    # 硬性保護：這支客語新版 uploader 不准誤寫舊庫。
    if safe_str(args.bank_root) == "tw_lesson":
        raise ValueError(
            "安全中止：這支 Speak uploader 不允許寫入 tw_lesson"
        )

    src_root = Path(args.src_root)
    if not src_root.exists():
        raise FileNotFoundError(
            f"找不到來源資料夾：{src_root}"
        )

    csv_files = find_csv_files(src_root)
    if not csv_files:
        raise FileNotFoundError(
            f"{src_root} 內找不到可上傳的 CSV"
        )

    rows, skipped_length = read_question_rows(
        csv_files=csv_files,
        include_big=set(args.include_big),
        include_small=set(args.include_small),
        exclude_big=set(args.exclude_big),
        exclude_small=set(args.exclude_small),
        min_ex_hanji=args.min_ex_hanji,
        max_ex_hanji=args.max_ex_hanji,
    )

    if not rows:
        print("⚠️ 篩選後沒有 Speak 題目。")
        return

    lesson_map = load_lesson_order_map(
        args.lesson_map
    )
    include_lesson_orders = parse_lesson_filters(
        args.include_lesson
    )

    sentence_manifest = load_json_file(
        Path(args.sentence_audio_manifest)
    )
    word_manifest = load_json_file(
        Path(args.word_audio_manifest)
    )

    big_to_group, small_to_section = build_indices()

    grouped_rows: Dict[
        str,
        List[Dict[str, str]],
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

        grouped_rows[f"lesson{lesson_order}"].append(row)

    if skipped_unknown:
        print("\n⚠️ 略過沒有 lesson 對照的分類：")
        for category, count in sorted(
            skipped_unknown.items()
        ):
            print(f"   {category!r}: {count} 筆")

    if not grouped_rows:
        print("⚠️ 指定篩選條件下沒有可上傳題目。")
        return

    for lesson_rows in grouped_rows.values():
        lesson_rows.sort(
            key=lambda item: (
                safe_str(item.get("import_key")),
                safe_str(item.get("ex_hanji")),
            )
        )

    selected_count = sum(
        len(values)
        for values in grouped_rows.values()
    )

    print("==> Speak CSV：")
    for csv_file in csv_files:
        print(f"   {csv_file}")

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
        f"{args.lesson_index_collection}/"
        f"{{language}}__{{lesson}}"
    )
    print(
        f"==> 題型 Catalog："
        f"{args.catalog_collection}/"
        f"{{language}}__{{lesson}}__speak"
    )
    print("==> 舊 tw_lesson 不會被寫入。")
    print(
        f"==> 例句限制："
        f"{args.min_ex_hanji}～{args.max_ex_hanji} 個漢字"
    )
    print(f"==> 題目數：{selected_count}")
    print(
        f"==> Firestore 每批最多寫入：{args.batch_writes} 次"
        "（每題 2 次；過大時自動拆分）"
    )
    print(f"==> 字數篩選略過：{skipped_length}")

    # Dry run 不連 Firebase。
    if args.dry_run:
        shown = 0
        errors: List[Dict[str, str]] = []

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
                group_id = (
                    f"group-{big_to_group.get(big, 0)}"
                )
                section_id = (
                    f"s{small_to_section.get(small, 0)}"
                )

                try:
                    build_game_payload(
                        row=row,
                        sentence_manifest=sentence_manifest,
                        word_manifest=word_manifest,
                        lesson_id=lesson_id,
                        lesson_order=lesson_order,
                        seq=seq,
                        big=big,
                        small=small,
                        group_id=group_id,
                        section_id=section_id,
                        question_collection=(
                            args.question_collection
                        ),
                    )
                except Exception as exc:
                    errors.append({
                        "import_key": safe_str(
                            row.get("import_key")
                        ),
                        "lesson_id": lesson_id,
                        "hanji": safe_str(
                            row.get("ex_hanji")
                        ),
                        "source_csv": safe_str(
                            row.get("_source_csv")
                        ),
                        "source_row": safe_str(
                            row.get("_source_row")
                        ),
                        "error": str(exc),
                    })
                    continue

                if shown < 12:
                    print(
                        f"   [DRY] "
                        f"{firestore_lesson_path(args.bank_root, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/"
                        f"{args.question_collection}/"
                        f"{lesson_id}-{seq}  "
                        f"{row.get('ex_hanji', '')}"
                    )
                    shown += 1

        if selected_count > shown:
            print("   ...其餘題目省略")

        if errors:
            error_path = (
                src_root
                / "_speak_upload_validation_errors.json"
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
                f"⚠️ 驗證失敗 {len(errors)} 題："
                f"{error_path}"
            )
        else:
            print("✅ 所有 Speak 題目格式驗證通過。")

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
    errors: List[Dict[str, str]] = []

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
        question_collection_ref = (
            lesson_doc_ref(db, args.bank_root, lesson_id)
            .collection(args.question_collection)
        )

        print(
            f"==> {lesson_id}/"
            f"{args.question_collection} "
            f"({len(grouped_rows[lesson_id])} 題)"
        )

        (
            existing_by_import_key,
            existing_by_signature,
            max_seq,
        ) = load_existing_lesson_questions(
            question_collection_ref
        )

        for row in grouped_rows[lesson_id]:
            import_key = safe_str(
                row.get("import_key")
            )
            signature = row_source_signature(row)

            existing_pair = (
                existing_by_import_key.get(import_key)
            )
            matched_by_legacy_signature = False

            if existing_pair is None:
                existing_pair = (
                    existing_by_signature.get(signature)
                )
                matched_by_legacy_signature = (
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

                if matched_by_legacy_signature:
                    legacy_matched += 1

            else:
                max_seq += 1
                seq = max_seq
                question_id = (
                    f"{lesson_id}-{seq}"
                )
                game_ref = (
                    question_collection_ref
                    .document(question_id)
                )
                existing_document = None

            big = safe_str(
                row.get("big_category")
            )
            small = safe_str(
                row.get("small_category")
            )
            group_id = (
                f"group-{big_to_group.get(big, 0)}"
            )
            section_id = (
                f"s{small_to_section.get(small, 0)}"
            )

            try:
                source_payload = build_game_payload(
                    row=row,
                    sentence_manifest=sentence_manifest,
                    word_manifest=word_manifest,
                    lesson_id=lesson_id,
                    lesson_order=lesson_order,
                    seq=seq,
                    big=big,
                    small=small,
                    group_id=group_id,
                    section_id=section_id,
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
                        source_payload=source_payload,
                        existing=existing_document,
                    )
                )

                index_id = safe_index_id(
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
                catalog_key = (
                    lesson_id,
                    args.question_collection,
                )
                catalog_stat = (
                    catalog_stats.setdefault(
                        catalog_key,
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
                        stat["bigs"].add(
                            big_value
                        )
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
                    "hanji": safe_str(
                        row.get("ex_hanji")
                    ),
                    "source_csv": safe_str(
                        row.get("_source_csv")
                    ),
                    "source_row": safe_str(
                        row.get("_source_row")
                    ),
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

            # 後續同一批內若遇到重複來源，也可沿用。
            existing_by_import_key[import_key] = (
                game_ref,
                {
                    **(existing_document or {}),
                    **game_patch,
                },
            )
            existing_by_signature[signature] = (
                game_ref,
                {
                    **(existing_document or {}),
                    **game_patch,
                },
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

    # -----------------------------------------------------
    # Lesson 摘要與題型 Catalog
    # -----------------------------------------------------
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
                args.question_collection: "口說",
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
            "question_type_label": "口說",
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

    # -----------------------------------------------------
    # 題庫 metadata
    # -----------------------------------------------------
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
            "updated_at": (
                firestore.SERVER_TIMESTAMP
            ),
        },
        merge=True,
    )

    if errors:
        error_path = (
            src_root
            / "_speak_upload_errors.json"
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

    print("\n✅ Speak 上傳完成")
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
        f"   字數篩選略過："
        f"{skipped_length}"
    )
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
