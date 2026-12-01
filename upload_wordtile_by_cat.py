# -*- coding: utf-8 -*-
"""
upload_wordtile_by_cat_v2.py

將 WordTile CSV 上傳至新版客語題庫，並同步建立後台索引。

遊戲題庫：
    hakka_lesson/{dialect}/lessons/{lesson_id}/wordtile/{question_id}

後台索引：
    question_admin_index_v1/{language_key}__wordtile__{question_id}

同時更新：
    question_admin_lesson_index_v1
    question_admin_catalog_v1

安全規則：
1. 不寫入 tw_lesson。
2. hanji_sentence 含任何拉丁／客語標音字母時略過。
3. hanji_sentence 超過 20 個 CJK 漢字時略過。
4. 同一 import_key 沿用原 question_id。
5. 舊文件沒有 import_key 時，以內容簽章配對。
6. manual_override=true 時保留正式遊戲內容。
7. 重新匯入保留 lookup、lookup_v1、lookup_v2 與額外擴充欄位。
8. Firestore 每批最多嘗試寫入 400 次；若請求總大小超過限制，會自動拆半重試。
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

DEFAULT_SRC_ROOT = "wordtile"
DEFAULT_AUDIO_MANIFEST = "sentence_audio_manifest.json"

DEFAULT_BANK_ROOT = "hakka_lesson"
DEFAULT_QUESTION_COLLECTION = "wordtile"

DEFAULT_ADMIN_INDEX_COLLECTION = "question_admin_index_v1"
DEFAULT_LESSON_INDEX_COLLECTION = "question_admin_lesson_index_v1"
DEFAULT_CATALOG_COLLECTION = "question_admin_catalog_v1"

DEFAULT_LANGUAGE_KEY = "hakka"
DEFAULT_LANGUAGE_CODE = "hak-TW"
DEFAULT_LANGUAGE_NAME = "客語"

DEFAULT_MIN_HANJI = 1
DEFAULT_MAX_HANJI = 20
DEFAULT_BATCH_WRITE_LIMIT = 400
GAME_DOCUMENT_VERSION = 2
SOURCE_SCHEMA_VERSION = "2"


from hakka_common import load_category_map, default_lesson_map, lesson_doc_ref, bank_meta_ref, firestore_lesson_path
CATEGORY_MAP = load_category_map()


LESSON_ORDER_BY_SMALL = default_lesson_map()


REQUIRED_COLUMNS = {
    "hanji_sentence", "chinese_sentence", "hakka_sentence", "sentence_audio",
    "target_lex_id", "target_sense_id", "target_tokens",
    "choices_json", "hanji_choices_json", "chinese_choices_json",
    "token_audio", "token_hanji", "chinese_tokens",
    "big_category", "small_category", "token_lex_ids",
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
        text.replace("’", "'").replace("‘", "'").replace("`", "'")
        .replace("–", "-").replace("—", "-")
    )
    return re.sub(r"\s+", " ", text).strip()


def han_char_count(value: Any) -> int:
    return len(_CJK_RE.findall(safe_str(value)))


def contains_latin_script(value: Any) -> bool:
    for ch in unicodedata.normalize("NFC", safe_str(value)):
        if "LATIN" in unicodedata.name(ch, ""):
            return True
    return False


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


def safe_index_id(language_key: str, question_type: str, question_id: str) -> str:
    return safe_doc_id(language_key, question_type, question_id)


def load_json_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        print(f"⚠️ 找不到 JSON：{path}，音檔 URL 將留空。")
        return {}
    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    if not isinstance(data, dict):
        raise ValueError(f"JSON 根節點必須是 object：{path}")
    return data


def audio_manifest_lookup(filename: Any, manifest: Mapping[str, Any]) -> Dict[str, Any]:
    name = safe_str(filename)
    if not name:
        return {"name": "", "gs": "", "url": "", "present": False}
    raw = manifest.get(Path(name).stem.lower(), {})
    if not isinstance(raw, Mapping):
        raw = {}
    gs = safe_str(raw.get("gs"))
    url = safe_str(raw.get("url"))
    return {"name": name, "gs": gs, "url": url, "present": bool(gs or url)}


def ensure_firestore(service_account_path: str):
    if firebase_admin is None or credentials is None or firestore is None:
        raise RuntimeError("尚未安裝 firebase-admin：pip install firebase-admin")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(service_account_path))
    return firestore.client()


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


def load_lesson_order_map(path_text: str) -> Dict[str, int]:
    path_text = safe_str(path_text)
    if not path_text:
        return dict(LESSON_ORDER_BY_SMALL)
    raw = load_json_file(Path(path_text))
    result: Dict[str, int] = {}
    for small, order in raw.items():
        name = safe_str(small)
        number = safe_int(order, 0)
        if not name or number <= 0:
            raise ValueError(f"lesson map 內容錯誤：{small!r}={order!r}")
        result[name] = number
    return result


def extract_seq(question_id: str, document: Mapping[str, Any]) -> int:
    seq = safe_int(document.get("seq"), 0)
    if seq > 0:
        return seq
    match = re.search(r"-(\d+)$", question_id)
    return int(match.group(1)) if match else 0


def source_signature_from_values(
    target_lex_id: Any,
    target_sense_id: Any,
    hanji: Any,
    hakka: Any,
    sentence_audio: Any,
    small_category: Any,
) -> str:
    return "|".join([
        normalize_search_text(target_lex_id),
        normalize_search_text(target_sense_id),
        normalize_search_text(strip_bracket_notes(hanji)),
        normalize_search_text(strip_bracket_notes(hakka)),
        normalize_search_text(Path(safe_str(sentence_audio)).stem),
        normalize_search_text(small_category),
    ])


def row_source_signature(row: Mapping[str, Any]) -> str:
    return source_signature_from_values(
        row.get("target_lex_id"),
        row.get("target_sense_id"),
        row.get("hanji_sentence"),
        row.get("hakka_sentence"),
        row.get("sentence_audio"),
        row.get("small_category"),
    )


def existing_source_signature(document: Mapping[str, Any]) -> str:
    data = document.get("data", {})
    if not isinstance(data, Mapping):
        data = {}
    content = document.get("content", {})
    if not isinstance(content, Mapping):
        content = {}
    return source_signature_from_values(
        document.get("target_lex_id"),
        document.get("target_sense_id"),
        data.get("prompt_hanji"),
        data.get("prompt_hakka"),
        content.get("sentence_audio_filename") or data.get("sentence_audio_filename"),
        document.get("small_category"),
    )


def deterministic_import_key(row: Mapping[str, Any]) -> str:
    supplied = safe_str(row.get("import_key"))
    if supplied:
        return supplied
    digest = hashlib.sha1(row_source_signature(row).encode("utf-8")).hexdigest()[:24]
    return f"wordtile_{digest}"


def deterministic_source_example_id(row: Mapping[str, Any]) -> str:
    supplied = safe_str(row.get("source_example_id"))
    if supplied:
        return supplied
    digest = hashlib.sha1(row_source_signature(row).encode("utf-8")).hexdigest()[:24]
    return f"wordtile_ex_{digest}"


def find_csv_files(src_root: Path) -> List[Path]:
    return sorted(
        path for path in src_root.rglob("*.csv")
        if not path.name.startswith("_")
        and "_gui_backups" not in path.parts
    )


def read_question_rows(
    csv_files: Sequence[Path],
    include_big: Set[str],
    include_small: Set[str],
    exclude_big: Set[str],
    exclude_small: Set[str],
    min_hanji: int,
    max_hanji: int,
) -> Tuple[List[Dict[str, str]], Dict[str, int]]:
    rows: List[Dict[str, str]] = []
    seen: Set[str] = set()
    skipped = defaultdict(int)

    for csv_path in csv_files:
        df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        missing = sorted(REQUIRED_COLUMNS - set(df.columns))
        if missing:
            raise ValueError(f"{csv_path} 缺少欄位：{missing}")

        for row_number, row in df.iterrows():
            item = {column: safe_str(row.get(column)) for column in df.columns}
            big = safe_str(item.get("big_category"))
            small = safe_str(item.get("small_category"))

            if include_big and big not in include_big:
                continue
            if include_small and small not in include_small:
                continue
            if big in exclude_big or small in exclude_small:
                continue

            hanji = strip_bracket_notes(item.get("hanji_sentence"))
            count = han_char_count(hanji)

            if contains_latin_script(hanji):
                skipped["hanji_contains_latin"] += 1
                continue
            if min_hanji > 0 and count < min_hanji:
                skipped["hanji_too_short"] += 1
                continue
            if max_hanji > 0 and count > max_hanji:
                skipped["hanji_too_long"] += 1
                continue

            item["import_key"] = deterministic_import_key(item)
            item["source_example_id"] = deterministic_source_example_id(item)
            item["schema_version"] = safe_str(item.get("schema_version")) or SOURCE_SCHEMA_VERSION
            item["question_type"] = safe_str(item.get("question_type")) or "wordtile_example"
            item["status"] = safe_str(item.get("status")) or "active"
            item["_source_csv"] = str(csv_path)
            item["_source_row"] = str(row_number + 2)

            if item["import_key"] in seen:
                skipped["duplicate_import_key"] += 1
                continue

            seen.add(item["import_key"])
            rows.append(item)

    return rows, dict(skipped)


def difficulty_for_token_count(token_count: int) -> int:
    if token_count <= 7:
        return 1
    if token_count <= 10:
        return 2
    return 3


def validate_parallel_tokens(
    target_tokens: List[str],
    token_hanji: List[str],
    token_audio: List[str],
    token_lex_ids: List[str],
) -> None:
    lengths = {
        len(target_tokens),
        len(token_hanji),
        len(token_audio),
        len(token_lex_ids),
    }
    if len(lengths) != 1:
        raise ValueError(
            "正解 token 陣列長度不一致："
            f"target={len(target_tokens)}, hanji={len(token_hanji)}, "
            f"audio={len(token_audio)}, lex_ids={len(token_lex_ids)}"
        )
    if not target_tokens:
        raise ValueError("target_tokens 不可為空")


def build_game_payload(
    row: Mapping[str, Any],
    audio_manifest: Mapping[str, Any],
    lesson_id: str,
    lesson_order: int,
    seq: int,
    question_collection: str,
    max_hanji: int,
) -> Dict[str, Any]:
    prompt_hanji = strip_bracket_notes(row.get("hanji_sentence"))
    prompt_hakka = strip_bracket_notes(row.get("hakka_sentence"))
    prompt_chinese = strip_bracket_notes(row.get("chinese_sentence"))

    if contains_latin_script(prompt_hanji):
        raise ValueError("hanji_sentence 含拉丁／客語標音字母")
    if max_hanji > 0 and han_char_count(prompt_hanji) > max_hanji:
        raise ValueError(f"hanji_sentence 超過 {max_hanji} 個漢字")

    target_tokens = parse_json_list(row.get("target_tokens"), "target_tokens")
    choices = parse_json_list(row.get("choices_json"), "choices_json")
    hanji_choices = parse_json_list(row.get("hanji_choices_json"), "hanji_choices_json")
    chinese_choices = parse_json_list(row.get("chinese_choices_json"), "chinese_choices_json")
    token_audio = parse_json_list(row.get("token_audio"), "token_audio")
    token_hanji = parse_json_list(row.get("token_hanji"), "token_hanji")
    chinese_tokens = parse_json_list(row.get("chinese_tokens"), "chinese_tokens")
    token_lex_ids = parse_json_list(row.get("token_lex_ids"), "token_lex_ids")

    validate_parallel_tokens(target_tokens, token_hanji, token_audio, token_lex_ids)

    sentence_audio = audio_manifest_lookup(row.get("sentence_audio"), audio_manifest)
    status = safe_str(row.get("status")) or "active"
    small = safe_str(row.get("small_category"))
    big = safe_str(row.get("big_category"))
    difficulty = difficulty_for_token_count(len(target_tokens))

    data = {
        "prompt_hanji": prompt_hanji,
        "prompt_hakka": prompt_hakka,
        "chinese_sentence": prompt_chinese,
        "target_answer": target_tokens,
        "choices": choices,
        "hanji_choices": hanji_choices,
        "chinese_choices": chinese_choices,
        "sentence_audio_gs": sentence_audio["gs"],
        "sentence_audio_url": sentence_audio["url"],
        "sentence_audio_filename": sentence_audio["name"],
        "hint": "",
    }

    content = {
        "target_tokens": target_tokens,
        "token_hanji": token_hanji,
        "chinese_tokens": chinese_tokens,
        "token_audio": token_audio,
        "token_lex_ids": token_lex_ids,
        "sentence_audio_gs": sentence_audio["gs"],
        "sentence_audio_url": sentence_audio["url"],
        "sentence_audio_filename": sentence_audio["name"],
    }

    return {
        "kind": "word_tile",
        "question_type": question_collection,
        "published": status == "active",
        "status": status,
        "version": GAME_DOCUMENT_VERSION,
        "title": f"{small} {seq}" if small else f"{lesson_id}-{seq}",
        "big_category": big,
        "small_category": small,
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "difficulty": difficulty,
        "tags": [f"topic/{big}", f"topic/{small}"],
        "target_lex_id": safe_str(row.get("target_lex_id")),
        "target_sense_id": safe_str(row.get("target_sense_id")),
        "source_example_id": safe_str(row.get("source_example_id")),
        "data": data,
        "content": content,
    }


def merge_map(old_value: Any, new_value: Any) -> Dict[str, Any]:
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
    merged: Dict[str, Any] = dict(source_payload)
    if not existing:
        return merged

    for map_field in ("data", "content"):
        old_map = existing.get(map_field)
        new_map = source_payload.get(map_field)
        if isinstance(old_map, Mapping) or isinstance(new_map, Mapping):
            merged[map_field] = merge_map(old_map, new_map)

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
    manual_override = bool((existing or {}).get("manual_override", False))

    patch: Dict[str, Any] = {
        "question_id": question_id,
        "import_key": safe_str(row.get("import_key")),
        "source_schema_version": safe_str(row.get("schema_version")) or SOURCE_SCHEMA_VERSION,
        "source_question_type": safe_str(row.get("question_type")) or "wordtile_example",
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
        patch.update(merge_payload_with_existing_enrichment(payload, existing))

    return patch


def current_payload_for_index(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Mapping[str, Any]:
    if existing and bool(existing.get("manual_override", False)):
        return existing
    return merge_payload_with_existing_enrichment(source_payload, existing)


def extract_lookup(document: Mapping[str, Any]) -> Mapping[str, Any]:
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


def lookup_index_fields(document: Mapping[str, Any]) -> Dict[str, Any]:
    lookup = extract_lookup(document)
    zones = lookup.get("zones", [])
    if not isinstance(zones, list):
        zones = []
    errors = lookup.get("errors", [])
    if not isinstance(errors, list):
        errors = []

    present = bool(lookup) and bool(
        zones
        or lookup.get("tokens")
        or lookup.get("generated_at")
        or lookup.get("enabled") is True
        or safe_str(lookup.get("status")).lower() in {"ready", "completed", "pass"}
    )

    status = safe_str(lookup.get("status"))
    if not status:
        audit = lookup.get("audit", {})
        if isinstance(audit, Mapping):
            status = safe_str(audit.get("status"))
    if not status:
        status = "ready" if present else "not_generated"

    return {
        "lookup_present": present,
        "lookup_status": status,
        "lookup_version": lookup.get("version") or lookup.get("schema_version") or 0,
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
    data = current_payload.get("data", {})
    if not isinstance(data, Mapping):
        data = source_payload.get("data", {})
    content = current_payload.get("content", {})
    if not isinstance(content, Mapping):
        content = source_payload.get("content", {})

    hanji = safe_str(data.get("prompt_hanji"))
    hakka = safe_str(data.get("prompt_hakka"))
    mandarin = safe_str(data.get("chinese_sentence"))

    lesson_id = safe_str(current_payload.get("lesson_id")) or safe_str(source_payload.get("lesson_id"))
    lesson_order = safe_int(current_payload.get("lesson_order", source_payload.get("lesson_order")), 0)
    seq = safe_int(current_payload.get("seq", source_payload.get("seq")), 0)
    big = safe_str(current_payload.get("big_category")) or safe_str(source_payload.get("big_category"))
    small = safe_str(current_payload.get("small_category")) or safe_str(source_payload.get("small_category"))
    status = safe_str(current_payload.get("status")) or "active"
    published = bool(current_payload.get("published", status == "active"))
    deleted = bool(current_payload.get("deleted", False))

    choices = data.get("choices", [])
    if not isinstance(choices, list):
        choices = []

    token_lex_ids = content.get("token_lex_ids", [])
    if not isinstance(token_lex_ids, list):
        token_lex_ids = []

    audio_present = bool(
        data.get("sentence_audio_gs")
        or data.get("sentence_audio_url")
        or content.get("sentence_audio_gs")
        or content.get("sentence_audio_url")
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
        "source_question_type": safe_str(row.get("question_type")) or "wordtile_example",
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "difficulty": safe_int(current_payload.get("difficulty", 1), 1),
        "big_category": big,
        "small_category": small,
        "source_path": source_path,
        "source_example_id": (
            safe_str(current_payload.get("source_example_id"))
            or safe_str(row.get("source_example_id"))
        ),
        "target_lex_id": (
            safe_str(current_payload.get("target_lex_id"))
            or safe_str(row.get("target_lex_id"))
        ),
        "target_sense_id": (
            safe_str(current_payload.get("target_sense_id"))
            or safe_str(row.get("target_sense_id"))
        ),
        "hanji": hanji,
        "hakka": hakka,
        "mandarin": mandarin,
        "search_hanji": normalize_search_text(hanji),
        "search_hakka": normalize_search_text(hakka),
        "search_mandarin": normalize_search_text(mandarin),
        "search_blob": normalize_search_text(" ".join([hanji, hakka, mandarin])),
        "search_terms": build_search_terms(hanji, hakka, mandarin, question_id),
        "sort_key": f"{lesson_order:06d}|{question_collection}|{seq:08d}",
        "hanji_char_count": han_char_count(hanji),
        "audio_filename": (
            safe_str(data.get("sentence_audio_filename"))
            or safe_str(content.get("sentence_audio_filename"))
        ),
        "audio_present": audio_present,
        "option_count": len(choices),
        "option_audio_present_count": 0,
        "option_audio_missing_count": 0,
        "token_count": (
            len(content.get("target_tokens", []))
            if isinstance(content.get("target_tokens"), list)
            else 0
        ),
        "token_lex_missing_count": sum(
            1 for value in token_lex_ids if not safe_str(value)
        ),
        **lookup_index_fields(current_payload),
        "status": status,
        "published": published,
        "deleted": deleted,
        "manual_override": manual_override,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


def load_existing_lesson_questions(
    collection_ref,
) -> Tuple[
    Dict[str, Tuple[Any, Dict[str, Any]]],
    Dict[str, Tuple[Any, Dict[str, Any]]],
    int,
]:
    by_import_key: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
    by_signature: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
    max_seq = 0

    for snapshot in stream_collection_with_retry(collection_ref, label="讀取既有 WordTile 題目"):
        document = snapshot.to_dict() or {}
        import_key = safe_str(document.get("import_key"))
        if import_key:
            by_import_key[import_key] = (snapshot.reference, document)

        signature = existing_source_signature(document)
        if signature and signature.strip("|"):
            by_signature.setdefault(signature, (snapshot.reference, document))

        max_seq = max(max_seq, extract_seq(snapshot.id, document))

    return by_import_key, by_signature, max_seq



def is_batch_too_big_error(exc: Exception) -> bool:
    """判斷是否為 Firestore 單次 Commit 請求過大的錯誤。"""
    message = str(exc).lower()
    message_match = any(fragment in message for fragment in (
        "transaction too big",
        "request too large",
        "request payload size exceeds",
        "maximum request size",
    ))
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
        description="上傳 WordTile 至 hakka_lesson，並同步建立後台索引。"
    )
    parser.add_argument("--service-account", default=SERVICE_ACCOUNT_JSON)
    parser.add_argument("--src-root", default=DEFAULT_SRC_ROOT)
    parser.add_argument("--audio-manifest", default=DEFAULT_AUDIO_MANIFEST)
    parser.add_argument("--lesson-map", default="")

    parser.add_argument("--bank-root", default=DEFAULT_BANK_ROOT)
    parser.add_argument("--question-collection", default=DEFAULT_QUESTION_COLLECTION)
    parser.add_argument("--admin-index-collection", default=DEFAULT_ADMIN_INDEX_COLLECTION)
    parser.add_argument("--lesson-index-collection", default=DEFAULT_LESSON_INDEX_COLLECTION)
    parser.add_argument("--catalog-collection", default=DEFAULT_CATALOG_COLLECTION)

    parser.add_argument("--language-key", default=DEFAULT_LANGUAGE_KEY)
    parser.add_argument("--language-code", default=DEFAULT_LANGUAGE_CODE)
    parser.add_argument("--language-name", default=DEFAULT_LANGUAGE_NAME)

    parser.add_argument("--include-big", nargs="*", default=[])
    parser.add_argument("--include-small", nargs="*", default=[])
    parser.add_argument("--include-lesson", nargs="*", default=[])
    parser.add_argument("--exclude-big", nargs="*", default=[])
    parser.add_argument("--exclude-small", nargs="*", default=[])

    parser.add_argument("--min-hanji", type=int, default=DEFAULT_MIN_HANJI)
    parser.add_argument("--max-hanji", type=int, default=DEFAULT_MAX_HANJI)
    parser.add_argument(
        "--batch-writes", "--batch-size",
        dest="batch_writes",
        type=int,
        default=DEFAULT_BATCH_WRITE_LIMIT,
        help=(
            "Firestore 每次 commit 的目標寫入次數；每題會寫入題目與後台索引共 2 次。"
            "預設 400；若資料總量超過 Firestore 限制，程式會自動拆半重試。"
            "--batch-size 保留為相容別名。"
        ),
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not 2 <= args.batch_writes <= 400:
        raise ValueError(
            "--batch-writes 必須介於 2 到 400；每題會雙寫 2 次"
        )
    if args.min_hanji > 0 and args.max_hanji > 0 and args.min_hanji > args.max_hanji:
        raise ValueError("--min-hanji 不可大於 --max-hanji")
    if safe_str(args.bank_root) == "tw_lesson":
        raise ValueError("安全中止：不允許寫入 tw_lesson")

    src_root = Path(args.src_root)
    if not src_root.exists():
        raise FileNotFoundError(f"找不到來源資料夾：{src_root}")

    csv_files = find_csv_files(src_root)
    if not csv_files:
        raise FileNotFoundError(f"{src_root} 內找不到 WordTile CSV")

    rows, skipped = read_question_rows(
        csv_files,
        set(args.include_big),
        set(args.include_small),
        set(args.exclude_big),
        set(args.exclude_small),
        args.min_hanji,
        args.max_hanji,
    )
    if not rows:
        print(f"⚠️ 篩選後沒有題目。略過統計：{skipped}")
        return

    lesson_map = load_lesson_order_map(args.lesson_map)
    include_lessons = parse_lesson_filters(args.include_lesson)
    audio_manifest = load_json_file(Path(args.audio_manifest))

    grouped: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    unknown = defaultdict(int)

    for row in rows:
        small = safe_str(row.get("small_category"))
        lesson_order = lesson_map.get(small)
        if lesson_order is None:
            unknown[small or "（空白）"] += 1
            continue
        if include_lessons and lesson_order not in include_lessons:
            continue
        grouped[f"lesson{lesson_order}"].append(row)

    if unknown:
        print("⚠️ 略過沒有 lesson 對照的小分類：")
        for name, count in sorted(unknown.items()):
            print(f"   {name!r}: {count}")

    if not grouped:
        print("⚠️ 指定條件下沒有可上傳題目。")
        return

    for lesson_rows in grouped.values():
        lesson_rows.sort(
            key=lambda item: (
                safe_str(item.get("import_key")),
                safe_str(item.get("hanji_sentence")),
            )
        )

    selected_count = sum(len(items) for items in grouped.values())

    print("==> 遊戲題庫：")
    print(f"   {args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/{args.question_collection}/{{question_id}}")
    print(f"==> 後台索引：{args.admin_index_collection}")
    print(f"==> Lesson 摘要：{args.lesson_index_collection}")
    print(f"==> 題型 Catalog：{args.catalog_collection}")
    print("==> 舊 tw_lesson 不會被寫入。")
    print(f"==> 題目數：{selected_count}")
    print(f"==> Firestore 每批目標寫入：{args.batch_writes} 次（每題 2 次）")
    print("==> 若單批資料量超過限制，會自動拆半重試。")
    print(f"==> 上傳前防呆略過：{skipped}")

    if args.dry_run:
        shown = 0
        errors = []
        for lesson_id in sorted(grouped, key=lambda x: int(x.replace("lesson", ""))):
            lesson_order = int(lesson_id.replace("lesson", ""))
            for seq, row in enumerate(grouped[lesson_id], 1):
                try:
                    build_game_payload(
                        row,
                        audio_manifest,
                        lesson_id,
                        lesson_order,
                        seq,
                        args.question_collection,
                        args.max_hanji,
                    )
                except Exception as exc:
                    errors.append({
                        "import_key": safe_str(row.get("import_key")),
                        "lesson_id": lesson_id,
                        "hanji": safe_str(row.get("hanji_sentence")),
                        "error": str(exc),
                    })
                    continue
                if shown < 12:
                    print(
                        f"   [DRY] {firestore_lesson_path(args.bank_root, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/"
                        f"{args.question_collection}/{lesson_id}-{seq}  "
                        f"{row.get('hanji_sentence', '')}"
                    )
                    shown += 1

        if errors:
            path = src_root / "_wordtile_upload_validation_errors.json"
            path.write_text(
                json.dumps(errors, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"⚠️ 驗證失敗 {len(errors)} 題：{path}")
        else:
            print("✅ 所有 WordTile 題目格式驗證通過。")
        print("✅ Dry run 完成，未連線 Firebase。")
        return

    print("🔌 連線 Firebase...")
    db = ensure_firestore(args.service_account)
    admin_index_ref = db.collection(args.admin_index_collection)

    pending_writes: List[Tuple[Any, Mapping[str, Any], bool]] = []
    created = updated = legacy_matched = manual_preserved = successful = 0
    errors = []
    lesson_stats: Dict[str, Dict[str, Any]] = {}
    catalog_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for lesson_id in sorted(grouped, key=lambda x: int(x.replace("lesson", ""))):
        lesson_order = int(lesson_id.replace("lesson", ""))
        collection_ref = (
            lesson_doc_ref(db, args.bank_root, lesson_id)
            .collection(args.question_collection)
        )
        print(f"==> {lesson_id}/{args.question_collection} ({len(grouped[lesson_id])} 題)")

        by_import, by_signature, max_seq = load_existing_lesson_questions(collection_ref)

        for row in grouped[lesson_id]:
            import_key = safe_str(row.get("import_key"))
            signature = row_source_signature(row)
            existing_pair = by_import.get(import_key)
            legacy_match = False

            if existing_pair is None:
                existing_pair = by_signature.get(signature)
                legacy_match = existing_pair is not None

            if existing_pair:
                game_ref, existing_document = existing_pair
                question_id = game_ref.id
                seq = extract_seq(question_id, existing_document)
                if seq <= 0:
                    max_seq += 1
                    seq = max_seq
                if legacy_match:
                    legacy_matched += 1
            else:
                max_seq += 1
                seq = max_seq
                question_id = f"{lesson_id}-{seq}"
                game_ref = collection_ref.document(question_id)
                existing_document = None

            try:
                source_payload = build_game_payload(
                    row,
                    audio_manifest,
                    lesson_id,
                    lesson_order,
                    seq,
                    args.question_collection,
                    args.max_hanji,
                )
                game_patch = build_game_document_patch(
                    row,
                    source_payload,
                    question_id,
                    args.bank_root,
                    args.question_collection,
                    args.language_key,
                    args.language_code,
                    args.language_name,
                    existing_document,
                )
                manual_override = bool(
                    (existing_document or {}).get("manual_override", False)
                )
                current_payload = current_payload_for_index(
                    source_payload,
                    existing_document,
                )

                index_ref = admin_index_ref.document(
                    safe_index_id(
                        args.language_key,
                        args.question_collection,
                        question_id,
                    )
                )
                index_document = build_admin_index_document(
                    row,
                    source_payload,
                    current_payload,
                    question_id,
                    game_ref.path,
                    args.bank_root,
                    args.question_collection,
                    args.language_key,
                    args.language_code,
                    args.language_name,
                    manual_override,
                )

                lesson_stat = lesson_stats.setdefault(lesson_id, {
                    "lesson_order": lesson_order,
                    "bigs": set(),
                    "smalls": set(),
                    "count": 0,
                    "published": 0,
                    "audio_missing": 0,
                    "lookup_missing": 0,
                })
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

                big = safe_str(index_document.get("big_category"))
                small = safe_str(index_document.get("small_category"))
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
                if big or small:
                    catalog_stat["pairs"].add(f"{big}|||{small}")

            except Exception as exc:
                errors.append({
                    "import_key": import_key,
                    "question_id": question_id,
                    "lesson_id": lesson_id,
                    "hanji": safe_str(row.get("hanji_sentence")),
                    "source_csv": safe_str(row.get("_source_csv")),
                    "source_row": safe_str(row.get("_source_row")),
                    "error": str(exc),
                })
                continue

            pending_writes.append((game_ref, game_patch, True))
            pending_writes.append((index_ref, index_document, True))
            successful += 1

            if existing_document is None:
                created += 1
            else:
                updated += 1
                if manual_override:
                    manual_preserved += 1

            merged_cache = {**(existing_document or {}), **game_patch}
            by_import[import_key] = (game_ref, merged_cache)
            by_signature[signature] = (game_ref, merged_cache)

            if len(pending_writes) >= args.batch_writes:
                commit_set_operations(
                    db,
                    pending_writes,
                    label=f"{lesson_id}/{args.question_collection}",
                )
                pending_writes = []
                print(f"   已完成 {successful}/{selected_count} 題")

    if pending_writes:
        commit_set_operations(db, pending_writes, label="最後一批題目")

    summary_operations: List[Tuple[Any, Mapping[str, Any], bool]] = []

    for lesson_id, stat in lesson_stats.items():
        lesson_ref = db.collection(args.lesson_index_collection).document(
            safe_doc_id(args.language_key, lesson_id)
        )
        lesson_patch = {
            "language_key": args.language_key,
            "language_code": args.language_code,
            "language_name": args.language_name,
            "bank_root": args.bank_root,
            "lesson_id": lesson_id,
            "lesson_order": stat["lesson_order"],
            "big_categories": firestore.ArrayUnion(sorted(stat["bigs"])),
            "small_categories": firestore.ArrayUnion(sorted(stat["smalls"])),
            "question_type_counts": {
                args.question_collection: stat["count"]
            },
            "question_type_labels": {
                args.question_collection: "句子重組"
            },
            "published_counts": {
                args.question_collection: stat["published"]
            },
            "audio_missing_counts": {
                args.question_collection: stat["audio_missing"]
            },
            "lookup_missing_counts": {
                args.question_collection: stat["lookup_missing"]
            },
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        summary_operations.append((lesson_ref, lesson_patch, True))

    for (lesson_id, question_type), stat in catalog_stats.items():
        catalog_ref = db.collection(args.catalog_collection).document(
            safe_doc_id(args.language_key, lesson_id, question_type)
        )
        catalog_patch = {
            "language_key": args.language_key,
            "language_code": args.language_code,
            "language_name": args.language_name,
            "bank_root": args.bank_root,
            "lesson_id": lesson_id,
            "lesson_order": stat["lesson_order"],
            "question_type": question_type,
            "question_type_label": "句子重組",
            "big_categories": sorted(stat["bigs"]),
            "small_categories": sorted(stat["smalls"]),
            "category_pairs": sorted(stat["pairs"]),
            "total_count": stat["count"],
            "published_count": stat["published"],
            "audio_missing_count": stat["audio_missing"],
            "lookup_missing_count": stat["lookup_missing"],
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        summary_operations.append((catalog_ref, catalog_patch, True))

    if summary_operations:
        commit_set_operations(db, summary_operations, label="摘要索引")

    bank_meta_doc = (
        bank_meta_ref(db, args.bank_root)
    )
    bank_meta_doc.set({
        "bank_root": args.bank_root,
        "language_key": args.language_key,
        "language_code": args.language_code,
        "language_name": args.language_name,
        "question_collections": {
            args.question_collection: True
        },
        "admin_index_collection": args.admin_index_collection,
        "last_import_question_type": args.question_collection,
        "last_import_success_count": successful,
        "last_import_error_count": len(errors),
        "updated_at": firestore.SERVER_TIMESTAMP,
    }, merge=True)

    if errors:
        error_path = src_root / "_wordtile_upload_errors.json"
        error_path.write_text(
            json.dumps(errors, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"⚠️ 有 {len(errors)} 題未上傳：{error_path}")

    print("\n✅ WordTile 上傳完成")
    print(f"   新增：{created}")
    print(f"   更新：{updated}")
    print(f"   舊文件內容簽章配對：{legacy_matched}")
    print(f"   保留後台人工內容：{manual_preserved}")
    print(f"   成功：{successful}")
    print(f"   失敗：{len(errors)}")
    print(f"   上傳前略過：{skipped}")
    print(
        f"   遊戲路徑：{args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print(f"   後台索引：{args.admin_index_collection}")
    print(f"   Lesson 摘要：{args.lesson_index_collection}")
    print(f"   題型 Catalog：{args.catalog_collection}")


if __name__ == "__main__":
    main()
