# -*- coding: utf-8 -*-
"""
upload_typein_by_cat_v2.py

將 typein/<大分類>/<小分類>.csv 上傳到新版客語題庫，
並同步建立後台索引、Lesson 摘要與題型 Catalog。

正式題庫：
    hakka_lesson/{dialect}/lessons/{lesson_id}/typein/{question_id}

後台索引：
    question_admin_index_v1_hakka_{dialect}/hakka__typein__{question_id}

規則：
1. 完全不寫入 tw_lesson。
2. 漢字句或華語句含任何 Latin／客語標音字母時略過。
3. 漢字句與華語句皆須在 20 個 CJK 字以內；標點、空白不算。
4. 同一來源重新匯入沿用原 question_id。
5. manual_override=true 時不覆蓋正式遊戲內容。
6. 保留既有 lookup、lookup_v1、lookup_v2 與其他擴充欄位。
7. Firestore 每批最多嘗試寫入 400 次；若請求總大小超過限制，會自動拆半重試。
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

DEFAULT_SRC_ROOT = "typein"
DEFAULT_SENTENCE_AUDIO_MANIFEST = "sentence_audio_manifest.json"
DEFAULT_WORD_AUDIO_MANIFEST = "words_audio_manifest.json"

DEFAULT_BANK_ROOT = "hakka_lesson"
DEFAULT_QUESTION_COLLECTION = "typein"

DEFAULT_ADMIN_INDEX_COLLECTION = "question_admin_index_v1"
DEFAULT_LESSON_INDEX_COLLECTION = "question_admin_lesson_index_v1"
DEFAULT_CATALOG_COLLECTION = "question_admin_catalog_v1"

DEFAULT_LANGUAGE_KEY = "hakka"
DEFAULT_LANGUAGE_CODE = "hak-TW"
DEFAULT_LANGUAGE_NAME = "客語"

DEFAULT_MAX_SENTENCE_HANJI = 20
DEFAULT_BATCH_WRITE_LIMIT = 400
GAME_DOCUMENT_VERSION = 2
SOURCE_SCHEMA_VERSION = "2"


from hakka_common import load_category_map, default_lesson_map, lesson_doc_ref, bank_meta_ref, firestore_lesson_path
CATEGORY_MAP = load_category_map()


LESSON_ORDER_BY_SMALL = default_lesson_map()


REQUIRED_COLUMNS = {
    "qid", "lex_id", "sense_id",
    "lex_hanji", "lex_hakka", "lex_audio",
    "ex_hanji", "ex_hakka", "ex_huayu", "ex_audio",
    "target_tokens", "token_hanji", "token_lex_ids", "token_audio",
    "sentence_hakka_variants", "sentence_hanji_variants",
    "prompt_hanji_mask", "prompt_hakka_mask",
    "answer_hanji", "answer_hakka", "answer_hakka_key",
    "accepted_hanji", "accepted_hakka", "accepted_hakka_keys",
    "big_category", "small_category",
}


_CJK_RE = re.compile(
    r"[\u3400-\u4DBF\u4E00-\u9FFF"
    r"\uF900-\uFAFF"
    r"\U00020000-\U0002A6DF"
    r"\U0002A700-\U0002B73F"
    r"\U0002B740-\U0002B81F"
    r"\U0002B820-\U0002CEAF"
    r"\U0002CEB0-\U0002EBEF"
    r"\U00030000-\U0003134F]"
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
        return int(float(str(value).strip()))
    except Exception:
        return default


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


def han_char_count(value: Any) -> int:
    return len(_CJK_RE.findall(safe_str(value)))


def contains_latin_or_hakka(value: Any) -> bool:
    for ch in safe_str(value):
        if ch == "ⁿ":
            return True
        try:
            name = unicodedata.name(ch)
        except ValueError:
            continue
        if "LATIN" in name and ch.isalpha():
            return True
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
        raise ValueError(f"{field_name} 不是合法 JSON：{text[:120]}") from exc
    if not isinstance(result, list):
        raise ValueError(f"{field_name} 必須是 JSON 陣列")
    return result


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
    for name, order in raw.items():
        category = safe_str(name)
        number = safe_int(order, 0)
        if not category or number <= 0:
            raise ValueError(f"lesson map 內容錯誤：{name!r}={order!r}")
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
        raise RuntimeError("尚未安裝 firebase-admin")
    if not firebase_admin._apps:
        cred = credentials.Certificate(service_account_path)
        firebase_admin.initialize_app(cred)
    return firestore.client()


def build_indices() -> Tuple[Dict[str, int], Dict[str, int]]:
    big_to_group: Dict[str, int] = {}
    small_to_section: Dict[str, int] = {}
    section = 1
    for group, (big, smalls) in enumerate(CATEGORY_MAP.items(), start=1):
        big_to_group[big] = group
        for small in smalls:
            small_to_section[small] = section
            section += 1
    return big_to_group, small_to_section


def extract_seq(question_id: str, document: Mapping[str, Any]) -> int:
    seq = safe_int(document.get("seq"), 0)
    if seq > 0:
        return seq
    match = re.search(r"-(\d+)$", question_id)
    return int(match.group(1)) if match else 0


def difficulty_from_tokens(tokens: Sequence[Any]) -> int:
    count = len(tokens)
    if count <= 7:
        return 1
    if count <= 10:
        return 2
    return 3


def find_csv_files(src_root: Path) -> List[Path]:
    return sorted(
        path for path in src_root.rglob("*.csv")
        if not path.name.startswith("_")
        and "_gui_backups" not in path.parts
    )


def source_signature_from_values(
    lex_id: Any,
    sense_id: Any,
    ex_hanji: Any,
    ex_hakka: Any,
    ex_huayu: Any,
    prompt_hanji_mask: Any,
    prompt_hakka_mask: Any,
    small_category: Any,
) -> str:
    return "|".join([
        normalize_search_text(lex_id),
        normalize_search_text(sense_id),
        normalize_search_text(ex_hanji),
        normalize_search_text(ex_hakka),
        normalize_search_text(ex_huayu),
        normalize_search_text(prompt_hanji_mask),
        normalize_search_text(prompt_hakka_mask),
        normalize_search_text(small_category),
    ])


def row_source_signature(row: Mapping[str, Any]) -> str:
    return source_signature_from_values(
        row.get("lex_id"), row.get("sense_id"),
        row.get("ex_hanji"), row.get("ex_hakka"), row.get("ex_huayu"),
        row.get("prompt_hanji_mask"), row.get("prompt_hakka_mask"),
        row.get("small_category"),
    )


def existing_source_signature(document: Mapping[str, Any]) -> str:
    lex = document.get("lex", {})
    example = document.get("example", {})
    prompt = document.get("prompt", {})
    if not isinstance(lex, Mapping): lex = {}
    if not isinstance(example, Mapping): example = {}
    if not isinstance(prompt, Mapping): prompt = {}
    return source_signature_from_values(
        document.get("target_lex_id") or lex.get("id"),
        document.get("target_sense_id") or lex.get("sense_id"),
        example.get("hanji"), example.get("hakka"), example.get("mandarin"),
        prompt.get("hanji_mask"), prompt.get("hakka_mask"),
        document.get("small_category"),
    )


def deterministic_import_key(row: Mapping[str, Any]) -> str:
    existing = safe_str(row.get("import_key"))
    if existing:
        return existing
    digest = hashlib.sha1(row_source_signature(row).encode("utf-8")).hexdigest()[:24]
    return f"typein_{digest}"


def read_question_rows(
    csv_files: Sequence[Path],
    include_big: Set[str],
    include_small: Set[str],
    exclude_big: Set[str],
    exclude_small: Set[str],
    max_sentence_hanji: int,
) -> Tuple[List[Dict[str, str]], Counter]:
    rows: List[Dict[str, str]] = []
    seen: Set[str] = set()
    skipped: Counter = Counter()

    for csv_path in csv_files:
        df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        missing = sorted(REQUIRED_COLUMNS - set(df.columns))
        if missing:
            raise ValueError(f"{csv_path} 缺少欄位：{missing}")

        for row_number, series in df.iterrows():
            item = {column: safe_str(series.get(column)) for column in df.columns}
            big = item.get("big_category", "")
            small = item.get("small_category", "")

            if include_big and big not in include_big: continue
            if include_small and small not in include_small: continue
            if big in exclude_big or small in exclude_small: continue

            ex_hanji = item.get("ex_hanji", "")
            ex_huayu = item.get("ex_huayu", "")

            if contains_latin_or_hakka(ex_hanji):
                skipped["hanji_contains_latin_or_hakka"] += 1
                continue
            if contains_latin_or_hakka(ex_huayu):
                skipped["huayu_contains_latin_or_hakka"] += 1
                continue
            if max_sentence_hanji > 0 and han_char_count(ex_hanji) > max_sentence_hanji:
                skipped["hanji_over_max"] += 1
                continue
            if (
                max_sentence_hanji > 0
                and ex_huayu
                and han_char_count(ex_huayu) > max_sentence_hanji
            ):
                skipped["huayu_over_max"] += 1
                continue

            import_key = deterministic_import_key(item)
            if import_key in seen:
                skipped["duplicate_import_key"] += 1
                continue

            item["import_key"] = import_key
            item["schema_version"] = safe_str(item.get("schema_version")) or SOURCE_SCHEMA_VERSION
            item["question_type"] = safe_str(item.get("question_type")) or "typein_example"
            item["status"] = safe_str(item.get("status")) or "active"
            item["_source_csv"] = str(csv_path)
            item["_source_row"] = str(row_number + 2)

            seen.add(import_key)
            rows.append(item)

    return rows, skipped


def validate_parallel_arrays(
    target_tokens: List[Any],
    token_hanji: List[Any],
    token_lex_ids: List[Any],
    token_audio: List[Any],
    sentence_hakka_variants: List[Any],
    sentence_hanji_variants: List[Any],
) -> None:
    lengths = {
        len(target_tokens), len(token_hanji), len(token_lex_ids),
        len(token_audio), len(sentence_hakka_variants), len(sentence_hanji_variants),
    }
    if len(lengths) != 1:
        raise ValueError(
            "Typein token 陣列長度不一致："
            f"target={len(target_tokens)}, hanji={len(token_hanji)}, "
            f"lex={len(token_lex_ids)}, audio={len(token_audio)}, "
            f"hakka_variants={len(sentence_hakka_variants)}, "
            f"hanji_variants={len(sentence_hanji_variants)}"
        )


def build_game_payload(
    row: Mapping[str, Any],
    sentence_manifest: Mapping[str, Any],
    word_manifest: Mapping[str, Any],
    lesson_id: str,
    lesson_order: int,
    seq: int,
    group_id: str,
    section_id: str,
    question_collection: str,
) -> Dict[str, Any]:
    target_tokens = parse_json_list(row.get("target_tokens"), "target_tokens")
    token_hanji = parse_json_list(row.get("token_hanji"), "token_hanji")
    token_lex_ids = parse_json_list(row.get("token_lex_ids"), "token_lex_ids")
    token_audio = parse_json_list(row.get("token_audio"), "token_audio")
    hakka_variants = parse_json_list(
        row.get("sentence_hakka_variants"), "sentence_hakka_variants"
    )
    hanji_variants = parse_json_list(
        row.get("sentence_hanji_variants"), "sentence_hanji_variants"
    )
    validate_parallel_arrays(
        target_tokens, token_hanji, token_lex_ids, token_audio,
        hakka_variants, hanji_variants,
    )

    accepted_hanji = parse_json_list(row.get("accepted_hanji"), "accepted_hanji")
    accepted_hakka = parse_json_list(row.get("accepted_hakka"), "accepted_hakka")
    accepted_hakka_keys = parse_json_list(
        row.get("accepted_hakka_keys"), "accepted_hakka_keys"
    )

    ex_hanji = safe_str(row.get("ex_hanji"))
    ex_hakka = safe_str(row.get("ex_hakka"))
    ex_huayu = safe_str(row.get("ex_huayu"))

    sentence_audio = audio_manifest_lookup(row.get("ex_audio"), sentence_manifest)
    lex_audio = audio_manifest_lookup(row.get("lex_audio"), word_manifest)

    prompt_hanji_mask = safe_str(row.get("prompt_hanji_mask"))
    prompt_hakka_mask = safe_str(row.get("prompt_hakka_mask"))
    available_modes: List[str] = []
    if prompt_hanji_mask:
        available_modes.append("hanji")
    if prompt_hakka_mask:
        available_modes.append("hakka")

    status = safe_str(row.get("status")) or "active"
    difficulty = difficulty_from_tokens(target_tokens)

    return {
        "kind": question_collection,
        "published": status == "active",
        "status": status,
        "version": GAME_DOCUMENT_VERSION,
        "title": f"{safe_str(row.get('small_category'))} {seq}",
        "big_category": safe_str(row.get("big_category")),
        "small_category": safe_str(row.get("small_category")),
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "group_id": group_id,
        "section_id": section_id,
        "seq": seq,
        "difficulty": difficulty,
        "qid": safe_str(row.get("qid")),
        "target_lex_id": safe_str(row.get("lex_id")),
        "target_sense_id": safe_str(row.get("sense_id")),
        "tags": [
            f"topic/{safe_str(row.get('big_category'))}",
            f"topic/{safe_str(row.get('small_category'))}",
        ],
        "lex": {
            "id": safe_str(row.get("lex_id")),
            "sense_id": safe_str(row.get("sense_id")),
            "hanji": safe_str(row.get("lex_hanji")),
            "hakka": safe_str(row.get("lex_hakka")),
            "audio": lex_audio["gs"],
            "audio_url": lex_audio["url"],
            "filename": lex_audio["name"],
            "audio_name": lex_audio["name"],
        },
        "example": {
            "hanji": ex_hanji,
            "hakka": ex_hakka,
            "mandarin": ex_huayu,
            "audio": sentence_audio["gs"],
            "audio_url": sentence_audio["url"],
            "filename": sentence_audio["name"],
        },
        "prompt": {
            "hanji_mask": prompt_hanji_mask,
            "hakka_mask": prompt_hakka_mask,
            "available_modes": available_modes,
        },
        "answer": {
            "hanji": safe_str(row.get("answer_hanji")),
            "hakka": safe_str(row.get("answer_hakka")),
            "hakka_key": safe_str(row.get("answer_hakka_key")),
            "accepted_hanji": accepted_hanji,
            "accepted_hakka": accepted_hakka,
            "accepted_hakka_keys": accepted_hakka_keys,
        },
        "content": {
            "sentence_text_hanji": ex_hanji,
            "sentence_text_hakka": ex_hakka,
            "sentence_text_mandarin": ex_huayu,
            "target_tokens": target_tokens,
            "token_hanji": token_hanji,
            "token_lex_ids": token_lex_ids,
            "token_audio": token_audio,
            # 舊 Typein 文件以 JSON 字串保存這兩個欄位，維持相容。
            "sentence_hakka_variants": json.dumps(
                hakka_variants, ensure_ascii=False
            ),
            "sentence_hanji_variants": json.dumps(
                hanji_variants, ensure_ascii=False
            ),
            "audio": {
                "lex_gs": lex_audio["gs"],
                "lex_url": lex_audio["url"],
                "ex_gs": sentence_audio["gs"],
                "ex_url": sentence_audio["url"],
            },
        },
    }


def merge_map(old_value: Any, new_value: Any) -> Dict[str, Any]:
    merged: Dict[str, Any] = {}
    if isinstance(old_value, Mapping):
        merged.update(dict(old_value))
    if isinstance(new_value, Mapping):
        merged.update(dict(new_value))
    return merged


def merge_payload_with_existing_enrichment(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    merged = dict(source_payload)
    if not existing:
        return merged

    for field in ("lex", "example", "prompt", "answer", "content", "data"):
        old_value = existing.get(field)
        new_value = source_payload.get(field)
        if isinstance(old_value, Mapping) or isinstance(new_value, Mapping):
            merged[field] = merge_map(old_value, new_value)

    for field in ("lookup", "lookup_v1", "lookup_v2"):
        if field in existing and field not in source_payload:
            merged[field] = existing[field]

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
        "source_question_type": safe_str(row.get("question_type")) or "typein_example",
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
    errors = lookup.get("errors", [])
    if not isinstance(zones, list): zones = []
    if not isinstance(errors, list): errors = []

    present = bool(lookup) and bool(
        zones
        or lookup.get("tokens")
        or lookup.get("generated_at")
        or lookup.get("enabled") is True
        or safe_str(lookup.get("status")) in {"ready", "completed", "pass"}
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
        "lookup_has_error": bool(errors),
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
    content = current_payload.get("content", {})
    lex = current_payload.get("lex", {})
    prompt = current_payload.get("prompt", {})
    if not isinstance(example, Mapping): example = source_payload.get("example", {})
    if not isinstance(content, Mapping): content = source_payload.get("content", {})
    if not isinstance(lex, Mapping): lex = source_payload.get("lex", {})
    if not isinstance(prompt, Mapping): prompt = source_payload.get("prompt", {})

    hanji = safe_str(example.get("hanji"))
    hakka = safe_str(example.get("hakka"))
    mandarin = safe_str(example.get("mandarin"))
    lesson_order = safe_int(
        current_payload.get("lesson_order", source_payload.get("lesson_order", 0)), 0
    )
    seq = safe_int(current_payload.get("seq", source_payload.get("seq", 0)), 0)
    status = safe_str(current_payload.get("status")) or "active"
    published = bool(current_payload.get("published", status == "active"))
    deleted = bool(current_payload.get("deleted", False))
    audio_present = bool(
        example.get("audio") or example.get("audio_url")
        or (content.get("audio") or {}).get("ex_gs")
        or (content.get("audio") or {}).get("ex_url")
    )

    target_tokens = content.get("target_tokens", [])
    if not isinstance(target_tokens, list): target_tokens = []

    return {
        "index_version": 2,
        "question_id": question_id,
        "import_key": safe_str(row.get("import_key")),
        "language_key": language_key,
        "language_code": language_code,
        "language_name": language_name,
        "bank_root": bank_root,
        "question_type": question_collection,
        "source_question_type": safe_str(row.get("question_type")) or "typein_example",
        "lesson_id": safe_str(current_payload.get("lesson_id")) or safe_str(source_payload.get("lesson_id")),
        "lesson_order": lesson_order,
        "seq": seq,
        "difficulty": str(current_payload.get("difficulty") or source_payload.get("difficulty") or 1),
        "big_category": safe_str(current_payload.get("big_category")) or safe_str(source_payload.get("big_category")),
        "small_category": safe_str(current_payload.get("small_category")) or safe_str(source_payload.get("small_category")),
        "source_path": source_path,
        "source_example_id": safe_str(row.get("qid")),
        "target_lex_id": safe_str(current_payload.get("target_lex_id")) or safe_str(lex.get("id")),
        "target_sense_id": safe_str(current_payload.get("target_sense_id")) or safe_str(lex.get("sense_id")),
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
        "mandarin_char_count": han_char_count(mandarin),
        "audio_filename": safe_str(example.get("filename")),
        "audio_present": audio_present,
        "token_count": len(target_tokens),
        "available_modes": prompt.get("available_modes", []),
        "option_count": 0,
        "option_audio_present_count": 0,
        "option_audio_missing_count": 0,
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

    for snap in stream_collection_with_retry(collection_ref, label="讀取既有 Typein 題目"):
        document = snap.to_dict() or {}
        import_key = safe_str(document.get("import_key"))
        if import_key:
            by_import_key[import_key] = (snap.reference, document)
        signature = existing_source_signature(document)
        if signature and signature.strip("|"):
            by_signature.setdefault(signature, (snap.reference, document))
        max_seq = max(max_seq, extract_seq(snap.id, document))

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
        description="上傳 Typein 至 hakka_lesson，並同步建立後台索引。"
    )
    parser.add_argument("--service-account", default=SERVICE_ACCOUNT_JSON)
    parser.add_argument("--src-root", default=DEFAULT_SRC_ROOT)
    parser.add_argument(
        "--sentence-audio-manifest",
        default=DEFAULT_SENTENCE_AUDIO_MANIFEST,
    )
    parser.add_argument(
        "--word-audio-manifest",
        default=DEFAULT_WORD_AUDIO_MANIFEST,
    )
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

    parser.add_argument(
        "--max-sentence-hanji",
        type=int,
        default=DEFAULT_MAX_SENTENCE_HANJI,
        help="漢字與華語句最多 CJK 字數；預設 20，0 表示不限制",
    )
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
    if safe_str(args.bank_root) == "tw_lesson":
        raise ValueError("安全中止：這支 Typein uploader 不允許寫入 tw_lesson")

    src_root = Path(args.src_root)
    if not src_root.exists():
        raise FileNotFoundError(f"找不到來源資料夾：{src_root}")

    csv_files = find_csv_files(src_root)
    if not csv_files:
        raise FileNotFoundError(f"{src_root} 內找不到 Typein CSV")

    rows, skipped = read_question_rows(
        csv_files=csv_files,
        include_big=set(args.include_big),
        include_small=set(args.include_small),
        exclude_big=set(args.exclude_big),
        exclude_small=set(args.exclude_small),
        max_sentence_hanji=args.max_sentence_hanji,
    )
    if not rows:
        print(f"⚠️ 篩選後沒有 Typein 題目。略過統計：{dict(skipped)}")
        return

    lesson_map = load_lesson_order_map(args.lesson_map)
    include_lesson_orders = parse_lesson_filters(args.include_lesson)
    sentence_manifest = load_json_file(Path(args.sentence_audio_manifest))
    word_manifest = load_json_file(Path(args.word_audio_manifest))
    big_to_group, small_to_section = build_indices()

    grouped_rows: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    unknown_categories: Counter = Counter()

    for row in rows:
        small = safe_str(row.get("small_category"))
        lesson_order = lesson_map.get(small)
        if lesson_order is None:
            unknown_categories[small or "（空白）"] += 1
            continue
        if include_lesson_orders and lesson_order not in include_lesson_orders:
            continue
        grouped_rows[f"lesson{lesson_order}"].append(row)

    for values in grouped_rows.values():
        values.sort(key=lambda item: (item.get("import_key", ""), item.get("qid", "")))

    if unknown_categories:
        print("⚠️ 略過沒有 lesson 對照的分類：")
        for category, count in sorted(unknown_categories.items()):
            print(f"   {category!r}: {count} 筆")

    selected_count = sum(len(values) for values in grouped_rows.values())
    if selected_count == 0:
        print("⚠️ 指定條件下沒有可上傳 Typein 題目。")
        return

    print("==> Typein CSV：")
    for path in csv_files:
        print(f"   {path}")
    print(
        f"==> 正式題庫：{args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print(f"==> 後台索引：{args.admin_index_collection}")
    print(f"==> Lesson 摘要：{args.lesson_index_collection}")
    print(f"==> 題型 Catalog：{args.catalog_collection}")
    print("==> 舊 tw_lesson 不會被寫入。")
    print(f"==> 漢字／華語最大字數：{args.max_sentence_hanji}")
    print(f"==> 題目數：{selected_count}")
    print(f"==> Firestore 每批最多寫入：{args.batch_writes} 次（每題 2 次）")
    print(f"==> 上傳前略過：{dict(skipped)}")

    if args.dry_run:
        errors: List[Dict[str, str]] = []
        shown = 0
        for lesson_id in sorted(
            grouped_rows,
            key=lambda value: int(value.replace("lesson", "")),
        ):
            lesson_order = int(lesson_id.replace("lesson", ""))
            for seq, row in enumerate(grouped_rows[lesson_id], start=1):
                big = safe_str(row.get("big_category"))
                small = safe_str(row.get("small_category"))
                try:
                    build_game_payload(
                        row=row,
                        sentence_manifest=sentence_manifest,
                        word_manifest=word_manifest,
                        lesson_id=lesson_id,
                        lesson_order=lesson_order,
                        seq=seq,
                        group_id=f"group-{big_to_group.get(big, 0)}",
                        section_id=f"s{small_to_section.get(small, 0)}",
                        question_collection=args.question_collection,
                    )
                except Exception as exc:
                    errors.append({
                        "qid": safe_str(row.get("qid")),
                        "lesson_id": lesson_id,
                        "hanji": safe_str(row.get("ex_hanji")),
                        "error": str(exc),
                    })
                    continue

                if shown < 12:
                    print(
                        f"   [DRY] {firestore_lesson_path(args.bank_root, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/"
                        f"{args.question_collection}/{lesson_id}-{seq}  "
                        f"{row.get('ex_hanji', '')}"
                    )
                    shown += 1

        if errors:
            error_path = src_root / "_typein_upload_validation_errors.json"
            error_path.write_text(
                json.dumps(errors, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"⚠️ 驗證失敗 {len(errors)} 題：{error_path}")
        else:
            print("✅ 所有 Typein 題目格式驗證通過。")
        print("✅ Dry run 完成，未連線 Firebase、未寫入任何資料。")
        return

    print("🔌 連線 Firebase...")
    db = ensure_firestore(args.service_account)
    admin_index_ref = db.collection(args.admin_index_collection)

    pending_writes: List[Tuple[Any, Mapping[str, Any], bool]] = []
    created = updated = legacy_matched = manual_preserved = successful = 0
    errors: List[Dict[str, str]] = []

    lesson_stats: Dict[str, Dict[str, Any]] = {}
    catalog_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}

    for lesson_id in sorted(
        grouped_rows,
        key=lambda value: int(value.replace("lesson", "")),
    ):
        lesson_order = int(lesson_id.replace("lesson", ""))
        collection_ref = (
            lesson_doc_ref(db, args.bank_root, lesson_id)
            .collection(args.question_collection)
        )
        print(f"==> {lesson_id}/typein ({len(grouped_rows[lesson_id])} 題)")

        by_import_key, by_signature, max_seq = load_existing_lesson_questions(
            collection_ref
        )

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
                    sentence_manifest=sentence_manifest,
                    word_manifest=word_manifest,
                    lesson_id=lesson_id,
                    lesson_order=lesson_order,
                    seq=seq,
                    group_id=f"group-{big_to_group.get(big, 0)}",
                    section_id=f"s{small_to_section.get(small, 0)}",
                    question_collection=args.question_collection,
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
                    (existing_document or {}).get("manual_override", False)
                )
                current_payload = current_payload_for_index(
                    source_payload, existing_document
                )

                index_id = safe_doc_id(
                    args.language_key,
                    args.question_collection,
                    question_id,
                )
                index_ref = admin_index_ref.document(index_id)
                index_document = build_admin_index_document(
                    row=row,
                    source_payload=source_payload,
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

                lesson_stat = lesson_stats.setdefault(lesson_id, {
                    "lesson_order": lesson_order,
                    "bigs": set(), "smalls": set(),
                    "count": 0, "published": 0,
                    "audio_missing": 0, "lookup_missing": 0,
                })
                catalog_key = (lesson_id, args.question_collection)
                catalog_stat = catalog_stats.setdefault(catalog_key, {
                    "lesson_order": lesson_order,
                    "bigs": set(), "smalls": set(), "pairs": set(),
                    "count": 0, "published": 0,
                    "audio_missing": 0, "lookup_missing": 0,
                })
                big_value = safe_str(index_document.get("big_category"))
                small_value = safe_str(index_document.get("small_category"))
                for stat in (lesson_stat, catalog_stat):
                    if big_value: stat["bigs"].add(big_value)
                    if small_value: stat["smalls"].add(small_value)
                    stat["count"] += 1
                    stat["published"] += int(bool(index_document.get("published")))
                    stat["audio_missing"] += int(not bool(index_document.get("audio_present")))
                    stat["lookup_missing"] += int(not bool(index_document.get("lookup_present")))
                if big_value or small_value:
                    catalog_stat["pairs"].add(f"{big_value}|||{small_value}")

            except Exception as exc:
                errors.append({
                    "import_key": import_key,
                    "question_id": question_id,
                    "lesson_id": lesson_id,
                    "hanji": safe_str(row.get("ex_hanji")),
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

            current_merged = {**(existing_document or {}), **game_patch}
            by_import_key[import_key] = (game_ref, current_merged)
            by_signature[signature] = (game_ref, current_merged)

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
            "question_type_counts": {args.question_collection: stat["count"]},
            "question_type_labels": {args.question_collection: "輸入題"},
            "published_counts": {args.question_collection: stat["published"]},
            "audio_missing_counts": {args.question_collection: stat["audio_missing"]},
            "lookup_missing_counts": {args.question_collection: stat["lookup_missing"]},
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
            "question_type_label": "輸入題",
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
    bank_meta_doc.set(
        {
            "bank_root": args.bank_root,
            "language_key": args.language_key,
            "language_code": args.language_code,
            "language_name": args.language_name,
            "question_collections": {args.question_collection: True},
            "admin_index_collection": args.admin_index_collection,
            "last_import_question_type": args.question_collection,
            "last_import_success_count": successful,
            "last_import_error_count": len(errors),
            "updated_at": firestore.SERVER_TIMESTAMP,
        },
        merge=True,
    )

    if errors:
        error_path = src_root / "_typein_upload_errors.json"
        error_path.write_text(
            json.dumps(errors, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"⚠️ 有 {len(errors)} 題未上傳：{error_path}")

    print("\n✅ Typein 上傳完成")
    print(f"   新增：{created}")
    print(f"   更新：{updated}")
    print(f"   舊文件內容簽章配對：{legacy_matched}")
    print(f"   保留後台人工內容：{manual_preserved}")
    print(f"   成功：{successful}")
    print(f"   失敗：{len(errors)}")
    print(f"   上傳前略過：{dict(skipped)}")
    print(
        f"   遊戲路徑：{args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print(f"   後台索引：{args.admin_index_collection}")
    print(f"   Lesson 摘要：{args.lesson_index_collection}")
    print(f"   題型 Catalog：{args.catalog_collection}")


if __name__ == "__main__":
    main()
