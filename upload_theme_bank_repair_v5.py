# -*- coding: utf-8 -*-
"""
upload_theme_bank.py（新版獨立資料庫安全上傳版）

把 generated/<dialect>/basic/csv/theme_bank/<大分類>/<小分類>.csv 補傳到 Firestore（以 lesson 為單位）。
✅ Firestore 路徑：
    hakka_lesson/{dialect}/lessons/{lesson_id}/theme_bank/{lesson_id}-{seq}

安全補傳版：
- 依 canonical 分類名稱配對逗號截斷與未分類 CSV，無法確定者輸出報告。
- 既有題目不覆蓋、不清除，僅新增缺少的內容。
- --dry-run 查詢現有題庫但不寫入；--scan-only 僅分析本機分類。

原有功能：
- 可使用 --lesson 參數指定只上傳特定的 lesson_id (例如: --lesson lesson5)
- 完整包含 difficulty (難度) 欄位，供後端排位系統使用。
"""

import argparse
import csv
import unicodedata
from collections import defaultdict, Counter
import json
import os
import time
import re
from pathlib import Path
from typing import Dict, Tuple, List



# ====== 預設常數 ======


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
ROOT_COLLECTION = "hakka_lesson"

EX_MANIFEST_FILE = "sentence_audio_manifest.json"
LEX_MANIFEST_FILE = "words_audio_manifest.json"

DEFAULT_SRC_ROOT = None  # auto: generated/<dialect>/basic/csv/theme_bank
DEFAULT_KIND_COLLECTION = "theme_bank"
OLD_KIND_COLLECTION = "theme_bank_v2"
DEFAULT_KIND = "themebank"

DOC_ID_TEMPLATE = "{lesson}-{seq}"

# ========= 分類與 Lesson Map（來源目錄為唯一依據） =========
CATEGORY_MAP = {}
LESSON_ORDER_BY_SMALL = {}
LEVEL_NAMES = {"basic": "基礎級", "elementary": "初級", "intermediate": "中級",
               "upper_intermediate": "中高級", "advanced": "高級"}


def source_scope(root):
    parts = root.expanduser().resolve().parts
    for i in range(len(parts) - 2):
        if parts[i] == "generated" and parts[i+1] in ("hailu", "sixian") and parts[i+2] in LEVEL_NAMES:
            return parts[i+1], parts[i+2], Path(*parts[:i+3])
    return None, None, None


def dialect_from_root(root):
    return source_scope(root)[0]


def configure_project(dialect, level, root):
    global CATEGORY_MAP, LESSON_ORDER_BY_SMALL
    actual_dialect, actual_level, level_dir = source_scope(root)
    if (actual_dialect, actual_level) != (dialect, level) or level_dir is None:
        raise ValueError("來源必須位於 generated/<dialect>/<level>/ 內，且腔調、級別須一致")
    map_path = level_dir / "lesson_map.json"
    profile_path = level_dir / "profile.json"
    if not map_path.is_file() or not profile_path.is_file():
        raise ValueError(f"找不到來源專屬分類表：{map_path} 或 {profile_path}")
    profile = json.loads(profile_path.read_text(encoding="utf-8-sig"))
    mapping = json.loads(map_path.read_text(encoding="utf-8-sig"))
    if profile.get("dialect") != dialect or profile.get("level") != level:
        raise ValueError(f"profile 的腔調/級別不符：{profile_path}")
    if not isinstance(mapping, dict) or not mapping or profile.get("lesson_map") != mapping:
        raise ValueError("來源 profile.json 與 lesson_map.json 不一致或空白；安全中止")
    groups = profile.get("category_map")
    if not isinstance(groups, dict) or any(not isinstance(v, list) for v in groups.values()):
        raise ValueError("profile.category_map 格式錯誤")
    titles = [small for smalls in groups.values() for small in smalls]
    if len(titles) != len(set(titles)) or set(titles) != set(mapping):
        raise ValueError("profile.category_map 與 lesson_map 分類不一致")
    if any(type(n) is not int or n <= 0 for n in mapping.values()):
        raise ValueError("lesson_map 的 Lesson 編號無效")
    # Never use the global active profile or HAKKA_LEVEL to map the source.
    CATEGORY_MAP, LESSON_ORDER_BY_SMALL = groups, mapping
    print(f"分類表來源：{map_path}")
    print(f"Profile：{profile_path}（忽略全域 active profile）")


def locate_root(explicit, dialect, level):
    if explicit:
        root = Path(explicit).expanduser().resolve()
        if not root.is_dir():
            raise ValueError(f"找不到來源資料夾：{root}")
        return root
    for start in (Path.cwd(), Path(__file__).resolve().parent):
        for base in (start, *start.parents):
            for candidate in (base, base / "generated" / dialect / level / "csv" / "theme_bank",
                              base / "generated" / dialect / level / "theme_bank",
                              base / "csv" / "theme_bank", base / "theme_bank"):
                if candidate.name == "theme_bank" and candidate.is_dir() and source_scope(candidate)[:2] == (dialect, level):
                    return candidate.resolve()
    raise ValueError(f"找不到 generated/{dialect}/{level}/csv/theme_bank；請指定 --src-root")


def locate_manifest(explicit, filename, root):
    if explicit:
        return Path(explicit).expanduser().resolve()
    # Exact manifest filename only; search the current data tree and its
    # ancestors through the project root, not another dialect's tree.
    bases = [root]
    for parent in root.parents:
        bases.append(parent)
        if parent.name == "generated":
            bases.append(parent.parent)
            break
    else:
        # For a custom flat root, search only its immediate parent.
        bases = [root, root.parent]
    bases.extend([Path.cwd(), Path(__file__).resolve().parent])
    for base in dict.fromkeys(bases):
        candidate = base / filename
        if candidate.is_file():
            return candidate.resolve()
    return None

# ====== 工具 ======
def build_indices() -> Tuple[Dict[str, int], Dict[str, int]]:
    big2g, small2s = {}, {}
    g, s = 1, 1
    for big, smalls in CATEGORY_MAP.items():
        big2g[big] = g
        for sm in smalls:
            small2s[sm] = s
            s += 1
        g += 1
    return big2g, small2s

def collection_path(collection_ref):
    """Use the public SDK API; CollectionReference has no .path property."""
    parent = collection_ref.parent
    return f"{parent.path}/{collection_ref.id}" if parent is not None else collection_ref.id


def ensure_clients(sa_path: str):
    import firebase_admin
    from firebase_admin import credentials, firestore
    if not firebase_admin._apps:
        cred = credentials.Certificate(sa_path)
        firebase_admin.initialize_app(cred)
    return firestore.client()

def parse_json_list(cell: str) -> List[str]:
    text = (cell or "").strip()
    if not text: return []
    try:
        val = json.loads(text)
        if isinstance(val, list):
            return [str(x) if x is not None else "" for x in val]
    except Exception: pass
    return []

# ====== 文件組裝 ======
def build_doc(
    row: dict,
    main_urls: dict,
    token_urls_list: List[dict],
    lesson_id: str,
    lesson_order: int,
    seq: int,
    big: str,
    small: str
) -> dict:

    raw_item_type = str(row.get("item_type") or "").strip()
    item_type = "word" if raw_item_type == "單字" else "sentence"

    lex_id = str(row.get("lex_id") or "").strip()
    sense_id = str(row.get("sense_id") or "").strip()
    
    # 🔥 讀取難度並確保型別正確
    diff_str = str(row.get("difficulty") or "1").strip()
    difficulty = int(diff_str) if diff_str.isdigit() else 1

    text_hanji = str(row.get("text_hanji") or "").strip()
    text_hakka = str(row.get("text_hakka") or "").strip()
    text_mandarin = str(row.get("text_mandarin") or "").strip()
    audio_filename = str(row.get("audio_id") or "").strip()

    target_tokens = parse_json_list(row.get("target_tokens"))
    token_hanji   = parse_json_list(row.get("token_hanji"))
    token_lex_ids = parse_json_list(row.get("token_lex_ids"))
    token_audio_filenames = parse_json_list(row.get("token_audio"))

    token_audio_urls = []
    token_audio_gs = []
    for u in token_urls_list:
        token_audio_urls.append(u.get("url", ""))
        token_audio_gs.append(u.get("gs", ""))

    return {
        "kind": DEFAULT_KIND,
        "published": True,
        "version": 2,
        "schema_version": 2,
        "data_source": "theme_bank_ai_reviewed",
        "title": f"{small} {seq}" if small else f"{lesson_id}-{seq}",
        "big_category": big,
        "small_category": small,
        "lesson_id": lesson_id,
        "lesson_order": lesson_order,
        "seq": seq,
        "tags": [f"topic/{big}", f"topic/{small}"] if big and small else [],
        "item_type": item_type,
        "difficulty": difficulty, # 🔥 將難度寫入 Firestore
        "target_lex_id": lex_id,
        "target_sense_id": sense_id,
        
        "content": {
            "text_hanji": text_hanji,
            "text_hakka": text_hakka,
            "text_mandarin": text_mandarin,
            "audio_filename": audio_filename,
            "audio_gs": main_urls.get("gs", ""),
            "audio_url": main_urls.get("url", ""),
            "target_tokens": target_tokens,
            "token_hanji": token_hanji,
            "token_lex_ids": token_lex_ids,
            "token_audio_filenames": token_audio_filenames,
            "token_audio_urls": token_audio_urls,
            "token_audio_gs": token_audio_gs,
        }
    }


def is_batch_too_big_error(exc: Exception) -> bool:
    message = str(exc).lower()
    return any(fragment in message for fragment in (
        "transaction too big",
        "request too large",
        "request payload size exceeds",
        "maximum request size",
    ))


def commit_theme_operations(db, operations, *, label: str = "") -> None:
    """Commit ThemeBank set/delete operations with retry and adaptive splitting."""
    if not operations:
        return

    prefix = f"{label}：" if label else ""

    def split_and_retry(reason: str) -> None:
        if len(operations) <= 1:
            raise RuntimeError(reason)
        midpoint = max(1, len(operations) // 2)
        left, right = operations[:midpoint], operations[midpoint:]
        print(
            f"   ⚠️ {prefix}{len(operations)} 次寫入{reason}；"
            f"自動拆成 {len(left)} + {len(right)} 次重試"
        )
        commit_theme_operations(db, left, label=label)
        commit_theme_operations(db, right, label=label)

    for attempt in range(FIRESTORE_MAX_ATTEMPTS):
        batch = db.batch()
        for operation in operations:
            kind = operation[0]
            if kind == "create":
                _, document_ref, document_data = operation
                batch.create(document_ref, dict(document_data))
            elif kind == "set":
                _, document_ref, document_data, merge = operation
                batch.set(document_ref, dict(document_data), merge=merge)
            elif kind == "delete":
                _, document_ref = operation
                batch.delete(document_ref)
            else:
                raise ValueError(f"Unknown Firestore operation: {kind}")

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


# ====== 分類修復與補傳 ======
UNKNOWN_NAMES = {"", "未分類", "無分類", "其他未分類", "unknown", "uncategorized", "unclassified"}
BIG_COLUMNS = ("big_category", "major_category", "大分類", "大類")
SMALL_COLUMNS = ("small_category", "subcategory", "sub_category", "category", "小分類", "小類", "分類")
REQUIRED_COLUMNS = {"lex_id", "item_type", "text_hanji", "text_hakka", "text_mandarin"}


def clean(value):
    return unicodedata.normalize("NFKC", str(value or "")).strip().lstrip("\ufeff")


def name_key(value):
    return re.sub(r"\s+", "", clean(value)).casefold()


def known_name(value):
    return name_key(value) not in UNKNOWN_NAMES


def canonical_categories():
    categories = []
    seen = set()
    for big, smalls in CATEGORY_MAP.items():
        for small in smalls:
            if small not in LESSON_ORDER_BY_SMALL:
                raise ValueError(f"分類 {big}/{small} 缺少 lesson mapping")
            order = int(LESSON_ORDER_BY_SMALL[small])
            if order <= 0 or order in seen:
                raise ValueError(f"lesson mapping 重複或無效：{big}/{small} -> {order}")
            seen.add(order)
            categories.append((big, small, order))
    return categories


def matches_name(raw, canonical):
    """Exact normalization or a complete prefix before a comma, not fuzzy matching."""
    if not known_name(raw):
        return False
    a, b = name_key(raw), name_key(canonical)
    # The generator can truncate at a comma, leaving a terminal ! or ?.
    # NFKC handles full/half width punctuation; only trim terminal sentence
    # punctuation, never drop internal characters or do fuzzy similarity.
    def trim_terminal(value):
        return value.rstrip("!?。.!！？，,、；;：:")
    raw_key = trim_terminal(a)
    if not raw_key:
        return False
    # The actual generator splits *all* comma-separated pieces, including
    # suffixes (e.g. 出發！ and 幾點？). Never split the input text itself.
    return (a == b or raw_key == trim_terminal(b)
            or ("," in b and any(raw_key == trim_terminal(part)
                                 for part in b.split(",") if part)))


def find_categories(categories, big, small, *, exact_first=False):
    if not known_name(small):
        return []
    # A truncated filename may coincide with another full title. Keep
    # both candidates; only an explicit recognized row label can narrow it.
    candidates = [c for c in categories
                  if not known_name(big) or matches_name(big, c[0])]
    exact = [c for c in candidates if name_key(small) == name_key(c[1])]
    return (exact if exact_first and exact else
            [c for c in candidates if matches_name(small, c[1])])


def classify_row(categories, raw_big, raw_small, row):
    folder = find_categories(categories, raw_big, raw_small)
    row_big = field(row, BIG_COLUMNS)
    # 'category' often means a broad group, not the lesson title. Only
    # recognized small-category values are evidence; unknown generic labels
    # must not veto an otherwise unique filename match.
    hints = [(k, row.get(k, "")) for k in SMALL_COLUMNS if known_name(row.get(k, ""))]
    recognized = []
    big_hint = row_big if any(matches_name(row_big, c[0]) for c in categories) else ""
    for column, value in hints:
        matches = find_categories(categories, big_hint, value, exact_first=True)
        if matches:
            recognized.append((column, matches))
    explicit = set(folder) if folder else None
    conflict = False
    for _, matches in recognized:
        explicit = set(matches) if explicit is None else explicit.intersection(matches)
        if not explicit:
            conflict = True
            break
    all_matches = set(folder)
    for _, matches in recognized:
        all_matches.update(matches)
    # If a known folder and a recognized row disagree about the big group,
    # do not place the row automatically, even if the small name is unique.
    if known_name(raw_big) and big_hint and not matches_name(raw_big, big_hint):
        conflict = True
    if conflict:
        category, reason = None, "檔名/CSV 分類證據衝突"
    elif explicit and len(explicit) == 1:
        category, reason = next(iter(explicit)), ""
    elif explicit:
        category, reason = None, "多個可能 Lesson，需人工 mapping"
    else:
        category, reason = None, "檔名及 CSV 分類均未命中 canonical map"
    # Unknown row labels aren't reliable evidence for a different lesson.
    # They are still recorded for inspection, and unresolved rows are not
    # assigned from lex/sense unless no explicit category label was supplied.
    return category, all_matches, conflict, bool(hints), row_big, hints, reason


def pick_category(categories, big, small):
    matches = find_categories(categories, big, small)
    return matches[0] if len(matches) == 1 else None


def field(row, names):
    for name in names:
        value = row.get(name, "")
        if known_name(value):
            return value
    return ""


def manual_category(categories, value):
    value = str(value).strip()
    if re.fullmatch(r"lesson[0-9]+", value):
        matches = [c for c in categories if f"lesson{c[2]}" == value]
    elif "/" in value:
        big, small = value.split("/", 1)
        matches = [c for c in categories if name_key(big) == name_key(c[0])
                   and name_key(small) == name_key(c[1])]
    else:
        matches = [c for c in categories if name_key(value) == name_key(c[1])]
    if len(matches) != 1:
        raise ValueError(f"人工 mapping 不唯一或不存在：{value}")
    return matches[0]


def identity(row):
    # Match original uploaded docs without depending on mutable audio URLs,
    # difficulty or sequence. Keep lex/sense, type and all three texts.
    return (
        "word" if str(row.get("item_type") or "").strip() == "單字" else "sentence",
        str(row.get("lex_id") or "").strip(), str(row.get("sense_id") or "").strip(),
        *(str(row.get(k) or "").strip() for k in ("text_hanji", "text_hakka", "text_mandarin")),
    )


def existing_identity(doc):
    content = doc.get("content") or {}
    return (
        doc.get("item_type"), str(doc.get("target_lex_id") or "").strip(),
        str(doc.get("target_sense_id") or "").strip(),
        *(str(content.get(k) or "").strip() for k in ("text_hanji", "text_hakka", "text_mandarin")),
    )


def sense_key(row):
    lex, sense = (str(row.get(k) or "").strip() for k in ("lex_id", "sense_id"))
    return (lex, sense) if lex and sense else None


def read_csv_rows(path):
    # Chinese commas are ordinary text, not CSV separators. ASCII commas in
    # cells must be quoted. Reject malformed row widths rather than shifting
    # the columns or silently skipping fields.
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f, strict=True)
        header = next(reader, None)
        if not header:
            raise ValueError("CSV 沒有標頭")
        header = [h.strip() for h in header]
        if len(header) != len(set(header)) or not REQUIRED_COLUMNS.issubset(header):
            raise ValueError(f"CSV 欄位不完整或重複：缺少 {sorted(REQUIRED_COLUMNS - set(header))}")
        rows, bad = [], []
        while True:
            line = reader.line_num + 1
            try:
                values = next(reader)
            except StopIteration:
                break
            if not values or not any(v.strip() for v in values):
                continue
            if len(values) != len(header):
                bad.append((line, f"CSV 欄位數不符：預期 {len(header)}，實際 {len(values)}"))
                continue
            rows.append((line, dict(zip(header, values))))
        return rows, bad


def scan_source(root, categories, aliases, report_path=None):
    records, issues = [], []
    used_aliases = set()
    for path in sorted(root.rglob("*.csv")):
        if report_path is not None and path.resolve() == report_path.resolve():
            continue
        rel = path.relative_to(root).as_posix()
        parts = path.relative_to(root).parts
        # generated reports are not question data. Do not scan sibling
        # csv/afc, csv/listen, etc. or hidden/auxiliary subdirectories.
        if any(part.startswith(('_', '.')) for part in parts[:-1]):
            continue
        raw_big = parts[0] if len(parts) >= 2 else ""
        raw_small = path.stem
        try:
            rows, bad = read_csv_rows(path)
        except (OSError, UnicodeError, csv.Error, ValueError) as exc:
            issues.append({"file": rel, "line": "", "reason": str(exc)})
            continue
        for line, reason in bad:
            issues.append({"file": rel, "line": line, "reason": reason})
        for line, row in rows:
            rec = {"file": rel, "line": line, "row": row, "raw_big": raw_big, "raw_small": raw_small}
            if not any(identity(row)[3:]):
                issues.append({"file": rel, "line": line, "reason": "三個文字欄位皆空白"})
                continue
            override = next((key for key in (f"{rel}:{line}", rel) if key in aliases), None)
            if override is not None:
                rec.update(category=aliases[override], method="manual")
                used_aliases.add(override)
            else:
                category, candidates, conflict, has_hint, row_big, hints, reason = classify_row(
                    categories, raw_big, raw_small, row)
                rec["category"] = category
                rec["method"] = ("exact" if category and raw_big == category[0] and raw_small == category[1]
                                 else "row_or_comma" if category else "unresolved")
                rec["candidates"] = sorted(f"{c[0]}/{c[1]} (lesson{c[2]})" for c in candidates)
                rec["conflict"] = conflict
                rec["has_row_category"] = has_hint
                rec["row_big"] = row_big
                rec["row_small"] = " | ".join(f"{k}={v}" for k, v in hints)
                rec["reason"] = reason
            records.append(rec)

    # Recover uncategorized sentences/words only when the same exact
    # lex_id + sense_id appears in one confidently classified category.
    by_sense = defaultdict(set)
    for rec in records:
        key = sense_key(rec["row"])
        if key and rec.get("category") and rec["method"] in ("exact", "manual"):
            by_sense[key].add(rec["category"])
    for rec in records:
        if rec.get("category"):
            continue
        row = rec["row"]
        candidates = by_sense.get(sense_key(row), set())
        # Do not use this fallback to override conflicting explicit labels.
        if not rec.get("conflict") and not rec.get("has_row_category") and len(candidates) == 1:
            c = next(iter(candidates))
            folder_candidates = find_categories(categories, rec["raw_big"], rec["raw_small"])
            compatible_big = not any(matches_name(rec["raw_big"], x[0]) for x in categories) or matches_name(rec["raw_big"], c[0])
            if compatible_big and (not folder_candidates or c in folder_candidates):
                rec.update(category=c, method="same_lex_sense")
                continue
        issues.append({"file": rec["file"], "line": rec["line"],
                       "reason": rec.get("reason") or "分類無法唯一對應；請用 --category-aliases 指定",
                       "row_big": rec.get("row_big", ""), "row_small": rec.get("row_small", ""),
                       "raw_big": rec["raw_big"], "raw_small": rec["raw_small"],
                       "lex_id": row.get("lex_id", ""), "sense_id": row.get("sense_id", ""),
                       "candidates": " | ".join(rec.get("candidates", []))})
    for key in sorted(set(aliases) - used_aliases):
        issues.append({"file": key, "line": "", "reason": "人工 mapping 未匹配任何資料列"})
    return records, issues


def write_report(path, rows):
    columns = ["file", "line", "result", "method", "raw_big", "raw_small", "big", "small", "lesson", "doc_id", "lex_id", "sense_id", "reason", "candidates", "row_big", "row_small"]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(rows)


def sort_key(rec):
    raw = str(rec["row"].get("lex_id") or "").strip()
    parts = raw.split("-")
    numeric = tuple(int(part) for part in parts) if all(part.isdigit() for part in parts) else (999999999999,)
    return (numeric, 0 if rec["row"].get("item_type", "").strip() == "單字" else 1, rec["file"], rec["line"])


def main():
    ap = argparse.ArgumentParser(description="客語 ThemeBank：分類修復及只新增缺漏資料")
    ap.add_argument("--service-account", default=SERVICE_ACCOUNT_JSON)
    ap.add_argument("--src-root", default=DEFAULT_SRC_ROOT,
                    help="預設自動尋找 generated/<dialect>/<level>/csv/theme_bank")
    ap.add_argument("--level", choices=tuple(LEVEL_NAMES),
                    help="預設 basic；若指定來源目錄，依目錄級別判定")
    ap.add_argument("--dialect", choices=("hailu", "sixian"),
                    help="預設由來源路徑或 HAKKA_DIALECT 決定，皆未指定時使用 hailu")
    ap.add_argument("--sentence-audio-manifest", help="例句音檔 manifest 路徑；未指定則自動尋找")
    ap.add_argument("--word-audio-manifest", help="單字音檔 manifest 路徑；未指定則自動尋找")
    ap.add_argument("--target-collection", default=DEFAULT_KIND_COLLECTION,
                    help="沿用原始腳本實際預設 theme_bank；禁止 theme_bank_v2")
    ap.add_argument("--lesson", default=None)
    for flag in ("include-big", "include-small", "exclude-big", "exclude-small"):
        ap.add_argument("--" + flag, nargs="*", default=[])
    ap.add_argument("--clear-before-upload", action="store_true", help="安全補傳版禁止清空，保留參數以顯示警告")
    ap.add_argument("--start-seq", type=int, default=1)
    ap.add_argument("--dry-run", action="store_true", help="唯讀比對 Firebase，不寫入")
    ap.add_argument("--scan-only", action="store_true", help="只掃描本機 CSV，不連 Firebase")
    ap.add_argument("--repair-only", action="store_true", help="只補傳分類修復或人工 mapping 的資料列")
    ap.add_argument("--category-aliases", help="JSON：相對 CSV 路徑或 路徑:行號 -> canonical 小分類 / 大分類/小分類 / lessonN")
    ap.add_argument("--report", help="預設寫入來源 theme_bank/_reports/theme_bank_upload_report.csv")
    args = ap.parse_args()

    target_collection = str(args.target_collection or "").strip()
    if target_collection != DEFAULT_KIND_COLLECTION:
        ap.error(f"不安全的目的 collection：{target_collection!r}；沿用原始程式預設 {DEFAULT_KIND_COLLECTION}")
    if args.clear_before_upload:
        ap.error("此版本只補傳，禁止 --clear-before-upload，以免破壞原有題目 ID")
    if args.start_seq < 1:
        ap.error("--start-seq 必須大於 0")
    if args.lesson and not re.fullmatch(r"lesson[1-9][0-9]*", args.lesson):
        ap.error("--lesson 格式必須為 lessonN")
    env_dialect = os.environ.get("HAKKA_DIALECT")
    path_dialect = dialect_from_root(Path(args.src_root)) if args.src_root else dialect_from_root(Path.cwd())
    dialect = args.dialect or path_dialect or env_dialect or "hailu"
    if dialect not in ("hailu", "sixian"):
        ap.error(f"不支援的腔調：{dialect}")
    try:
        _, path_level, _ = source_scope(Path(args.src_root)) if args.src_root else source_scope(Path.cwd())
        level = args.level or path_level or "basic"
        root = locate_root(args.src_root, dialect, level)
        configure_project(dialect, level, root)
        categories = canonical_categories()
    except (ValueError, ImportError, OSError) as exc:
        ap.error(str(exc))
    args.report = args.report or str(root / "_reports" / "theme_bank_upload_report.csv")
    print(f"來源：{root}")
    print(f"腔調：{dialect}；級別：{level}；目的 collection：{target_collection}")
    if not categories:
        ap.error("來源分類表是空的；請確認 profile.json 與 lesson_map.json")
    print(f"分類表：{len(categories)} 個 Lesson")
    for big, small, order in sorted(categories, key=lambda c: c[2]):
        print(f"  lesson{order}: {big}/{small}")
    aliases = {}
    if args.category_aliases:
        raw = json.loads(Path(args.category_aliases).read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            ap.error("--category-aliases 必須是 JSON object")
        aliases = {str(key): manual_category(categories, value) for key, value in raw.items()}

    records, issues = scan_source(root, categories, aliases, Path(args.report))
    report_rows = [{**issue, "result": "unresolved"} for issue in issues]
    print("\n逐檔分類結果（包括原本正常的 CSV）：")
    file_counts = defaultdict(Counter)
    file_reasons = defaultdict(Counter)
    file_examples = {}
    for rec in records:
        if rec.get("category"):
            c = rec["category"]
            file_counts[rec["file"]][f"lesson{c[2]} {c[1]} ({rec['method']})"] += 1
    for issue in issues:
        file_reasons[issue["file"]][issue.get("reason", "未分類")] += 1
        file_examples.setdefault(issue["file"], issue)
    for filename in sorted(set(file_counts) | set(file_reasons)):
        print(f"  {filename}")
        for label, count in file_counts[filename].items():
            print(f"    ✓ {label}: {count} 列")
        for reason, count in file_reasons[filename].most_common(3):
            print(f"    ! {reason}: {count} 筆")
        examples = [file_examples[filename]] if filename in file_examples else []
        for x in examples:
            if x.get("row_small") or x.get("candidates"):
                print(f"    CSV 分類={x.get('row_small', '')!r}; 候選={x.get('candidates', '') or '無'}")
    exact_count = sum(rec.get("category") is not None and rec.get("method") == "exact" for rec in records)
    print(f"\n全部正常分類：{exact_count} 列（--repair-only 時不補傳）")
    selected = defaultdict(list)
    recovered = 0
    for rec in records:
        if not rec.get("category"):
            continue
        big, small, order = rec["category"]
        lesson = f"lesson{order}"
        if args.lesson and lesson != args.lesson:
            continue
        if args.include_big and big not in args.include_big or big in args.exclude_big:
            continue
        if args.include_small and small not in args.include_small or small in args.exclude_small:
            continue
        if args.repair_only and rec["method"] == "exact":
            continue
        selected[rec["category"]].append(rec)
        if rec["method"] != "exact":
            recovered += 1

    report_path = Path(args.report)
    print(f"分類成功：{sum(map(len, selected.values()))} 列（修復 {recovered} 列），未解決/格式錯誤：{len(issues)} 筆")
    for category, rows in sorted(selected.items(), key=lambda item: item[0][2]):
        print(f"  lesson{category[2]} | {category[0]}/{category[1]} | {len(rows)} 列")
    # Report source duplicates even in offline scan mode. Keep only one
    # identity per lesson, but keep both source rows in the report.
    unique_count = duplicate_count = 0
    for category, rows in selected.items():
        seen = set()
        for rec in sorted(rows, key=sort_key):
            key = identity(rec["row"])
            rec["source_duplicate"] = key in seen
            if rec["source_duplicate"]:
                duplicate_count += 1
            else:
                unique_count += 1
                seen.add(key)
    print(f"來源去重：{unique_count} 筆不同題目，{duplicate_count} 筆重複（尚未比對 Firebase）")
    # Write the diagnostic report before any Firebase work so it is available
    # even if authentication or the network fails later.
    for category, rows in selected.items():
        big, small, order = category
        for rec in rows:
            rec["report"] = {"file": rec["file"], "line": rec["line"], "result": "source_duplicate" if rec.get("source_duplicate") else "classified",
                             "method": rec["method"], "raw_big": rec["raw_big"], "raw_small": rec["raw_small"],
                             "big": big, "small": small, "lesson": f"lesson{order}",
                             "lex_id": rec["row"].get("lex_id", ""), "sense_id": rec["row"].get("sense_id", "")}
            report_rows.append(rec["report"])
    write_report(report_path, report_rows)
    print(f"📋 分類及補傳報告：{report_path}")
    if not selected:
        print("沒有符合補傳條件的資料，未連線 Firebase。請依上方分類表及逐檔原因核對。")
    if args.scan_only or not selected:
        return 2 if issues else 0
    if issues and not args.dry_run:
        print("存在未解決分類或 CSV 格式錯誤；不執行正式寫入，請先檢查報告。")
        return 2

    def read_manifest(explicit, filename):
        path = locate_manifest(explicit, filename, root)
        if path is None or not path.is_file():
            if explicit:
                ap.error(f"找不到指定的音檔 manifest：{explicit}")
            print(f"⚠️ 找不到 {filename}；有音檔 ID 的缺漏題目會暫停補傳並列入報告")
            return None
        manifest_dialect, manifest_level, _ = source_scope(path)
        if (manifest_dialect, manifest_level) != (dialect, level):
            ap.error(f"音檔 manifest 不在同腔調、同級別的 generated 目錄：{path}")
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            ap.error(f"音檔 manifest 格式不是 JSON object：{path}")
        print(f"音檔 manifest：{path}")
        return data
    ex_manifest = read_manifest(args.sentence_audio_manifest, EX_MANIFEST_FILE)
    lex_manifest = read_manifest(args.word_audio_manifest, LEX_MANIFEST_FILE)
    credential_path = Path(args.service_account).expanduser()
    if not credential_path.is_file() and args.service_account == SERVICE_ACCOUNT_JSON:
        discovered = locate_manifest(None, SERVICE_ACCOUNT_JSON, root)
        if discovered is not None:
            credential_path = discovered
    db = ensure_clients(str(credential_path))
    print(f"目的地：{ROOT_COLLECTION}/{dialect}/lessons/{{lesson_id}}/{target_collection}；只新增，不覆蓋、不刪除")
    added = skipped = 0
    try:
        for (big, small, order), rows in sorted(selected.items(), key=lambda item: item[0][2]):
            lesson_id = f"lesson{order}"
            col = db.collection(ROOT_COLLECTION).document(dialect).collection("lessons").document(lesson_id).collection(target_collection)
            expected_path = f"{ROOT_COLLECTION}/{dialect}/lessons/{lesson_id}/{target_collection}"
            actual_path = collection_path(col)
            if actual_path != expected_path:
                raise RuntimeError(f"目的路徑不符，停止補傳：{actual_path} != {expected_path}")
            existing = stream_collection_with_retry(col, label=lesson_id)
            known = set()
            max_seq = args.start_seq - 1
            used_ids = set()
            for snap in existing:
                data = snap.to_dict() or {}
                used_ids.add(snap.id)
                if isinstance(data.get("content"), dict):
                    known.add(existing_identity(data))
                match = re.fullmatch(re.escape(lesson_id) + r"-([0-9]+)", snap.id)
                if match:
                    max_seq = max(max_seq, int(match.group(1)))
                seq_field = data.get("seq")
                if isinstance(seq_field, int) and not isinstance(seq_field, bool):
                    max_seq = max(max_seq, seq_field)
            seq = max_seq + 1
            pending = []
            pending_reports = []

            def flush():
                nonlocal added
                if not pending:
                    return
                # Create (not merge/set): even concurrent writes cannot overwrite
                # a prior question. A partial/ambiguous batch error is reported;
                # rerun in append mode to rediscover committed documents.
                commit_theme_operations(db, pending, label=lesson_id)
                for entry in pending_reports:
                    entry["result"] = "uploaded"
                added += len(pending)
                pending.clear()
                pending_reports.clear()
                write_report(report_path, report_rows)

            for rec in sorted(rows, key=sort_key):
                row = rec["row"]
                entry = rec["report"]
                key = identity(row)
                if key in known:
                    entry["result"] = "already_exists_or_duplicate"
                    skipped += 1
                    continue
                while f"{lesson_id}-{seq}" in used_ids:
                    seq += 1
                doc_id = DOC_ID_TEMPLATE.format(lesson=lesson_id, seq=seq)
                audio = str(row.get("audio_id") or "").strip()
                manifest = lex_manifest if key[0] == "word" else ex_manifest
                names = parse_json_list(row.get("token_audio") or "[]")
                if (audio and manifest is None) or (any(names) and lex_manifest is None):
                    entry.update(result="missing_audio_manifest", reason="缺少音檔 manifest，請指定路徑後重新補傳")
                    issues.append(entry)
                    continue
                main_urls = (manifest or {}).get(Path(audio).stem.lower(), {}) if audio else {}
                token_urls = [dict((lex_manifest or {}).get(Path(name).stem.lower(), {})) if name else {}
                              for name in names]
                if (audio and not (main_urls.get("url") or main_urls.get("gs"))) or any(
                        name and not (urls.get("url") or urls.get("gs"))
                        for name, urls in zip(names, token_urls)):
                    entry.update(result="missing_audio_entry", reason="指定音檔缺少 manifest URL/GS")
                    issues.append(entry)
                    continue
                doc = build_doc(row, main_urls, token_urls, lesson_id, order, seq, big, small)
                entry["doc_id"] = doc_id
                if args.dry_run:
                    entry["result"] = "would_upload"
                    print(f"  [DRY] {actual_path}/{doc_id} <- {rec['file']}:{rec['line']}")
                    added += 1
                else:
                    pending.append(("create", col.document(doc_id), doc))
                    pending_reports.append(entry)
                    entry["result"] = "pending_write"
                known.add(key)
                used_ids.add(doc_id)
                seq += 1
                if len(pending) >= 400:
                    flush()
            flush()
            write_report(report_path, report_rows)
    finally:
        write_report(report_path, report_rows)
    print(f"完成：{'預計補傳' if args.dry_run else '已補傳'} {added} 筆，已存在或來源重複 {skipped} 筆，未解決 {len(issues)} 筆。")
    print(f"報告：{report_path}")
    return 2 if issues else 0


if __name__ == "__main__":
    raise SystemExit(main())
