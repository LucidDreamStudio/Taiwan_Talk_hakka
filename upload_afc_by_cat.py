# -*- coding: utf-8 -*-
"""
upload_afc_by_cat.py

將 afc/<大分類>/<小分類>.csv 上傳到新版客語題庫。

正式題庫：
    hakka_lesson/{dialect}/lessons/{lesson_id}/audio_fill_choice/{question_id}

即時釋義：
    寫入題目文件頂層 lookup
    不以 lookup_v1 作為本次正式來源

後台索引：
    question_admin_index_v1_hakka_{dialect}/hakka__audio_fill_choice__{question_id}
    question_admin_lesson_index_v1_hakka_{dialect}/hakka__{lesson_id}
    question_admin_catalog_v1_hakka_{dialect}/hakka__{lesson_id}__audio_fill_choice

規則：
1. 完全不寫入 tw_lesson。
2. lex_hanji、ex_hanji、ex_mandarin 只要含 Latin／客語標音字母或數字就略過。
3. lex_hakka、ex_hakka 不套用上述過濾，因為本來就是客語標音欄位。
4. 同一來源重新匯入時沿用原 question_id。
5. manual_override=true 時保留後台人工正式內容。
6. 本次重建頂層 lookup；既有 lookup_v1／lookup_v2 僅作相容保留。
7. 不直接改寫遊戲 manifest；上傳完成後另跑 rebuild_question_manifest。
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
from collections import Counter, defaultdict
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

DEFAULT_SRC_ROOT = "afc"
DEFAULT_SENTENCE_AUDIO_MANIFEST = "sentence_audio_manifest.json"
DEFAULT_WORD_AUDIO_MANIFEST = "words_audio_manifest.json"

DEFAULT_BANK_ROOT = "hakka_lesson"
DEFAULT_QUESTION_COLLECTION = "audio_fill_choice"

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
    "lex_id",
    "sense_id",
    "lex_hanji",
    "lex_hakka",
    "lex_audio",
    "ex_hanji",
    "ex_hakka",
    "ex_mandarin",
    "ex_audio",
    "target_tokens",
    "token_hanji",
    "token_lex_ids",
    "token_audio",
    "cloze_hanji",
    "cloze_hakka",
    "answer_hanji",
    "answer_hakka",
    "options_hanji",
    "options_hakka",
    "big_category",
    "small_category",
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
        return int(float(str(value).strip()))
    except Exception:
        return default


def safe_doc_id(*parts: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", "__".join(parts))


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


def build_search_terms(*values: Any, max_terms: int = 320) -> List[str]:
    result: List[str] = []
    seen: Set[str] = set()

    def add(value: str) -> None:
        value = normalize_search_text(value)
        if value and value not in seen and len(result) < max_terms:
            seen.add(value)
            result.append(value)

    for raw in values:
        text = normalize_search_text(raw)
        if not text:
            continue

        add(text)
        compact = re.sub(r"\s+", "", text)
        add(compact)

        words = [
            part for part in re.split(
                r"[\s\-_/，。！？、；：,.!?;:()\[\]{}]+",
                text,
            )
            if part
        ]
        for word in words:
            add(word)

        for size in range(1, min(5, len(compact)) + 1):
            for start in range(0, len(compact) - size + 1):
                add(compact[start:start + size])

    return result


def contains_latin_or_digit(value: Any) -> bool:
    """
    檢查畫面用漢字／華語欄位：
    - ASCII、全形、帶聲調 Latin 字母
    - ⁿ
    - 一般、全形與其他 Unicode 十進位數字
    """
    text = unicodedata.normalize("NFKD", safe_str(value))

    for ch in text:
        if ch == "ⁿ":
            return True

        if unicodedata.category(ch) == "Nd":
            return True

        if ch.isalpha():
            try:
                if "LATIN" in unicodedata.name(ch):
                    return True
            except ValueError:
                pass

    return False


def parse_json_list(value: Any, field_name: str) -> List[Any]:
    if isinstance(value, list):
        return value

    text = safe_str(value)
    if not text:
        return []

    try:
        result = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"{field_name} 不是合法 JSON：{text[:120]}"
        ) from exc

    if not isinstance(result, list):
        raise ValueError(f"{field_name} 必須是 JSON 陣列")

    return result


def clean_string_list(value: Any, field_name: str) -> List[str]:
    return [
        safe_str(item)
        for item in parse_json_list(value, field_name)
    ]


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
    result = dict(LESSON_ORDER_BY_SMALL)
    path_text = safe_str(path_text)

    if not path_text:
        return result

    path = Path(path_text)
    raw = load_json_file(path)

    for name, order in raw.items():
        category = safe_str(name)
        number = safe_int(order, 0)
        if not category or number <= 0:
            raise ValueError(
                f"lesson map 內容錯誤：{name!r}={order!r}"
            )
        result[category] = number

    return result


def parse_lesson_filters(values: Sequence[str]) -> Set[int]:
    result: Set[int] = set()

    for raw in values or []:
        text = safe_str(raw).lower()
        if not text:
            continue

        match = re.fullmatch(r"(?:lesson)?(\d+)", text)
        if not match:
            raise ValueError(f"lesson 格式錯誤：{raw!r}")

        number = int(match.group(1))
        if number <= 0:
            raise ValueError(f"lesson 必須大於 0：{raw!r}")

        result.add(number)

    return result


def manifest_entry_lookup(
    filename: Any,
    manifest: Mapping[str, Any],
) -> Dict[str, Any]:
    original_name = safe_str(filename)

    if not original_name:
        return {
            "name": "",
            "gs": "",
            "url": "",
            "present": False,
        }

    stem = Path(original_name).stem
    candidates = [
        stem.lower(),
        original_name.lower(),
        stem,
        original_name,
    ]

    raw: Any = {}
    for key in candidates:
        if key in manifest:
            raw = manifest[key]
            break

    if isinstance(raw, str):
        url = raw if raw.startswith(("http://", "https://")) else ""
        gs = raw if raw.startswith("gs://") else ""
        name = original_name
    elif isinstance(raw, Mapping):
        url = safe_str(
            raw.get("url")
            or raw.get("https")
            or raw.get("download_url")
        )
        gs = safe_str(
            raw.get("gs")
            or raw.get("gs_url")
            or raw.get("storage")
        )
        name = safe_str(
            raw.get("name")
            or raw.get("filename")
            or original_name
        )
    else:
        url = ""
        gs = ""
        name = original_name

    return {
        "name": name or original_name,
        "gs": gs,
        "url": url,
        "present": bool(gs or url),
    }


def ensure_firestore(service_account_path: str):
    if firebase_admin is None or credentials is None or firestore is None:
        raise RuntimeError(
            "尚未安裝 firebase-admin；"
            "請先執行 pip install firebase-admin"
        )

    if not firebase_admin._apps:
        credential = credentials.Certificate(service_account_path)
        firebase_admin.initialize_app(credential)

    return firestore.client()


def build_indices() -> Tuple[Dict[str, int], Dict[str, int]]:
    big_to_group: Dict[str, int] = {}
    small_to_section: Dict[str, int] = {}

    section_number = 1
    for group_number, (big, smalls) in enumerate(
        CATEGORY_MAP.items(),
        start=1,
    ):
        big_to_group[big] = group_number

        for small in smalls:
            small_to_section[small] = section_number
            section_number += 1

    return big_to_group, small_to_section


def find_csv_files(src_root: Path) -> List[Path]:
    return sorted(
        path
        for path in src_root.rglob("*.csv")
        if path.is_file() and not path.name.startswith("_")
    )


def source_signature_from_values(
    lex_id: Any,
    sense_id: Any,
    ex_hanji: Any,
    ex_hakka: Any,
    small_category: Any,
) -> str:
    return "|||".join([
        normalize_search_text(lex_id),
        normalize_search_text(sense_id),
        normalize_search_text(ex_hanji),
        normalize_search_text(ex_hakka),
        normalize_search_text(small_category),
    ])


def row_source_signature(row: Mapping[str, Any]) -> str:
    return source_signature_from_values(
        row.get("lex_id"),
        row.get("sense_id"),
        row.get("ex_hanji"),
        row.get("ex_hakka"),
        row.get("small_category"),
    )


def existing_source_signature(
    document: Mapping[str, Any],
) -> str:
    lex = document.get("lex", {})
    example = document.get("example", {})
    content = document.get("content", {})

    if not isinstance(lex, Mapping):
        lex = {}
    if not isinstance(example, Mapping):
        example = {}
    if not isinstance(content, Mapping):
        content = {}

    return source_signature_from_values(
        document.get("target_lex_id") or lex.get("id"),
        document.get("target_sense_id") or lex.get("sense_id"),
        example.get("hanji") or content.get("sentence_text_hanji"),
        example.get("hakka") or content.get("sentence_text_hakka"),
        document.get("small_category"),
    )


def deterministic_import_key(row: Mapping[str, Any]) -> str:
    existing = safe_str(row.get("import_key"))
    if existing:
        return existing

    digest = hashlib.sha1(
        row_source_signature(row).encode("utf-8")
    ).hexdigest()[:24]

    return f"afc_{digest}"


def validate_parallel_token_arrays(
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
            "Token 陣列長度不一致："
            f"target_tokens={len(target_tokens)}, "
            f"token_hanji={len(token_hanji)}, "
            f"token_lex_ids={len(token_lex_ids)}, "
            f"token_audio={len(token_audio)}"
        )

    if not target_tokens:
        raise ValueError("target_tokens 不可為空")


def normalize_row(
    raw: Mapping[str, Any],
    source_csv: Path,
    source_row: int,
) -> Dict[str, Any]:
    row = {
        key: safe_str(value)
        for key, value in raw.items()
    }

    invalid_fields = [
        field_name
        for field_name in (
            "lex_hanji",
            "ex_hanji",
            "ex_mandarin",
        )
        if contains_latin_or_digit(row.get(field_name))
    ]

    if invalid_fields:
        raise ValueError(
            "顯示用欄位含羅馬字或數字："
            + ", ".join(invalid_fields)
        )

    target_tokens = clean_string_list(
        row.get("target_tokens"),
        "target_tokens",
    )
    token_hanji = clean_string_list(
        row.get("token_hanji"),
        "token_hanji",
    )
    token_lex_ids = clean_string_list(
        row.get("token_lex_ids"),
        "token_lex_ids",
    )
    token_audio = clean_string_list(
        row.get("token_audio"),
        "token_audio",
    )

    validate_parallel_token_arrays(
        target_tokens,
        token_hanji,
        token_lex_ids,
        token_audio,
    )

    options_hanji = clean_string_list(
        row.get("options_hanji"),
        "options_hanji",
    )
    options_hakka = clean_string_list(
        row.get("options_hakka"),
        "options_hakka",
    )

    if len(options_hanji) != len(options_hakka):
        raise ValueError(
            "選項陣列長度不一致："
            f"options_hanji={len(options_hanji)}, "
            f"options_hakka={len(options_hakka)}"
        )

    if len(options_hanji) != 4:
        raise ValueError(
            f"AFC 每題必須正好 4 個選項，目前為 {len(options_hanji)}"
        )

    if any(not value for value in options_hanji):
        raise ValueError("options_hanji 不可含空白選項")

    if any(not value for value in options_hakka):
        raise ValueError("options_hakka 不可含空白選項")

    if len(set(options_hanji)) != len(options_hanji):
        raise ValueError("options_hanji 不可重複")

    if len(set(options_hakka)) != len(options_hakka):
        raise ValueError("options_hakka 不可重複")

    answer_hanji = safe_str(row.get("answer_hanji"))
    answer_hakka = safe_str(row.get("answer_hakka"))

    if not answer_hanji or not answer_hakka:
        raise ValueError("answer_hanji／answer_hakka 不可為空")

    if options_hanji[0] != answer_hanji:
        raise ValueError(
            "options_hanji[0] 必須是 answer_hanji"
        )

    if options_hakka[0] != answer_hakka:
        raise ValueError(
            "options_hakka[0] 必須是 answer_hakka"
        )

    if not safe_str(row.get("lex_id")):
        raise ValueError("lex_id 不可為空")

    if not safe_str(row.get("sense_id")):
        raise ValueError("sense_id 不可為空")

    if not safe_str(row.get("ex_hanji")):
        raise ValueError("ex_hanji 不可為空")

    if not safe_str(row.get("ex_hakka")):
        raise ValueError("ex_hakka 不可為空")

    if not safe_str(row.get("cloze_hanji")):
        raise ValueError("cloze_hanji 不可為空")

    if not safe_str(row.get("cloze_hakka")):
        raise ValueError("cloze_hakka 不可為空")

    row.update({
        "target_tokens": target_tokens,
        "token_hanji": token_hanji,
        "token_lex_ids": token_lex_ids,
        "token_audio": token_audio,
        "options_hanji": options_hanji,
        "options_hakka": options_hakka,
        "answer_index": 0,
        "import_key": deterministic_import_key(row),
        "schema_version": (
            safe_str(row.get("schema_version"))
            or SOURCE_SCHEMA_VERSION
        ),
        "question_type": (
            safe_str(row.get("question_type"))
            or "audio_fill_choice"
        ),
        "status": safe_str(row.get("status")) or "active",
        "_source_csv": str(source_csv),
        "_source_row": source_row,
    })

    return row


def read_question_rows(
    csv_files: Sequence[Path],
    include_big: Set[str],
    include_small: Set[str],
    exclude_big: Set[str],
    exclude_small: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Counter]:
    rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    skipped: Counter = Counter()
    seen_import_keys: Set[str] = set()

    for csv_path in csv_files:
        frame = pd.read_csv(
            csv_path,
            dtype=str,
            keep_default_na=False,
        )

        missing = sorted(
            REQUIRED_COLUMNS - set(frame.columns)
        )
        if missing:
            raise ValueError(
                f"{csv_path} 缺少欄位：{missing}"
            )

        for index, series in frame.iterrows():
            raw = {
                column: series.get(column)
                for column in frame.columns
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
                row = normalize_row(
                    raw,
                    source_csv=csv_path,
                    source_row=index + 2,
                )
            except Exception as exc:
                message = str(exc)
                if "含羅馬字或數字" in message:
                    skipped["contains_latin_or_digit"] += 1
                else:
                    skipped["validation_error"] += 1

                errors.append({
                    "source_csv": str(csv_path),
                    "source_row": index + 2,
                    "lex_id": safe_str(raw.get("lex_id")),
                    "sense_id": safe_str(raw.get("sense_id")),
                    "error": message,
                })
                continue

            import_key = row["import_key"]
            if import_key in seen_import_keys:
                skipped["duplicate_import_key"] += 1
                continue

            seen_import_keys.add(import_key)
            rows.append(row)

    return rows, errors, skipped


def build_lookup_zone(
    question_id: str,
    key: str,
    display: str,
    full_text: str,
    target_tokens: Sequence[str],
    token_hanji: Sequence[str],
    token_lex_ids: Sequence[str],
    token_audio: Sequence[str],
    target_lex_id: str,
    target_sense_id: str,
) -> Dict[str, Any]:
    tokens: List[Dict[str, Any]] = []
    missing_indexes: List[int] = []

    for index, (
        hakka,
        hanji,
        lex_id,
        audio_name,
    ) in enumerate(
        zip(
            target_tokens,
            token_hanji,
            token_lex_ids,
            token_audio,
        )
    ):
        lex_id = safe_str(lex_id)
        hakka = safe_str(hakka)
        hanji = safe_str(hanji)
        audio_name = safe_str(audio_name)

        if not lex_id:
            missing_indexes.append(index)

        tokens.append({
            "id": f"{question_id}_{key}_{index}",
            "text": hanji if display == "hanji" else hakka,
            "hanji": hanji,
            "hakka": hakka,
            "lex_id": lex_id,
            "sense_id": (
                target_sense_id
                if lex_id and lex_id == target_lex_id
                else ""
            ),
            "audio": audio_name,
            "can_lookup": bool(lex_id),
            "theme_token_index": index,
        })

    return {
        "key": key,
        "display": display,
        "text": full_text,
        "source_field": (
            "content.sentence_text_hanji"
            if display == "hanji"
            else "content.sentence_text_hakka"
        ),
        "tokens": tokens,
        "token_count": len(tokens),
        "lookup_token_count": sum(
            1 for token in tokens if token["can_lookup"]
        ),
        "missing_lex_indexes": missing_indexes,
        "missing_lex_count": len(missing_indexes),
    }


def build_lookup(
    question_id: str,
    row: Mapping[str, Any],
) -> Dict[str, Any]:
    target_lex_id = safe_str(row.get("lex_id"))
    target_sense_id = safe_str(row.get("sense_id"))

    zones = [
        build_lookup_zone(
            question_id=question_id,
            key="prompt_hanji",
            display="hanji",
            full_text=safe_str(row.get("ex_hanji")),
            target_tokens=row["target_tokens"],
            token_hanji=row["token_hanji"],
            token_lex_ids=row["token_lex_ids"],
            token_audio=row["token_audio"],
            target_lex_id=target_lex_id,
            target_sense_id=target_sense_id,
        ),
        build_lookup_zone(
            question_id=question_id,
            key="prompt_hakka",
            display="hakka",
            full_text=safe_str(row.get("ex_hakka")),
            target_tokens=row["target_tokens"],
            token_hanji=row["token_hanji"],
            token_lex_ids=row["token_lex_ids"],
            token_audio=row["token_audio"],
            target_lex_id=target_lex_id,
            target_sense_id=target_sense_id,
        ),
    ]

    lookup_count = sum(
        zone["lookup_token_count"]
        for zone in zones
    )
    missing_count = sum(
        zone["missing_lex_count"]
        for zone in zones
    )

    return {
        "enabled": True,
        "version": 1,
        "source": "afc_uploader_v2_lookup",
        "zones": zones,
        "audit": {
            "status": "PASS" if lookup_count > 0 else "WARN",
            "rules_version": 2,
            "lookup_token_count": lookup_count,
            "missing_lex_count": missing_count,
            "matched_by": "token_lex_ids",
        },
    }


def build_game_payload(
    row: Mapping[str, Any],
    sentence_audio_manifest: Mapping[str, Any],
    word_audio_manifest: Mapping[str, Any],
    question_id: str,
    lesson_id: str,
    lesson_order: int,
    seq: int,
    group_id: str,
    section_id: str,
) -> Dict[str, Any]:
    target_lex_id = safe_str(row.get("lex_id"))
    target_sense_id = safe_str(row.get("sense_id"))
    big = safe_str(row.get("big_category"))
    small = safe_str(row.get("small_category"))
    status = safe_str(row.get("status")) or "active"

    sentence_audio = manifest_entry_lookup(
        row.get("ex_audio"),
        sentence_audio_manifest,
    )
    word_audio = manifest_entry_lookup(
        row.get("lex_audio"),
        word_audio_manifest,
    )

    token_count = len(row["target_tokens"])
    if token_count <= 7:
        difficulty = 1
    elif token_count <= 11:
        difficulty = 2
    else:
        difficulty = 3

    content = {
        "target_tokens": list(row["target_tokens"]),
        "token_hanji": list(row["token_hanji"]),
        "token_lex_ids": list(row["token_lex_ids"]),
        "token_audio": list(row["token_audio"]),

        "sentence_text_hanji": safe_str(row.get("ex_hanji")),
        "sentence_text_hakka": safe_str(row.get("ex_hakka")),
        "cloze_hanji": safe_str(row.get("cloze_hanji")),
        "cloze_hakka": safe_str(row.get("cloze_hakka")),

        "answer_hanji": safe_str(row.get("answer_hanji")),
        "answer_hakka": safe_str(row.get("answer_hakka")),
        "answer_index": 0,

        "options_hanji": list(row["options_hanji"]),
        "options_hakka": list(row["options_hakka"]),

        "audio": {
            "ex_filename": sentence_audio["name"],
            "ex_gs": sentence_audio["gs"],
            "ex_url": sentence_audio["url"],
            "lex_filename": word_audio["name"],
            "lex_gs": word_audio["gs"],
            "lex_url": word_audio["url"],
        },
    }

    lex = {
        "id": target_lex_id,
        "sense_id": target_sense_id,
        "hanji": safe_str(row.get("lex_hanji")),
        "hakka": safe_str(row.get("lex_hakka")),
        "audio_name": word_audio["name"],
        "filename": word_audio["name"],
        "audio": word_audio["gs"],
        "audio_url": word_audio["url"],
        "audio_present": word_audio["present"],
    }

    example = {
        "hanji": safe_str(row.get("ex_hanji")),
        "hakka": safe_str(row.get("ex_hakka")),
        "mandarin": safe_str(row.get("ex_mandarin")),
        "audio_name": sentence_audio["name"],
        "filename": sentence_audio["name"],
        "audio": sentence_audio["gs"],
        "audio_url": sentence_audio["url"],
        "audio_present": sentence_audio["present"],
    }

    return {
        "kind": "audiofillblank",
        "published": status == "active",
        "status": status,
        "version": GAME_DOCUMENT_VERSION,
        "difficulty": difficulty,
        "title": f"{small} {seq}" if small else question_id,
        "big_category": big,
        "small_category": small,
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "group_id": group_id,
        "section_id": section_id,
        "seq": seq,
        "tags": [
            f"topic/{big}",
            f"topic/{small}",
        ],
        "target_lex_id": target_lex_id,
        "target_sense_id": target_sense_id,
        "lex": lex,
        "example": example,
        "content": content,

        # 後端正式讀取欄位
        "lookup": build_lookup(
            question_id=question_id,
            row=row,
        ),
    }


def merge_payload_with_existing_enrichment(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    merged = dict(source_payload)

    if not existing:
        return merged

    # lookup 由本次 CSV/token_lex_ids 重建。
    # 相容欄位可以保留，但不可取代頂層 lookup。
    for field_name in ("lookup_v1", "lookup_v2"):
        if field_name in existing:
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
            or "audio_fill_choice"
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
    if existing and bool(existing.get("manual_override", False)):
        return existing

    return merge_payload_with_existing_enrichment(
        source_payload,
        existing,
    )


def lookup_index_fields(
    payload: Mapping[str, Any],
) -> Dict[str, Any]:
    lookup = payload.get("lookup", {})
    if not isinstance(lookup, Mapping):
        lookup = {}

    zones = lookup.get("zones", [])
    if not isinstance(zones, list):
        zones = []

    lookup_token_count = 0
    missing_lex_count = 0
    zone_keys: List[str] = []

    for zone in zones:
        if not isinstance(zone, Mapping):
            continue

        key = safe_str(zone.get("key"))
        if key:
            zone_keys.append(key)

        lookup_token_count += safe_int(
            zone.get("lookup_token_count"),
            0,
        )
        missing_lex_count += safe_int(
            zone.get("missing_lex_count"),
            0,
        )

    return {
        "lookup_present": bool(zones),
        "lookup_enabled": bool(lookup.get("enabled", False)),
        "lookup_version": safe_int(lookup.get("version"), 0),
        "lookup_zone_keys": sorted(set(zone_keys)),
        "lookup_token_count": lookup_token_count,
        "lookup_missing_lex_count": missing_lex_count,
    }


def build_admin_index_document(
    row: Mapping[str, Any],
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
    example = current_payload.get("example", {})
    content = current_payload.get("content", {})

    if not isinstance(lex, Mapping):
        lex = {}
    if not isinstance(example, Mapping):
        example = {}
    if not isinstance(content, Mapping):
        content = {}

    lesson_id = safe_str(current_payload.get("lesson_id"))
    lesson_order = safe_int(current_payload.get("lesson_order"), 0)
    seq = safe_int(current_payload.get("seq"), 0)
    big = safe_str(current_payload.get("big_category"))
    small = safe_str(current_payload.get("small_category"))
    status = safe_str(current_payload.get("status")) or "active"

    full_hanji = safe_str(
        content.get("sentence_text_hanji")
        or example.get("hanji")
    )
    full_hakka = safe_str(
        content.get("sentence_text_hakka")
        or example.get("hakka")
    )
    mandarin = safe_str(example.get("mandarin"))

    options_hanji = content.get("options_hanji", [])
    options_hakka = content.get("options_hakka", [])
    if not isinstance(options_hanji, list):
        options_hanji = []
    if not isinstance(options_hakka, list):
        options_hakka = []

    lookup_fields = lookup_index_fields(current_payload)

    audio_present = bool(
        example.get("audio")
        or example.get("audio_url")
    )

    search_values = [
        safe_str(lex.get("hanji")),
        safe_str(lex.get("hakka")),
        full_hanji,
        full_hakka,
        mandarin,
        safe_str(content.get("cloze_hanji")),
        safe_str(content.get("cloze_hakka")),
        *[safe_str(value) for value in options_hanji],
        *[safe_str(value) for value in options_hakka],
    ]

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
            or "audio_fill_choice"
        ),
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "difficulty": safe_int(
            current_payload.get("difficulty"),
            1,
        ),
        "big_category": big,
        "small_category": small,
        "source_path": source_path,
        "target_lex_id": safe_str(
            current_payload.get("target_lex_id")
            or lex.get("id")
        ),
        "target_sense_id": safe_str(
            current_payload.get("target_sense_id")
            or lex.get("sense_id")
        ),
        "hanji": full_hanji,
        "hakka": full_hakka,
        "mandarin": mandarin,
        "answer_hanji": safe_str(content.get("answer_hanji")),
        "answer_hakka": safe_str(content.get("answer_hakka")),
        "search_hanji": normalize_search_text(full_hanji),
        "search_hakka": normalize_search_text(full_hakka),
        "search_mandarin": normalize_search_text(mandarin),
        "search_blob": normalize_search_text(
            " ".join(search_values)
        ),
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
            example.get("filename")
            or example.get("audio_name")
        ),
        "audio_present": audio_present,
        "option_count": max(
            len(options_hanji),
            len(options_hakka),
        ),
        **lookup_fields,
        "status": status,
        "published": bool(
            current_payload.get(
                "published",
                status == "active",
            )
        ),
        "deleted": bool(current_payload.get("deleted", False)),
        "manual_override": manual_override,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


def extract_seq(
    question_id: str,
    document: Mapping[str, Any],
) -> int:
    seq = safe_int(document.get("seq"), 0)
    if seq > 0:
        return seq

    match = re.search(r"-(\d+)$", question_id)
    return int(match.group(1)) if match else 0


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

    for snapshot in stream_collection_with_retry(collection_ref, label="讀取既有 AFC 題目"):
        document = snapshot.to_dict() or {}

        import_key = safe_str(document.get("import_key"))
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
            "上傳 AFC 至 hakka_lesson，"
            "建立頂層 lookup 與後台索引。"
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
            "安全中止：這支 AFC uploader 不允許寫入 tw_lesson"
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

    rows, validation_errors, skipped = read_question_rows(
        csv_files=csv_files,
        include_big=set(args.include_big),
        include_small=set(args.include_small),
        exclude_big=set(args.exclude_big),
        exclude_small=set(args.exclude_small),
    )

    if validation_errors:
        error_path = src_root / "_afc_upload_validation_errors.json"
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

    if skipped:
        print("==> 上傳前略過統計：")
        for reason, count in sorted(skipped.items()):
            print(f"   {reason}: {count}")

    lesson_order_map = load_lesson_order_map(args.lesson_map)
    included_lessons = parse_lesson_filters(args.include_lesson)

    grouped_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    unknown_categories: Counter = Counter()

    for row in rows:
        small = safe_str(row.get("small_category"))
        lesson_order = lesson_order_map.get(small)

        if lesson_order is None:
            unknown_categories[small or "（空白）"] += 1
            continue

        if included_lessons and lesson_order not in included_lessons:
            continue

        grouped_rows[f"lesson{lesson_order}"].append(row)

    if unknown_categories:
        print("⚠️ 略過沒有 lesson 對照的分類：")
        for name, count in sorted(unknown_categories.items()):
            print(f"   {name!r}: {count} 筆")

    if not grouped_rows:
        print("⚠️ 指定條件下沒有可上傳 AFC 題目。")
        return

    for lesson_rows in grouped_rows.values():
        lesson_rows.sort(
            key=lambda item: safe_str(item.get("import_key"))
        )

    selected_count = sum(
        len(lesson_rows)
        for lesson_rows in grouped_rows.values()
    )

    sentence_audio_manifest = load_json_file(
        Path(args.sentence_audio_manifest)
    )
    word_audio_manifest = load_json_file(
        Path(args.word_audio_manifest)
    )

    big_to_group, small_to_section = build_indices()

    print("==> AFC CSV：")
    for csv_path in csv_files:
        print(f"   {csv_path}")

    print("\n==> 正式遊戲題庫：")
    print(
        f"   {args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print("==> 即時釋義：題目文件頂層 lookup")
    print(
        f"==> 後台索引："
        f"{args.admin_index_collection}"
    )
    print("==> 舊 tw_lesson 不會被寫入。")
    print(f"==> 題目數：{selected_count}")
    print(
        f"==> Firestore 每批最多寫入：{args.batch_writes} 次"
        "（每題 2 次；資料過大會自動拆半）"
    )

    if args.dry_run:
        shown = 0
        dry_errors: List[Dict[str, Any]] = []

        for lesson_id in sorted(
            grouped_rows,
            key=lambda value: int(value.replace("lesson", "")),
        ):
            lesson_order = int(lesson_id.replace("lesson", ""))

            for seq, row in enumerate(
                grouped_rows[lesson_id],
                start=1,
            ):
                question_id = f"{lesson_id}-{seq}"
                big = safe_str(row.get("big_category"))
                small = safe_str(row.get("small_category"))

                try:
                    payload = build_game_payload(
                        row=row,
                        sentence_audio_manifest=sentence_audio_manifest,
                        word_audio_manifest=word_audio_manifest,
                        question_id=question_id,
                        lesson_id=lesson_id,
                        lesson_order=lesson_order,
                        seq=seq,
                        group_id=(
                            f"group-{big_to_group.get(big, 0)}"
                        ),
                        section_id=(
                            f"s{small_to_section.get(small, 0)}"
                        ),
                    )

                    if shown < 15:
                        content = payload["content"]
                        print(
                            f"   [DRY] "
                            f"{firestore_lesson_path(args.bank_root, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/"
                            f"{args.question_collection}/{question_id} | "
                            f"{content['cloze_hanji']} | "
                            f"答案={content['answer_hanji']}/"
                            f"{content['answer_hakka']} | "
                            f"lookup="
                            f"{payload['lookup']['audit']['lookup_token_count']}"
                        )
                        shown += 1

                except Exception as exc:
                    dry_errors.append({
                        "lesson_id": lesson_id,
                        "import_key": safe_str(row.get("import_key")),
                        "error": str(exc),
                    })

        if selected_count > shown:
            print("   ...其餘題目省略")

        if dry_errors:
            error_path = src_root / "_afc_dry_run_errors.json"
            error_path.write_text(
                json.dumps(
                    dry_errors,
                    ensure_ascii=False,
                    indent=2,
                ),
                encoding="utf-8",
            )
            print(
                f"⚠️ Dry run 失敗 {len(dry_errors)} 題："
                f"{error_path}"
            )
        else:
            print(
                "✅ AFC 格式、選項、音檔欄位與 lookup 驗證通過。"
            )

        print(
            "✅ Dry run 完成，未連線 Firebase、"
            "未寫入任何資料。"
        )
        return

    print("\n🔌 連線 Firebase...")
    db = ensure_firestore(args.service_account)

    admin_index_collection = db.collection(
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

    upload_errors: List[Dict[str, Any]] = []
    lesson_stats: Dict[str, Dict[str, Any]] = {}
    catalog_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}

    lesson_ids = sorted(
        grouped_rows,
        key=lambda value: int(value.replace("lesson", "")),
    )

    for lesson_id in lesson_ids:
        lesson_order = int(lesson_id.replace("lesson", ""))

        collection_ref = (
            lesson_doc_ref(db, args.bank_root, lesson_id)
            .collection(args.question_collection)
        )

        print(
            f"==> {lesson_id}/{args.question_collection} "
            f"({len(grouped_rows[lesson_id])} 題)"
        )

        (
            by_import_key,
            by_signature,
            max_seq,
        ) = load_existing_lesson_questions(collection_ref)

        for row in grouped_rows[lesson_id]:
            import_key = safe_str(row.get("import_key"))
            signature = row_source_signature(row)

            existing_pair = by_import_key.get(import_key)
            matched_legacy = False

            if existing_pair is None:
                existing_pair = by_signature.get(signature)
                matched_legacy = existing_pair is not None

            if existing_pair:
                game_ref, existing_document = existing_pair
                question_id = game_ref.id
                seq = extract_seq(question_id, existing_document)

                if seq <= 0:
                    max_seq += 1
                    seq = max_seq

                if matched_legacy:
                    legacy_matched += 1
            else:
                max_seq += 1
                seq = max_seq
                question_id = f"{lesson_id}-{seq}"
                game_ref = collection_ref.document(question_id)
                existing_document = None

            big = safe_str(row.get("big_category"))
            small = safe_str(row.get("small_category"))

            try:
                source_payload = build_game_payload(
                    row=row,
                    sentence_audio_manifest=sentence_audio_manifest,
                    word_audio_manifest=word_audio_manifest,
                    question_id=question_id,
                    lesson_id=lesson_id,
                    lesson_order=lesson_order,
                    seq=seq,
                    group_id=(
                        f"group-{big_to_group.get(big, 0)}"
                    ),
                    section_id=(
                        f"s{small_to_section.get(small, 0)}"
                    ),
                )

                game_patch = build_game_document_patch(
                    row=row,
                    payload=source_payload,
                    question_id=question_id,
                    bank_root=args.bank_root,
                    question_collection=args.question_collection,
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

                current_payload = current_payload_for_index(
                    source_payload,
                    existing_document,
                )

                index_id = safe_doc_id(
                    args.language_key,
                    args.question_collection,
                    question_id,
                )
                index_ref = admin_index_collection.document(index_id)

                index_document = build_admin_index_document(
                    row=row,
                    current_payload=current_payload,
                    question_id=question_id,
                    source_path=game_ref.path,
                    bank_root=args.bank_root,
                    question_collection=args.question_collection,
                    language_key=args.language_key,
                    language_code=args.language_code,
                    language_name=args.language_name,
                    manual_override=manual_override,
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

                catalog_stat = catalog_stats.setdefault(
                    (lesson_id, args.question_collection),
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

                for stat in (lesson_stat, catalog_stat):
                    if big:
                        stat["bigs"].add(big)
                    if small:
                        stat["smalls"].add(small)

                    stat["count"] += 1
                    stat["published"] += int(
                        bool(index_document.get("published"))
                    )
                    stat["audio_missing"] += int(
                        not bool(index_document.get("audio_present"))
                    )
                    stat["lookup_missing"] += int(
                        not bool(index_document.get("lookup_present"))
                    )

                catalog_stat["pairs"].add(f"{big}|||{small}")

            except Exception as exc:
                upload_errors.append({
                    "lesson_id": lesson_id,
                    "question_id": question_id,
                    "import_key": import_key,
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

            virtual_document = dict(existing_document or {})
            virtual_document.update(game_patch)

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
                    f"   已完成 {successful}/{selected_count} 題"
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
            db.collection(args.lesson_index_collection)
            .document(
                safe_doc_id(args.language_key, lesson_id)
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
                args.question_collection: stat["count"],
            },
            "question_type_labels": {
                args.question_collection: "聽音填空選擇題",
            },
            "published_counts": {
                args.question_collection: stat["published"],
            },
            "audio_missing_counts": {
                args.question_collection: stat["audio_missing"],
            },
            "lookup_missing_counts": {
                args.question_collection: stat["lookup_missing"],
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
            db.collection(args.catalog_collection)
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
            "question_type_label": "聽音填空選擇題",
            "big_categories": sorted(stat["bigs"]),
            "small_categories": sorted(stat["smalls"]),
            "category_pairs": sorted(stat["pairs"]),
            "total_count": stat["count"],
            "published_count": stat["published"],
            "audio_missing_count": stat["audio_missing"],
            "lookup_missing_count": stat["lookup_missing"],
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
            "admin_index_collection": args.admin_index_collection,
            "last_import_question_type": args.question_collection,
            "last_import_success_count": successful,
            "last_import_error_count": len(upload_errors),
            "updated_at": firestore.SERVER_TIMESTAMP,
        },
        merge=True,
    )

    if upload_errors:
        error_path = src_root / "_afc_upload_errors.json"
        error_path.write_text(
            json.dumps(
                upload_errors,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )
        print(
            f"⚠️ 有 {len(upload_errors)} 題未上傳："
            f"{error_path}"
        )

    print("\n✅ AFC 上傳完成")
    print(f"   新增：{created}")
    print(f"   更新：{updated}")
    print(f"   舊文件內容簽章配對：{legacy_matched}")
    print(f"   保留後台人工內容：{manual_preserved}")
    print(f"   成功：{successful}")
    print(f"   失敗：{len(upload_errors)}")
    print(
        f"   遊戲路徑："
        f"{args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print("   即時釋義：頂層 lookup")
    print("\n⚠️ 這支腳本不直接更新遊戲 Manifest。")
    print("   請依上傳的 lesson 執行：")
    print(
        "   python manage.py rebuild_question_manifest "
        "--bank-root hakka_lesson "
        "--language-key hakka "
        "--lesson lesson15 "
        "--question-type audio_fill_choice"
    )


if __name__ == "__main__":
    main()
