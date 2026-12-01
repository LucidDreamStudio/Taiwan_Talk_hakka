# -*- coding: utf-8 -*-
"""
upload_quad_pack_by_cat_v2.py

將連連看／配對遊戲 CSV 上傳至新版客語題庫，並同步建立後台索引。

遊戲題庫：
    hakka_lesson/{dialect}/lessons/{lesson_id}/quad_pack/{question_id}

後台索引：
    question_admin_index_v1/{language_key}__quad_pack__{question_id}

同時更新：
    question_admin_lesson_index_v1
    question_admin_catalog_v1

安全規則：
1. 完全不寫入 tw_lesson。
2. 同一題組內不允許相同客語標音；任一替代讀音重疊也會略過。
3. 空白與單連字號視為相同格式，雙連字號 -- 的輕聲差異會保留。
4. CSV 必須具有相同長度的 lex_ids、sense_ids、hanji、hakka、audio 陣列。
5. 預設每題固定 4 組配對。
6. 同一 import_key 重新匯入會沿用原 question_id。
7. 舊文件沒有 import_key 時，會依 items 中的 lex_id 組合嘗試配對。
8. manual_override=true 時不覆蓋正式遊戲內容。
9. 每題同步建立 question_admin_index_v1、Lesson 摘要與題型 Catalog。
10. lookup_v1 直接由 items 的 lex_id 建立，不必再依賴舊 theme_bank 遷移。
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
DEFAULT_SRC_ROOT = "quads"
DEFAULT_WORD_AUDIO_MANIFEST = "words_audio_manifest.json"

DEFAULT_BANK_ROOT = "hakka_lesson"
DEFAULT_QUESTION_COLLECTION = "quad_pack"
DEFAULT_ADMIN_INDEX_COLLECTION = "question_admin_index_v1"
DEFAULT_LESSON_INDEX_COLLECTION = "question_admin_lesson_index_v1"
DEFAULT_CATALOG_COLLECTION = "question_admin_catalog_v1"

DEFAULT_LANGUAGE_KEY = "hakka"
DEFAULT_LANGUAGE_CODE = "hak-TW"
DEFAULT_LANGUAGE_NAME = "客語"

DEFAULT_GROUP_SIZE = 4
DEFAULT_BATCH_SIZE = 200
GAME_DOCUMENT_VERSION = 2
SOURCE_SCHEMA_VERSION = "2"

from hakka_common import load_category_map, default_lesson_map, lesson_doc_ref, bank_meta_ref, firestore_lesson_path
CATEGORY_MAP = load_category_map()

LESSON_ORDER_BY_SMALL = default_lesson_map()

REQUIRED_COLUMNS = {
    "lex_ids", "sense_ids", "hanji", "hakka", "audio",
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


# =========================================================
# 客語標音衝突檢查
# =========================================================
def _hakka_single_collision_key(value: Any) -> str:
    x = unicodedata.normalize("NFC", safe_str(value)).lower()
    x = (
        x.replace("’", "'").replace("‘", "'").replace("`", "'").replace("ʼ", "'")
        .replace("‐", "-").replace("‑", "-").replace("‒", "-")
        .replace("–", "-").replace("—", "-").replace("―", "-")
    )
    # 保留雙連字號的輕聲差異，統一空白及單連字號格式。
    x = re.sub(r"\s*--+\s*", "§", x)
    x = re.sub(r"[\s-]+", "", x)
    x = x.replace("§", "--")
    x = re.sub(r"[.,?!:;，。！？、；：()（）\[\]［］{}｛｝]+", "", x)
    return x.strip()


def hakka_collision_keys(value: Any) -> Set[str]:
    text = safe_str(value)
    if not text:
        return set()
    return {
        _hakka_single_collision_key(part)
        for part in re.split(r"[/／、|]+", text)
        if _hakka_single_collision_key(part)
    }


def find_hakka_collisions(hakka_values: Sequence[str]) -> List[Dict[str, Any]]:
    collisions: List[Dict[str, Any]] = []
    seen: Dict[str, Tuple[int, str]] = {}
    for index, hakka in enumerate(hakka_values):
        keys = hakka_collision_keys(hakka)
        if not keys:
            collisions.append({
                "first_index": index,
                "second_index": index,
                "key": "",
                "first_hakka": hakka,
                "second_hakka": hakka,
                "reason": "EMPTY_HAKKA_KEY",
            })
            continue
        for key in sorted(keys):
            if key in seen:
                first_index, first_hakka = seen[key]
                collisions.append({
                    "first_index": first_index,
                    "second_index": index,
                    "key": key,
                    "first_hakka": first_hakka,
                    "second_hakka": hakka,
                    "reason": "DUPLICATE_HAKKA_IN_GROUP",
                })
            else:
                seen[key] = (index, hakka)
    return collisions


# =========================================================
# CSV
# =========================================================
def find_csv_files(src_root: Path) -> List[Path]:
    return sorted(
        path for path in src_root.rglob("*.csv")
        if not path.name.startswith("_") and "_gui_backups" not in path.parts
    )


def deterministic_import_key(item: Mapping[str, Any]) -> str:
    supplied = safe_str(item.get("import_key"))
    if supplied:
        return supplied
    lex_ids = parse_json_list(item.get("lex_ids"), "lex_ids")
    small = safe_str(item.get("small_category"))
    raw = f"{small}|{'|'.join(sorted(lex_ids))}"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:24]
    return f"quad_{digest}"


def row_source_signature(item: Mapping[str, Any]) -> str:
    lex_ids = parse_json_list(item.get("lex_ids"), "lex_ids")
    return "|".join(sorted(safe_str(value) for value in lex_ids if safe_str(value)))


def existing_source_signature(document: Mapping[str, Any]) -> str:
    items = document.get("items", [])
    if not isinstance(items, list):
        return ""
    lex_ids = []
    for item in items:
        if isinstance(item, Mapping):
            lex_id = safe_str(item.get("id") or item.get("lex_id"))
            if lex_id:
                lex_ids.append(lex_id)
    return "|".join(sorted(lex_ids))


def read_question_rows(
    csv_files: Sequence[Path],
    expected_group_size: int,
    include_big: Set[str],
    include_small: Set[str],
    exclude_big: Set[str],
    exclude_small: Set[str],
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    rows: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    seen_import_keys: Set[str] = set()

    for csv_path in csv_files:
        dataframe = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
        missing = sorted(REQUIRED_COLUMNS - set(dataframe.columns))
        if missing:
            raise ValueError(f"{csv_path} 缺少欄位：{missing}")

        for row_number, row in dataframe.iterrows():
            raw = {column: safe_str(row.get(column)) for column in dataframe.columns}
            big = safe_str(raw.get("big_category"))
            small = safe_str(raw.get("small_category"))

            if include_big and big not in include_big:
                continue
            if include_small and small not in include_small:
                continue
            if big in exclude_big or small in exclude_small:
                continue

            try:
                arrays = {
                    name: parse_json_list(raw.get(name), name)
                    for name in ("lex_ids", "sense_ids", "hanji", "hakka", "audio")
                }
                lengths = {name: len(values) for name, values in arrays.items()}
                if len(set(lengths.values())) != 1:
                    raise ValueError(f"配對陣列長度不一致：{lengths}")
                group_size = len(arrays["lex_ids"])
                if group_size != expected_group_size:
                    raise ValueError(
                        f"題組必須有 {expected_group_size} 組配對，目前為 {group_size}"
                    )
                if any(not value for value in arrays["lex_ids"]):
                    raise ValueError("lex_ids 不可有空值")
                if any(not value for value in arrays["sense_ids"]):
                    raise ValueError("sense_ids 不可有空值")
                if any(not value for value in arrays["hanji"]):
                    raise ValueError("hanji 不可有空值")
                if any(not value for value in arrays["hakka"]):
                    raise ValueError("hakka 不可有空值")
                if len(set(arrays["lex_ids"])) != group_size:
                    raise ValueError("同一題組內 lex_id 重複")

                collisions = find_hakka_collisions(arrays["hakka"])
                if collisions:
                    raise ValueError(
                        "同一題組內客語標音重複：" + json.dumps(collisions, ensure_ascii=False)
                    )

                raw.update(arrays)
                raw["import_key"] = deterministic_import_key(raw)
                raw["schema_version"] = safe_str(raw.get("schema_version")) or SOURCE_SCHEMA_VERSION
                raw["status"] = safe_str(raw.get("status")) or "active"
                raw["question_type"] = safe_str(raw.get("question_type")) or "quad_pack_group"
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
                    "error": str(exc),
                })

    return rows, errors


# =========================================================
# Firestore payload
# =========================================================
def build_lookup_v1(question_id: str, items: Sequence[Mapping[str, Any]]) -> Dict[str, Any]:
    tokens = []
    missing_indexes = []
    for index, item in enumerate(items):
        lex_id = safe_str(item.get("id") or item.get("lex_id"))
        can_lookup = bool(lex_id)
        if not can_lookup:
            missing_indexes.append(index)
        tokens.append({
            "id": f"{question_id}_items_{index}",
            "text": safe_str(item.get("hanji")),
            "hanji": safe_str(item.get("hanji")),
            "hakka": safe_str(item.get("hakka")),
            "lex_id": lex_id,
            "sense_id": safe_str(item.get("sense_id")),
            "audio": safe_str(item.get("filename") or item.get("audio_name")),
            "can_lookup": can_lookup,
            "quad_item_index": index,
        })

    zone = {
        "key": "items",
        "display": "both",
        "text": "",
        "source_field": "items",
        "tokens": tokens,
        "token_count": len(tokens),
        "lookup_token_count": sum(1 for token in tokens if token["can_lookup"]),
        "missing_lex_indexes": missing_indexes,
        "missing_lex_count": len(missing_indexes),
    }
    return {
        "enabled": True,
        "version": 1,
        "source": "quad_pack_uploader_v2",
        "zones": [zone],
        "audit": {
            "status": "PASS" if not missing_indexes else "WARN",
            "rules_version": 2,
            "matched_by": "quad_items_direct_lex_id",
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
    lex_ids = list(row["lex_ids"])
    sense_ids = list(row["sense_ids"])
    hanji = list(row["hanji"])
    hakka = list(row["hakka"])
    audio_names = list(row["audio"])

    collisions = find_hakka_collisions(hakka)
    if collisions:
        raise ValueError(
            "安全中止：同一題組內客語標音重複：" + json.dumps(collisions, ensure_ascii=False)
        )

    items: List[Dict[str, Any]] = []
    for index in range(len(lex_ids)):
        audio = audio_manifest_lookup(audio_names[index], word_audio_manifest)
        items.append({
            "id": lex_ids[index],
            "lex_id": lex_ids[index],
            "sense_id": sense_ids[index],
            "hanji": hanji[index],
            "hakka": hakka[index],
            "audio_name": audio["name"],
            "filename": audio["name"],
            "audio": audio["gs"],
            "audio_url": audio["url"],
            "audio_present": audio["present"],
        })

    status = safe_str(row.get("status")) or "active"
    big = safe_str(row.get("big_category"))
    small = safe_str(row.get("small_category"))
    difficulty = max(1, safe_int(row.get("difficulty"), 1))

    return {
        # 舊遊戲文件實際使用 quadpack；collection/question_type 則維持 quad_pack。
        "kind": "quadpack",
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
        "items": items,
        "lookup_v1": build_lookup_v1(question_id, items),
    }


def merge_payload_with_existing_enrichment(
    source_payload: Mapping[str, Any],
    existing: Optional[Mapping[str, Any]],
) -> Dict[str, Any]:
    merged = dict(source_payload)
    if not existing:
        return merged
    # 新題組的 items/lookup_v1 由目前 CSV 與 lex_id 重新建立。
    # 只保留其他流程可能新增的 lookup 或 lookup_v2。
    for field_name in ("lookup", "lookup_v2"):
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
        "source_question_type": safe_str(row.get("question_type")) or "quad_pack_group",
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
    for field_name in ("lookup_v1", "lookup_v2", "lookup"):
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
    items = current_payload.get("items", [])
    if not isinstance(items, list):
        items = source_payload.get("items", [])
    valid_items = [item for item in items if isinstance(item, Mapping)]

    hanji_values = [safe_str(item.get("hanji")) for item in valid_items]
    hakka_values = [safe_str(item.get("hakka")) for item in valid_items]
    lex_ids = [safe_str(item.get("id") or item.get("lex_id")) for item in valid_items]
    sense_ids = [safe_str(item.get("sense_id")) for item in valid_items]

    lesson_id = safe_str(current_payload.get("lesson_id")) or safe_str(source_payload.get("lesson_id"))
    lesson_order = safe_int(current_payload.get("lesson_order", source_payload.get("lesson_order", 0)), 0)
    seq = safe_int(current_payload.get("seq", source_payload.get("seq", 0)), 0)
    big = safe_str(current_payload.get("big_category")) or safe_str(source_payload.get("big_category"))
    small = safe_str(current_payload.get("small_category")) or safe_str(source_payload.get("small_category"))
    status = safe_str(current_payload.get("status")) or "active"
    published = bool(current_payload.get("published", status == "active"))
    deleted = bool(current_payload.get("deleted", False))
    audio_present_count = sum(bool(item.get("audio") or item.get("audio_url")) for item in valid_items)
    item_count = len(valid_items)

    lookup_fields = lookup_index_fields(current_payload)
    hanji_text = "｜".join(value for value in hanji_values if value)
    hakka_text = "｜".join(value for value in hakka_values if value)

    return {
        "index_version": 2,
        "question_id": question_id,
        "import_key": safe_str(row.get("import_key")),
        "language_key": language_key,
        "language_code": language_code,
        "language_name": language_name,
        "bank_root": bank_root,
        "question_type": question_collection,
        "source_question_type": safe_str(row.get("question_type")) or "quad_pack_group",
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "difficulty": safe_int(current_payload.get("difficulty", 1), 1),
        "big_category": big,
        "small_category": small,
        "source_path": source_path,
        "target_lex_id": lex_ids[0] if lex_ids else "",
        "target_sense_id": sense_ids[0] if sense_ids else "",
        "lex_ids": lex_ids,
        "sense_ids": sense_ids,
        "hanji": hanji_text,
        "hakka": hakka_text,
        "mandarin": "",
        "search_hanji": normalize_search_text(hanji_text),
        "search_hakka": normalize_search_text(hakka_text),
        "search_mandarin": "",
        "search_blob": normalize_search_text(f"{hanji_text} {hakka_text}"),
        "search_terms": build_search_terms(*hanji_values, *hakka_values, question_id),
        "sort_key": f"{lesson_order:06d}|{question_collection}|{seq:08d}",
        "item_count": item_count,
        "audio_present": item_count > 0 and audio_present_count == item_count,
        "item_audio_present_count": audio_present_count,
        "item_audio_missing_count": max(item_count - audio_present_count, 0),
        "option_count": item_count,
        "option_audio_present_count": audio_present_count,
        "option_audio_missing_count": max(item_count - audio_present_count, 0),
        **lookup_fields,
        "status": status,
        "published": published,
        "deleted": deleted,
        "manual_override": manual_override,
        "updated_at": firestore.SERVER_TIMESTAMP,
    }


def extract_seq(question_id: str, document: Mapping[str, Any]) -> int:
    seq = safe_int(document.get("seq"), 0)
    if seq > 0:
        return seq
    match = re.search(r"-(\d+)$", question_id)
    return int(match.group(1)) if match else 0


def load_existing_lesson_questions(collection_ref):
    by_import_key: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
    by_signature: Dict[str, Tuple[Any, Dict[str, Any]]] = {}
    max_seq = 0
    for snapshot in stream_collection_with_retry(collection_ref, label="讀取既有 QuadPack 題目"):
        document = snapshot.to_dict() or {}
        import_key = safe_str(document.get("import_key"))
        if import_key:
            by_import_key[import_key] = (snapshot.reference, document)
        signature = existing_source_signature(document)
        if signature:
            by_signature.setdefault(signature, (snapshot.reference, document))
        max_seq = max(max_seq, extract_seq(snapshot.id, document))
    return by_import_key, by_signature, max_seq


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
        description="上傳 Quad Pack 至 hakka_lesson，並同步建立後台索引。"
    )
    parser.add_argument("--service-account", default=SERVICE_ACCOUNT_JSON)
    parser.add_argument("--src-root", default=DEFAULT_SRC_ROOT)
    parser.add_argument("--word-audio-manifest", default=DEFAULT_WORD_AUDIO_MANIFEST)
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
    parser.add_argument("--group-size", type=int, default=DEFAULT_GROUP_SIZE)
    parser.add_argument("--batch-size", type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    if not 2 <= args.group_size <= 8:
        raise ValueError("--group-size 必須介於 2 到 8")
    if not 1 <= args.batch_size <= 240:
        raise ValueError("--batch-size 必須介於 1 到 240；每題會使用兩次 Firestore write")
    if safe_str(args.bank_root) == "tw_lesson":
        raise ValueError("安全中止：這支 Quad Pack uploader 不允許寫入 tw_lesson")

    src_root = Path(args.src_root)
    if not src_root.exists():
        raise FileNotFoundError(f"找不到來源資料夾：{src_root}")
    csv_files = find_csv_files(src_root)
    if not csv_files:
        raise FileNotFoundError(f"{src_root} 內找不到可上傳 CSV")

    rows, validation_errors = read_question_rows(
        csv_files=csv_files,
        expected_group_size=args.group_size,
        include_big=set(args.include_big),
        include_small=set(args.include_small),
        exclude_big=set(args.exclude_big),
        exclude_small=set(args.exclude_small),
    )

    if validation_errors:
        error_path = src_root / "_quad_upload_validation_errors.json"
        error_path.write_text(
            json.dumps(validation_errors, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        print(f"⚠️ 上傳前排除 {len(validation_errors)} 題：{error_path}")

    if not rows:
        print("⚠️ 篩選及驗證後沒有 Quad Pack 題目。")
        return

    lesson_map = load_lesson_order_map(args.lesson_map)
    include_lesson_orders = parse_lesson_filters(args.include_lesson)
    word_audio_manifest = load_json_file(Path(args.word_audio_manifest))
    big_to_group, small_to_section = build_indices()

    grouped_rows: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    skipped_unknown: Dict[str, int] = defaultdict(int)
    for row in rows:
        small = safe_str(row.get("small_category"))
        lesson_order = lesson_map.get(small)
        if lesson_order is None:
            skipped_unknown[small or "（空白）"] += 1
            continue
        if include_lesson_orders and lesson_order not in include_lesson_orders:
            continue
        grouped_rows[f"lesson{lesson_order}"].append(row)

    if skipped_unknown:
        print("\n⚠️ 略過沒有 lesson 對照的分類：")
        for category, count in sorted(skipped_unknown.items()):
            print(f"   {category!r}: {count} 筆")

    if not grouped_rows:
        print("⚠️ 指定條件下沒有可上傳 Quad Pack 題目。")
        return

    for values in grouped_rows.values():
        values.sort(key=lambda item: safe_str(item.get("import_key")))

    selected_count = sum(len(values) for values in grouped_rows.values())
    print("==> Quad Pack CSV：")
    for path in csv_files:
        print(f"   {path}")
    print("\n==> 新遊戲題庫：")
    print(f"   {args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/{args.question_collection}/{{question_id}}")
    print(f"==> 後台索引：{args.admin_index_collection}/{{index_id}}")
    print(f"==> Lesson 摘要：{args.lesson_index_collection}")
    print(f"==> 題型 Catalog：{args.catalog_collection}")
    print("==> 同一題組客語標音重複會被安全排除。")
    print("==> 舊 tw_lesson 不會被寫入。")
    print(f"==> 題目數：{selected_count}")

    if args.dry_run:
        shown = 0
        errors = []
        for lesson_id in sorted(grouped_rows, key=lambda value: int(value.replace("lesson", ""))):
            lesson_order = int(lesson_id.replace("lesson", ""))
            for seq, row in enumerate(grouped_rows[lesson_id], start=1):
                big = safe_str(row.get("big_category"))
                small = safe_str(row.get("small_category"))
                question_id = f"{lesson_id}-{seq}"
                try:
                    payload = build_game_payload(
                        row=row,
                        word_audio_manifest=word_audio_manifest,
                        question_id=question_id,
                        lesson_id=lesson_id,
                        lesson_order=lesson_order,
                        seq=seq,
                        group_id=f"group-{big_to_group.get(big, 0)}",
                        section_id=f"s{small_to_section.get(small, 0)}",
                        question_collection=args.question_collection,
                    )
                    if shown < 12:
                        pairs = " / ".join(
                            f"{item['hanji']}＝{item['hakka']}" for item in payload["items"]
                        )
                        print(
                            f"   [DRY] {firestore_lesson_path(args.bank_root, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/{args.question_collection}/{question_id}  {pairs}"
                        )
                        shown += 1
                except Exception as exc:
                    errors.append({
                        "import_key": safe_str(row.get("import_key")),
                        "lesson_id": lesson_id,
                        "error": str(exc),
                    })
        if selected_count > shown:
            print("   ...其餘題目省略")
        if errors:
            error_path = src_root / "_quad_dry_run_errors.json"
            error_path.write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"⚠️ Dry run 驗證失敗 {len(errors)} 題：{error_path}")
        else:
            print("✅ 所有 Quad Pack 題組格式及客語標音唯一性驗證通過。")
        print("✅ Dry run 完成，未連線 Firebase、未寫入任何資料。")
        return

    print("\n🔌 連線 Firebase...")
    db = ensure_firestore(args.service_account)
    admin_index_ref = db.collection(args.admin_index_collection)
    pending_writes = []

    created = updated = legacy_matched = manual_preserved = successful = 0
    errors: List[Dict[str, Any]] = []
    lesson_stats: Dict[str, Dict[str, Any]] = {}
    catalog_stats: Dict[Tuple[str, str], Dict[str, Any]] = {}

    lesson_ids = sorted(grouped_rows, key=lambda value: int(value.replace("lesson", "")))
    for lesson_id in lesson_ids:
        lesson_order = int(lesson_id.replace("lesson", ""))
        collection_ref = (
            lesson_doc_ref(db, args.bank_root, lesson_id).collection(args.question_collection)
        )
        print(f"==> {lesson_id}/{args.question_collection} ({len(grouped_rows[lesson_id])} 題)")
        by_import_key, by_signature, max_seq = load_existing_lesson_questions(collection_ref)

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
                    word_audio_manifest=word_audio_manifest,
                    question_id=question_id,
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
                manual_override = bool((existing_document or {}).get("manual_override", False))
                current_payload = current_payload_for_index(source_payload, existing_document)
                index_id = safe_doc_id(args.language_key, args.question_collection, question_id)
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
                    "lesson_order": lesson_order, "bigs": set(), "smalls": set(),
                    "count": 0, "published": 0, "audio_missing": 0, "lookup_missing": 0,
                })
                catalog_stat = catalog_stats.setdefault((lesson_id, args.question_collection), {
                    "lesson_order": lesson_order, "bigs": set(), "smalls": set(), "pairs": set(),
                    "count": 0, "published": 0, "audio_missing": 0, "lookup_missing": 0,
                })
                big_value = safe_str(index_document.get("big_category"))
                small_value = safe_str(index_document.get("small_category"))
                for stat in (lesson_stat, catalog_stat):
                    if big_value:
                        stat["bigs"].add(big_value)
                    if small_value:
                        stat["smalls"].add(small_value)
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

            virtual_document = {**(existing_document or {}), **game_patch}
            by_import_key[import_key] = (game_ref, virtual_document)
            by_signature[signature] = (game_ref, virtual_document)

            if len(pending_writes) >= args.batch_size * 2:
                commit_set_operations(db, pending_writes, label=f"{lesson_id}/{args.question_collection}")
                pending_writes = []
                print(f"   已完成 {successful}/{selected_count} 題")

    if pending_writes:
        commit_set_operations(db, pending_writes, label="最後一批題目")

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
            "question_type_labels": {args.question_collection: "配對題"},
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
            "question_type_label": "配對題",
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

    bank_meta_doc = (
        bank_meta_ref(db, args.bank_root)
    )
    bank_meta_doc.set({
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
    }, merge=True)

    if errors:
        error_path = src_root / "_quad_upload_errors.json"
        error_path.write_text(json.dumps(errors, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"⚠️ 有 {len(errors)} 題未上傳：{error_path}")

    print("\n✅ Quad Pack 上傳完成")
    print(f"   新增：{created}")
    print(f"   更新：{updated}")
    print(f"   舊文件內容簽章配對：{legacy_matched}")
    print(f"   保留後台人工內容：{manual_preserved}")
    print(f"   成功：{successful}")
    print(f"   失敗：{len(errors)}")
    print(f"   遊戲路徑：{args.bank_root}/{{dialect}}/lessons/{{lesson_id}}/{args.question_collection}/{{question_id}}")
    print(f"   後台索引：{args.admin_index_collection}")
    print(f"   Lesson 摘要：{args.lesson_index_collection}")
    print(f"   題型 Catalog：{args.catalog_collection}")


if __name__ == "__main__":
    main()
