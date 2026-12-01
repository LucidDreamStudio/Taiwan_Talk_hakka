# -*- coding: utf-8 -*-
"""
upload_mcq_by_cat.py

用途
----
把 build_mcq_csvs.py 產生的 MCQ CSV 上傳到「新的語言專屬題庫」，
同時建立一份供後台跨題型搜尋與管理的索引。

遊戲題庫路徑仍維持原本結構：
    {bank_root}/{lesson_id}/{question_collection}/{question_id}

客語預設：
    hakka_lesson/lesson1/mcq/lesson1-1

未來客語可改用：
    hakka_lesson_v1/lesson1/mcq/lesson1-1

後台索引：
    question_admin_index_v1/{language_key}__{question_collection}__{question_id}

設計原則
--------
1. 完全不寫入舊的 tw_lesson。
2. 題型仍各自放在自己的 collection，例如 mcq、typein、speak。
3. 遊戲端既有文件格式盡量保持不變，只需改題庫根集合。
4. CSV 不包含切字欄位；本腳本也不處理即時釋義 token。
5. 同時建立後台索引，後台可依語言、題型、漢字、羅馬字、釋義搜尋。
6. 文件已有 manual_override=true 時，重新匯入不覆蓋目前遊戲內容，
   只更新 source_snapshot，保留後台人工修改。
7. 同一 import_key 重新上傳會沿用原 question_id；新題才接續流水號。
8. 可用 --include-lesson 15 僅上傳 lesson15 做測試。
9. 重新匯入時保留既有 data/content 中非 CSV 來源欄位，例如 content.lookup 即時釋義資料。

CSV 預期欄位
------------
schema_version, import_key, question_type, source_example_id,
lex_id, sense_id, ex_hanji, ex_hakka, ex_mandarin, ex_audio,
big_category, small_category, correct_index,
options_hanji, options_hakka, options_mandarin, options_audio, status
"""

from __future__ import annotations

import argparse
import os
import time
import json
import re
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import pandas as pd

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


SERVICE_ACCOUNT_JSON = "taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json"

DEFAULT_SRC_ROOT = "mcq"
DEFAULT_MASTER_FILENAME = "_all_mcq_questions.csv"
DEFAULT_AUDIO_MANIFEST = "sentence_audio_manifest.json"

# 新客語題庫根集合，不碰舊 tw_lesson。
DEFAULT_BANK_ROOT = "hakka_lesson"
DEFAULT_QUESTION_COLLECTION = "mcq"

# 後台統一索引。所有語言、所有題型都可以寫入這裡。
DEFAULT_ADMIN_INDEX_COLLECTION = "question_admin_index_v1"
DEFAULT_LESSON_INDEX_COLLECTION = "question_admin_lesson_index_v1"
DEFAULT_CATALOG_COLLECTION = "question_admin_catalog_v1"

DEFAULT_LANGUAGE_KEY = "hakka"
DEFAULT_LANGUAGE_CODE = "hak-TW"
DEFAULT_LANGUAGE_NAME = "客語"

DEFAULT_BATCH_SIZE = 200  # 每題雙寫兩份文件，保持低於 Firestore 500 writes 限制。
GAME_DOCUMENT_VERSION = 2


from hakka_common import load_category_map, default_lesson_map, lesson_doc_ref, bank_meta_ref, firestore_lesson_path
CATEGORY_MAP = load_category_map()


LESSON_ORDER_BY_SMALL = default_lesson_map()


REQUIRED_COLUMNS = {
    "import_key",
    "question_type",
    "source_example_id",
    "lex_id",
    "sense_id",
    "ex_hanji",
    "ex_hakka",
    "ex_mandarin",
    "ex_audio",
    "big_category",
    "small_category",
    "correct_index",
    "options_hanji",
    "options_hakka",
    "options_mandarin",
    "options_audio",
    "status",
}


# =========================================================
# 一般工具
# =========================================================
def safe_str(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    return "" if text.lower() in {"", "none", "null"} else text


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
        words = [word for word in re.split(r"[\s\-_/，。！？、；：,.!?;:()\[\]{}]+", text) if word]
        for word in words:
            add(word)
        for width in (2, 3):
            for start in range(0, len(words) - width + 1):
                add(" ".join(words[start:start + width]))
    return terms


def safe_doc_id(*parts: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", "__".join(parts))


def parse_json_list(value: Any, field_name: str) -> List[str]:
    text = safe_str(value)
    if not text:
        return []

    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"{field_name} 不是合法 JSON 陣列：{text[:100]}") from exc

    if not isinstance(parsed, list):
        raise ValueError(f"{field_name} 必須是 JSON 陣列")

    return [safe_str(item) for item in parsed]


def parse_int(value: Any, field_name: str) -> int:
    text = safe_str(value)
    try:
        return int(text)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 不是整數：{text!r}") from exc


def load_json_file(path: Path) -> Dict[str, Any]:
    if not path.exists():
        print(f"⚠️ 找不到 JSON：{path}，將使用空資料。")
        return {}

    with path.open("r", encoding="utf-8") as handle:
        data = json.load(handle)

    if not isinstance(data, dict):
        raise ValueError(f"JSON 根節點必須是 object：{path}")

    return data


def parse_lesson_filters(values: Sequence[str]) -> Set[int]:
    """
    接受：15、lesson15、Lesson15。
    回傳 lesson 序號集合，例如 {15}。
    """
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

        lesson_order = int(match.group(1))
        if lesson_order <= 0:
            raise ValueError(f"lesson 必須大於 0：{raw!r}")

        result.add(lesson_order)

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


def audio_manifest_lookup(filename: str, manifest: Mapping[str, Any]) -> Dict[str, Any]:
    name = safe_str(filename)
    if not name:
        return {"name": "", "gs": "", "url": "", "present": False}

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
        raise RuntimeError("尚未安裝 firebase-admin，請先執行：pip install firebase-admin")

    if not firebase_admin._apps:
        credential = credentials.Certificate(service_account_path)
        firebase_admin.initialize_app(credential)

    return firestore.client()


def chunks(values: Sequence[Any], size: int) -> Iterable[Sequence[Any]]:
    for start in range(0, len(values), size):
        yield values[start:start + size]


def safe_index_id(language_key: str, question_collection: str, question_id: str) -> str:
    raw = f"{language_key}__{question_collection}__{question_id}"
    return re.sub(r"[^A-Za-z0-9_-]+", "_", raw)


def extract_seq(question_id: str, document: Mapping[str, Any]) -> int:
    try:
        seq = int(document.get("seq", 0))
        if seq > 0:
            return seq
    except (TypeError, ValueError):
        pass

    match = re.search(r"-(\d+)$", question_id)
    return int(match.group(1)) if match else 0


# =========================================================
# CSV 讀取
# =========================================================
def find_csv_files(src_root: Path, master_filename: str) -> List[Path]:
    master_path = src_root / master_filename
    if master_path.exists():
        return [master_path]

    return sorted(
        path
        for path in src_root.rglob("*.csv")
        if not path.name.startswith("_")
    )


def read_question_rows(
    csv_files: Sequence[Path],
    include_big: Set[str],
    include_small: Set[str],
    exclude_big: Set[str],
    exclude_small: Set[str],
) -> List[Dict[str, str]]:
    rows: List[Dict[str, str]] = []
    seen_import_keys: Set[str] = set()

    for csv_path in csv_files:
        dataframe = pd.read_csv(csv_path, dtype=str, keep_default_na=False)

        missing = sorted(REQUIRED_COLUMNS - set(dataframe.columns))
        if missing:
            raise ValueError(f"{csv_path} 缺少欄位：{missing}")

        for row_number, row in dataframe.iterrows():
            item = {column: safe_str(row.get(column)) for column in dataframe.columns}

            big = item.get("big_category", "")
            small = item.get("small_category", "")

            if include_big and big not in include_big:
                continue
            if include_small and small not in include_small:
                continue
            if big in exclude_big or small in exclude_small:
                continue

            import_key = item.get("import_key", "")
            if not import_key:
                raise ValueError(f"{csv_path} 第 {row_number + 2} 列缺少 import_key")

            if import_key in seen_import_keys:
                continue

            seen_import_keys.add(import_key)
            rows.append(item)

    return rows


# =========================================================
# 題目內容組裝：保持舊遊戲欄位格式
# =========================================================
def build_game_payload(
    row: Mapping[str, str],
    audio_manifest: Mapping[str, Any],
    lesson_id: str,
    lesson_order: int,
    seq: int,
    question_collection: str,
) -> Dict[str, Any]:
    options_hanji = parse_json_list(row.get("options_hanji"), "options_hanji")
    options_hakka = parse_json_list(row.get("options_hakka"), "options_hakka")
    options_mandarin = parse_json_list(row.get("options_mandarin"), "options_mandarin")
    options_audio_names = parse_json_list(row.get("options_audio"), "options_audio")

    lengths = {
        len(options_hanji),
        len(options_hakka),
        len(options_mandarin),
        len(options_audio_names),
    }
    if len(lengths) != 1:
        raise ValueError(
            "選項陣列長度不一致："
            f"hanji={len(options_hanji)}, "
            f"hakka={len(options_hakka)}, "
            f"mandarin={len(options_mandarin)}, "
            f"audio={len(options_audio_names)}"
        )

    if not options_hanji:
        raise ValueError("選項不可為空")

    correct_index = parse_int(row.get("correct_index"), "correct_index")
    if not 0 <= correct_index < len(options_hanji):
        raise ValueError(
            f"correct_index={correct_index} 超出範圍 0..{len(options_hanji) - 1}"
        )

    prompt_hanji = strip_bracket_notes(row.get("ex_hanji"))
    prompt_hakka = strip_bracket_notes(row.get("ex_hakka"))
    prompt_mandarin = strip_bracket_notes(row.get("ex_mandarin"))

    prompt_audio = audio_manifest_lookup(row.get("ex_audio", ""), audio_manifest)
    option_audio_objs = [
        {
            "index": index,
            **audio_manifest_lookup(filename, audio_manifest),
        }
        for index, filename in enumerate(options_audio_names)
    ]
    option_audio_present = [bool(item["present"]) for item in option_audio_objs]

    status = safe_str(row.get("status")) or "active"
    small = safe_str(row.get("small_category"))
    big = safe_str(row.get("big_category"))

    # 保持舊版 data 欄位，遊戲端不需重寫解析模型。
    data = {
        "prompt_hanji": prompt_hanji,
        "prompt_hakka": prompt_hakka,
        "prompt_mandarin": prompt_mandarin,
        "sentence_audio_gs": prompt_audio["gs"],
        "sentence_audio_url": prompt_audio["url"],
        "sentence_audio_filename": prompt_audio["name"],
        "options_hanji": options_hanji,
        "options_hakka": options_hakka,
        "options_mandarin": options_mandarin,
        "options_audio_urls": option_audio_objs,
        "options_audio_present": option_audio_present,
        "correct_index": correct_index,
        "correct_hanji": options_hanji[correct_index],
        "correct_hakka": options_hakka[correct_index],
        "correct_mandarin": options_mandarin[correct_index],
    }

    # 此題型不切字；content 只保留舊版可能會讀取的例句音檔資訊。
    content = {
        "sentence_audio_gs": prompt_audio["gs"],
        "sentence_audio_url": prompt_audio["url"],
    }

    return {
        "kind": question_collection,
        "published": status == "active",
        "status": status,
        "version": GAME_DOCUMENT_VERSION,
        "title": f"{small} {seq}" if small else f"{lesson_id}-{seq}",
        "big_category": big,
        "small_category": small,
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "tags": [f"topic/{big}", f"topic/{small}"],
        "target_lex_id": safe_str(row.get("lex_id")),
        "target_sense_id": safe_str(row.get("sense_id")),
        "source_example_id": safe_str(row.get("source_example_id")),
        "data": data,
        "content": content,
    }



def merge_payload_with_existing_enrichment(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    """
    以 CSV 新資料為主，但保留正式題目中由其他流程補上的額外欄位。

    主要用途：
    - 後續即時釋義腳本可寫入 content.lookup。
    - 再次匯入 MCQ CSV 時，不會把 content.lookup 洗掉。
    - data/content 中 CSV 沒管理的其他擴充欄位也會保留。

    CSV 本身有提供的欄位仍會覆蓋舊值。
    """
    merged: Dict[str, Any] = dict(source_payload)
    if not existing:
        return merged

    for map_field in ("data", "content"):
        old_map = existing.get(map_field, {})
        new_map = source_payload.get(map_field, {})

        if isinstance(old_map, Mapping) or isinstance(new_map, Mapping):
            combined: Dict[str, Any] = {}
            if isinstance(old_map, Mapping):
                combined.update(dict(old_map))
            if isinstance(new_map, Mapping):
                combined.update(dict(new_map))
            merged[map_field] = combined

    return merged


def build_game_document_patch(
    row: Mapping[str, str],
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
        "source_schema_version": safe_str(row.get("schema_version")) or "1",
        "source_question_type": safe_str(row.get("question_type")) or "mcq_example",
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
        patch["created_at"] = now
    elif not manual_override:
        # 更新 CSV 管理的題目內容，但保留 content.lookup 等後續擴充資料。
        patch.update(merge_payload_with_existing_enrichment(payload, existing))
    # manual_override=true：不覆蓋 payload 內的遊戲內容。

    return patch


def current_payload_for_index(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Mapping[str, Any]:
    if existing and bool(existing.get("manual_override", False)):
        return existing
    return merge_payload_with_existing_enrichment(source_payload, existing)


def build_admin_index_document(
    row: Mapping[str, str],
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
        content = {}

    lookup = content.get("lookup", {})
    if not isinstance(lookup, Mapping):
        lookup = {}

    lookup_zones = lookup.get("zones", [])
    if not isinstance(lookup_zones, list):
        lookup_zones = []

    lookup_errors = lookup.get("errors", [])
    if not isinstance(lookup_errors, list):
        lookup_errors = []

    lookup_present = bool(lookup) and bool(
        lookup_zones
        or lookup.get("tokens")
        or lookup.get("generated_at")
        or safe_str(lookup.get("status")) in {"ready", "completed"}
    )
    lookup_status = safe_str(lookup.get("status"))
    if not lookup_status:
        lookup_status = "ready" if lookup_present else "not_generated"

    prompt_hanji = safe_str(data.get("prompt_hanji"))
    prompt_hakka = safe_str(data.get("prompt_hakka"))
    prompt_mandarin = safe_str(data.get("prompt_mandarin"))

    options_audio_present = data.get("options_audio_present", [])
    if not isinstance(options_audio_present, list):
        options_audio_present = []

    option_count = len(data.get("options_hanji", [])) if isinstance(data.get("options_hanji"), list) else 0
    present_count = sum(bool(value) for value in options_audio_present)

    big = safe_str(current_payload.get("big_category")) or safe_str(source_payload.get("big_category"))
    small = safe_str(current_payload.get("small_category")) or safe_str(source_payload.get("small_category"))
    lesson_id = safe_str(current_payload.get("lesson_id")) or safe_str(source_payload.get("lesson_id"))
    lesson_order = current_payload.get("lesson_order", source_payload.get("lesson_order", 0))
    seq = current_payload.get("seq", source_payload.get("seq", 0))
    status = safe_str(current_payload.get("status")) or "active"
    published = bool(current_payload.get("published", status == "active"))

    return {
        "index_version": 2,
        "question_id": question_id,
        "import_key": safe_str(row.get("import_key")),
        "language_key": language_key,
        "language_code": language_code,
        "language_name": language_name,
        "bank_root": bank_root,
        "question_type": question_collection,
        "source_question_type": safe_str(row.get("question_type")) or "mcq_example",
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "big_category": big,
        "small_category": small,
        "source_path": source_path,
        "source_example_id": safe_str(current_payload.get("source_example_id")) or safe_str(row.get("source_example_id")),
        "target_lex_id": safe_str(current_payload.get("target_lex_id")) or safe_str(row.get("lex_id")),
        "target_sense_id": safe_str(current_payload.get("target_sense_id")) or safe_str(row.get("sense_id")),
        "hanji": prompt_hanji,
        "hakka": prompt_hakka,
        "mandarin": prompt_mandarin,
        "search_hanji": normalize_search_text(prompt_hanji),
        "search_hakka": normalize_search_text(prompt_hakka),
        "search_mandarin": normalize_search_text(prompt_mandarin),
        "search_blob": normalize_search_text(
            " ".join([prompt_hanji, prompt_hakka, prompt_mandarin])
        ),
        "search_terms": build_search_terms(
            prompt_hanji, prompt_hakka, prompt_mandarin, question_id
        ),
        "sort_key": f"{int(lesson_order or 0):06d}|{question_collection}|{int(seq or 0):08d}",
        "audio_filename": safe_str(data.get("sentence_audio_filename")),
        "audio_present": bool(data.get("sentence_audio_gs") or data.get("sentence_audio_url")),
        "option_count": option_count,
        "option_audio_present_count": present_count,
        "option_audio_missing_count": max(option_count - present_count, 0),
        # 即時釋義完整內容不複製到索引；後台點擊後依 source_path 讀正式題目。
        "lookup_present": lookup_present,
        "lookup_status": lookup_status,
        "lookup_version": lookup.get("version", 0),
        "lookup_zone_count": len(lookup_zones),
        "lookup_error_count": len(lookup_errors),
        "lookup_has_error": len(lookup_errors) > 0,
        "status": status,
        "published": published,
        "deleted": bool(current_payload.get("deleted", False)),
        "manual_override": manual_override,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


# =========================================================
# 既有新題庫讀取與穩定 ID 分配
# =========================================================
def load_existing_lesson_questions(collection_ref) -> Tuple[Dict[str, Tuple[Any, Dict[str, Any]]], int]:
    by_import_key: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
    max_seq = 0

    for snapshot in stream_collection_with_retry(collection_ref, label="讀取既有 MCQ 題目"):
        document = snapshot.to_dict() or {}
        import_key = safe_str(document.get("import_key"))
        if import_key:
            by_import_key[import_key] = (snapshot.reference, document)
        max_seq = max(max_seq, extract_seq(snapshot.id, document))

    return by_import_key, max_seq


# =========================================================
# 主流程
# =========================================================

def is_batch_too_big_error(exc: Exception) -> bool:
    """Return True for Firestore commit request-size failures."""
    message = str(exc).lower()
    return any(fragment in message for fragment in (
        "transaction too big",
        "request too large",
        "request payload size exceeds",
        "maximum request size",
    ))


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
        midpoint = max(1, len(operations) // 2)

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
        description="上傳 MCQ 至新的語言專屬題庫，並同步建立後台索引。"
    )
    parser.add_argument("--service-account", default=SERVICE_ACCOUNT_JSON)
    parser.add_argument("--src-root", default=DEFAULT_SRC_ROOT)
    parser.add_argument("--master-filename", default=DEFAULT_MASTER_FILENAME)
    parser.add_argument("--audio-manifest", default=DEFAULT_AUDIO_MANIFEST)
    parser.add_argument(
        "--lesson-map",
        default="",
        help="可選 JSON：小分類→lesson 序號；客語可使用自己的 map",
    )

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
    parser.add_argument(
        "--include-lesson",
        nargs="*",
        default=[],
        help="只上傳指定 lesson，例如：--include-lesson 15 或 lesson15",
    )
    parser.add_argument("--exclude-big", nargs="*", default=[])
    parser.add_argument("--exclude-small", nargs="*", default=[])

    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not 1 <= args.batch_size <= 240:
        raise ValueError("--batch-size 必須介於 1 到 240；每題會使用兩次 Firestore write")

    src_root = Path(args.src_root)
    if not src_root.exists():
        raise FileNotFoundError(f"找不到來源資料夾：{src_root}")

    csv_files = find_csv_files(src_root, args.master_filename)
    if not csv_files:
        raise FileNotFoundError(f"{src_root} 內找不到可上傳的 CSV")

    print("==> CSV 來源：")
    for csv_file in csv_files:
        print(f"   {csv_file}")

    rows = read_question_rows(
        csv_files=csv_files,
        include_big=set(args.include_big),
        include_small=set(args.include_small),
        exclude_big=set(args.exclude_big),
        exclude_small=set(args.exclude_small),
    )
    if not rows:
        print("⚠️ 篩選後沒有題目。")
        return

    lesson_map = load_lesson_order_map(args.lesson_map)
    audio_manifest = load_json_file(Path(args.audio_manifest))
    include_lesson_orders = parse_lesson_filters(args.include_lesson)

    grouped_rows: Dict[str, List[Dict[str, str]]] = defaultdict(list)
    selected_rows: List[Dict[str, str]] = []
    skipped_unknown_categories: Dict[str, int] = defaultdict(int)

    for row in rows:
        small = safe_str(row.get("small_category"))
        lesson_order = lesson_map.get(small)

        # 「全部」、空白、未分類或其他不在 lesson_map 的標記，
        # 不是可上傳到遊戲關卡的正式小分類。警告後略過，避免整批中止。
        if lesson_order is None:
            skipped_unknown_categories[small or "（空白）"] += 1
            continue

        if include_lesson_orders and lesson_order not in include_lesson_orders:
            continue

        grouped_rows[f"lesson{lesson_order}"].append(row)
        selected_rows.append(row)

    if skipped_unknown_categories:
        print("\n⚠️ 略過沒有 lesson 對照的分類：")
        for category, count in sorted(skipped_unknown_categories.items()):
            print(f"   {category!r}: {count} 筆")

    rows = selected_rows
    if not rows:
        requested = ", ".join(
            f"lesson{value}" for value in sorted(include_lesson_orders)
        ) or "目前篩選條件"
        print(f"⚠️ {requested} 沒有可上傳題目。")
        return

    for lesson_rows in grouped_rows.values():
        lesson_rows.sort(key=lambda item: item.get("import_key", ""))

    print("\n==> 新遊戲題庫：")
    print(
        f"   {args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print(f"==> 後台索引：{args.admin_index_collection}/{{index_id}}")
    print(f"==> Lesson 摘要：{args.lesson_index_collection}/{{language}}__{{lesson}}")
    print(f"==> 題型 Catalog：{args.catalog_collection}/{{language}}__{{lesson}}__{{type}}")
    print("==> 舊 tw_lesson 不會被寫入。")
    print(
        f"==> 語言：{args.language_name} "
        f"({args.language_key}, {args.language_code})"
    )
    if include_lesson_orders:
        lesson_labels = ", ".join(
            f"lesson{value}" for value in sorted(include_lesson_orders)
        )
        print(f"==> 僅處理：{lesson_labels}")
    print(f"==> 題目數：{len(rows)}")

    # Dry run 不連 Firebase；流水號按目前 CSV 排序預覽。
    if args.dry_run:
        shown = 0
        errors: List[Dict[str, str]] = []
        for lesson_id in sorted(grouped_rows, key=lambda value: int(value.replace("lesson", ""))):
            lesson_order = int(lesson_id.replace("lesson", ""))
            for seq, row in enumerate(grouped_rows[lesson_id], start=1):
                question_id = f"{lesson_id}-{seq}"
                try:
                    build_game_payload(
                        row=row,
                        audio_manifest=audio_manifest,
                        lesson_id=lesson_id,
                        lesson_order=lesson_order,
                        seq=seq,
                        question_collection=args.question_collection,
                    )
                except Exception as exc:
                    errors.append({
                        "import_key": safe_str(row.get("import_key")),
                        "hanji": safe_str(row.get("ex_hanji")),
                        "error": str(exc),
                    })
                    continue

                if shown < 12:
                    print(
                        f"   [DRY] {firestore_lesson_path(args.bank_root, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/"
                        f"{args.question_collection}/{question_id}  "
                        f"{row.get('ex_hanji', '')}"
                    )
                    shown += 1

        if len(rows) > shown:
            print(f"   ...其餘題目省略")

        if errors:
            error_path = src_root / "_upload_validation_errors.json"
            error_path.write_text(
                json.dumps(errors, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            print(f"⚠️ 驗證失敗 {len(errors)} 題：{error_path}")
        else:
            print("✅ 所有題目格式驗證通過。")

        print("✅ Dry run 完成，未連線 Firebase、未寫入任何資料。")
        return

    print("\n🔌 連線 Firebase...")
    db = ensure_firestore(args.service_account)
    admin_index_ref = db.collection(args.admin_index_collection)

    pending_writes = []

    created = 0
    updated = 0
    manual_preserved = 0
    successful = 0
    errors: List[Dict[str, str]] = []
    lesson_stats: Dict[str, Dict[str, Any]] = {}
    catalog_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}

    lesson_ids = sorted(
        grouped_rows,
        key=lambda value: int(value.replace("lesson", "")),
    )

    for lesson_id in lesson_ids:
        lesson_order = int(lesson_id.replace("lesson", ""))
        question_collection_ref = (
            lesson_doc_ref(db, args.bank_root, lesson_id)
            .collection(args.question_collection)
        )

        print(
            f"==> {lesson_id}/{args.question_collection} "
            f"({len(grouped_rows[lesson_id])} 題)"
        )

        existing_by_import_key, max_seq = load_existing_lesson_questions(
            question_collection_ref
        )

        for row in grouped_rows[lesson_id]:
            import_key = safe_str(row.get("import_key"))
            existing_pair = existing_by_import_key.get(import_key)

            if existing_pair:
                game_ref, existing_document = existing_pair
                question_id = game_ref.id
                seq = extract_seq(question_id, existing_document)
                if seq <= 0:
                    max_seq += 1
                    seq = max_seq
            else:
                max_seq += 1
                seq = max_seq
                question_id = f"{lesson_id}-{seq}"
                game_ref = question_collection_ref.document(question_id)
                existing_document = None

            try:
                source_payload = build_game_payload(
                    row=row,
                    audio_manifest=audio_manifest,
                    lesson_id=lesson_id,
                    lesson_order=lesson_order,
                    seq=seq,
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
                    source_payload=source_payload,
                    existing=existing_document,
                )

                index_id = safe_index_id(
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
                    "bigs": set(),
                    "smalls": set(),
                    "count": 0,
                    "published": 0,
                    "audio_missing": 0,
                    "lookup_missing": 0,
                })
                catalog_key = (lesson_id, args.question_collection)
                catalog_stat = catalog_stats.setdefault(catalog_key, {
                    "lesson_order": lesson_order,
                    "bigs": set(),
                    "smalls": set(),
                    "pairs": set(),
                    "count": 0,
                    "published": 0,
                    "audio_missing": 0,
                    "lookup_missing": 0,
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

            if len(pending_writes) >= args.batch_size * 2:
                commit_set_operations(db, pending_writes, label=f"{lesson_id}/{args.question_collection}")
                pending_writes = []
                print(f"   已完成 {successful}/{len(rows)} 題")

    if pending_writes:
        commit_set_operations(db, pending_writes, label="最後一批題目")

    # 一次寫入 Lesson 摘要與題型 Catalog；後台首頁不必掃描所有題目索引。
    summary_operations = []
    summary_writes = 0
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
            "question_type_labels": {args.question_collection: "選擇題" if args.question_collection == "mcq" else args.question_collection},
            "published_counts": {args.question_collection: stat["published"]},
            "audio_missing_counts": {args.question_collection: stat["audio_missing"]},
            "lookup_missing_counts": {args.question_collection: stat["lookup_missing"]},
            "updated_at": firestore.SERVER_TIMESTAMP,
        }
        summary_operations.append((lesson_ref, lesson_patch, True))
        summary_writes += 1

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
            "question_type_label": "選擇題" if question_type == "mcq" else question_type,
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
        summary_writes += 1

    if summary_writes:
        commit_set_operations(db, summary_operations, label="摘要索引")

    # 題庫根集合 metadata：放在 _meta/bank，避免影響 lesson 文件結構。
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
            "last_import_error_count": len(errors),
            "updated_at": firestore.SERVER_TIMESTAMP,
        },
        merge=True,
    )

    if errors:
        error_path = src_root / "_upload_errors.json"
        error_path.write_text(
            json.dumps(errors, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"⚠️ 有 {len(errors)} 題未上傳：{error_path}")

    print("\n✅ 上傳完成")
    print(f"   新增：{created}")
    print(f"   更新：{updated}")
    print(f"   保留後台人工內容：{manual_preserved}")
    print(f"   成功：{successful}")
    print(f"   失敗：{len(errors)}")
    print(
        f"   遊戲路徑：{args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/"
        f"{args.question_collection}/{{question_id}}"
    )
    print(f"   後台索引：{args.admin_index_collection}")
    print(f"   Lesson 摘要：{args.lesson_index_collection}")
    print(f"   題型 Catalog：{args.catalog_collection}")


if __name__ == "__main__":
    main()
