# -*- coding: utf-8 -*-
"""
upload_theme_bank.py（新版獨立資料庫安全上傳版）

把 theme_bank/<大分類>/<小分類>.csv 上傳到 Firestore（以 lesson 為單位）。
✅ Firestore 路徑：
    hakka_lesson/{dialect}/lessons/{lesson_id}/theme_bank_v2/{lesson_id}-{seq}

🔥 新增功能：
- 可使用 --lesson 參數指定只上傳特定的 lesson_id (例如: --lesson lesson5)
- 完整包含 difficulty (難度) 欄位，供後端排位系統使用。
"""

import argparse
import json
import os
import time
import re
from pathlib import Path
from typing import Dict, Tuple, List

import pandas as pd
import firebase_admin
from firebase_admin import credentials, firestore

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

DEFAULT_SRC_ROOT = "theme_bank"
DEFAULT_KIND_COLLECTION = "theme_bank"
OLD_KIND_COLLECTION = "theme_bank_v2"
DEFAULT_KIND = "themebank"

DOC_ID_TEMPLATE = "{lesson}-{seq}"

# ========= 分類與 Lesson Map =========
from hakka_common import load_category_map, default_lesson_map, lesson_doc_ref, firestore_lesson_path
CATEGORY_MAP = load_category_map()

LESSON_ORDER_BY_SMALL = default_lesson_map()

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

def ensure_clients(sa_path: str):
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
            if kind == "set":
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


def clear_collection(db, lesson_id: str, collection_name: str):
    col_ref = lesson_doc_ref(db, ROOT_COLLECTION, lesson_id).collection(collection_name)

    docs = stream_collection_with_retry(col_ref, label=f"讀取 {lesson_id}/{collection_name} 舊資料")
    if not docs:
        print(f"🧹 {lesson_id}/{collection_name} 沒有舊資料")
        return

    print(f"🧹 清除舊資料：{firestore_lesson_path(ROOT_COLLECTION, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/{collection_name}｜{len(docs)} 筆")

    pending_deletes = []

    for doc in docs:
        pending_deletes.append(("delete", doc.reference))
        if len(pending_deletes) >= 400:
            commit_theme_operations(db, pending_deletes, label=f"清除 {lesson_id}/{collection_name}")
            pending_deletes = []

    if pending_deletes:
        commit_theme_operations(db, pending_deletes, label=f"清除 {lesson_id}/{collection_name}")

# ====== 主程式 ======
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--service-account", default=SERVICE_ACCOUNT_JSON, help="Firebase Admin JSON")
    ap.add_argument("--src-root", default=DEFAULT_SRC_ROOT, help="來源根目錄（預設 theme_bank）")
    ap.add_argument("--sentence-audio-manifest", default=EX_MANIFEST_FILE)
    ap.add_argument("--word-audio-manifest", default=LEX_MANIFEST_FILE)
    ap.add_argument("--target-collection", default=DEFAULT_KIND_COLLECTION,
                    help="Firestore 新版 collection（預設 theme_bank_v2；禁止使用舊版 theme_bank）")
    ap.add_argument("--lesson", default=None, help="指定要上傳的特定 lesson_id (例如: lesson5)")
    ap.add_argument("--include-big", nargs="*", default=[], help="只上傳這些大分類")
    ap.add_argument("--include-small", nargs="*", default=[], help="只上傳這些小分類")
    ap.add_argument("--exclude-big", nargs="*", default=[], help="排除這些大分類")
    ap.add_argument("--exclude-small", nargs="*", default=[], help="排除這些小分類")
    ap.add_argument("--clear-before-upload", action="store_true", help="上傳前只清空該 lesson 的新版 target collection，不碰舊版 theme_bank")
    ap.add_argument("--dry-run", action="store_true", help="僅顯示，不實際上傳")
    ap.add_argument("--start-seq", type=int, default=1, help="起始流水號（預設 1）")
    args = ap.parse_args()

    target_collection = str(args.target_collection or '').strip()
    if not target_collection:
        raise SystemExit('❌ --target-collection 不可為空')
    if target_collection == OLD_KIND_COLLECTION:
        raise SystemExit(
            '❌ 安全中止：禁止寫入舊版 theme_bank。\n'
            '   請使用預設 theme_bank_v2，避免覆蓋舊資料。'
        )
    if '/' in target_collection:
        raise SystemExit('❌ --target-collection 只能是 collection 名稱，不可包含 /')

    src_root = Path(args.src_root)
    if not src_root.exists():
        print(f"❌ 找不到來源資料夾：{src_root}")
        return

    ex_manifest = {}
    lex_manifest = {}
    
    if os.path.exists(args.sentence_audio_manifest):
        print(f"📖 讀取例句音檔目錄: {args.sentence_audio_manifest}")
        with open(args.sentence_audio_manifest, "r", encoding="utf-8") as f:
            ex_manifest = json.load(f)

    if os.path.exists(args.word_audio_manifest):
        print(f"📖 讀取單字音檔目錄: {args.word_audio_manifest}")
        with open(args.word_audio_manifest, "r", encoding="utf-8") as f:
            lex_manifest = json.load(f)

    print("🔌 連線至 Firebase...")
    db = ensure_clients(args.service_account)

    cleared_lessons = set()

    big2g, small2s = build_indices()

    include_big = set(args.include_big or [])
    include_small = set(args.include_small or [])
    exclude_big = set(args.exclude_big or [])
    exclude_small = set(args.exclude_small or [])

    total_files = total_rows = uploaded = 0

    print('🛡️  安全模式：舊版 theme_bank 不會被讀寫或清除')
    print(f'📦 新版目的地：{ROOT_COLLECTION}/{{dialect}}/lessons/{{lesson_id}}/{target_collection}/{{doc_id}}')

    pending_writes = []

    for big_dir in sorted(src_root.iterdir()):
        if not big_dir.is_dir(): continue
        big = big_dir.name
        if big not in big2g: continue
        if include_big and big not in include_big: continue
        if big in exclude_big: continue

        for csv_path in sorted(big_dir.glob("*.csv")):
            small = csv_path.stem
            if small not in small2s: continue
            if include_small and small not in include_small: continue
            if small in exclude_small: continue

            if small not in LESSON_ORDER_BY_SMALL: continue
            lesson_order = LESSON_ORDER_BY_SMALL[small]
            lesson_id = f"lesson{lesson_order}"

            if args.lesson and lesson_id != args.lesson:
                continue

            if args.clear_before_upload and lesson_id not in cleared_lessons and not args.dry_run:
                clear_collection(db, lesson_id, target_collection)
                cleared_lessons.add(lesson_id)

            df = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
            if df.empty: continue

            # 🔥 完美排序法：依據 lex_id 分組，且保證「單字」排在「例句」前面
            # 1. 產生數字型的排序鍵 (避免字串 '10' 排在 '2' 前面的問題)
            df['sort_id'] = pd.to_numeric(df['lex_id'], errors='coerce').fillna(999999)
            
            # 2. 產生型別排序鍵 (單字給 0，例句給 1，這樣單字永遠在上面)
            df['type_weight'] = df['item_type'].map(lambda x: 0 if str(x).strip() == '單字' else 1)
            
            # 3. 依照上述兩個條件排序，排完再把輔助欄位丟掉
            df = df.sort_values(by=['sort_id', 'type_weight']).drop(columns=['sort_id', 'type_weight']).reset_index(drop=True)

            total_files += 1
            print(f"==> {big}/{small}  ->  {firestore_lesson_path(ROOT_COLLECTION, os.environ.get('HAKKA_DIALECT', 'hailu'), lesson_id)}/{target_collection}  （{len(df)} 列）")

            seq = args.start_seq
            for _, row in df.iterrows():
                total_rows += 1
                doc_id = DOC_ID_TEMPLATE.format(lesson=lesson_id, seq=seq)

                doc_ref = lesson_doc_ref(db, ROOT_COLLECTION, lesson_id).collection(target_collection).document(doc_id)

                item_type = str(row.get("item_type") or "").strip()
                audio_filename = str(row.get("audio_id") or "").strip()
                main_urls = {}
                
                if audio_filename:
                    stem_name = Path(audio_filename).stem.lower()
                    if item_type == "單字":
                        main_urls = lex_manifest.get(stem_name, {})
                    else:
                        main_urls = ex_manifest.get(stem_name, {})

                token_audio_filenames = parse_json_list(row.get("token_audio") or "[]")
                token_urls_list: List[dict] = []
                for name in token_audio_filenames:
                    u = {}
                    if name:
                        stem_opt = Path(name).stem.lower()
                        u = dict(lex_manifest.get(stem_opt, {}))
                    token_urls_list.append(u)

                doc = build_doc(row, main_urls, token_urls_list, lesson_id, lesson_order, seq, big, small)

                if args.dry_run:
                    print(f"   [DRY] FS -> {doc_ref.path} (難度: {doc['difficulty']})")
                else:
                    pending_writes.append(("set", doc_ref, doc, True))
                    uploaded += 1

                    if len(pending_writes) >= 400:
                        commit_theme_operations(db, pending_writes, label=f"{lesson_id}/{target_collection}")
                        pending_writes = []

                seq += 1

    if not args.dry_run and pending_writes:
        commit_theme_operations(db, pending_writes, label="ThemeBank 最後一批")

    print(f"\n✅ 完成。目的地={target_collection}；處理 {total_files} 個檔案、總列 {total_rows}；上傳 {uploaded} 題。")

if __name__ == "__main__":
    main()