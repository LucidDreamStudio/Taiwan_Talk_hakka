# -*- coding: utf-8 -*-
"""
build_listen_choice_csvs_v2_other_topics.py

將 kautian.ods 轉成 Listen Choice 題庫 CSV。

本版規則：
1. 正解仍來自目前的小分類／主題。
2. 所有客語標音／漢字／音檔干擾項，只能從「其他小分類」取得。
3. 所有義項干擾項，也只能從「其他小分類」取得。
4. 干擾項依顯示字數與正解的差距由小到大選取，並兼顧使用次數。
5. 不足時不回退同主題，也不補空白；直接略過該題。
6. 保留原本的「參見」過濾、同 lex_id 其他義項排除及近義詞排除。
7. CSV 另外輸出每個干擾項的 lex_id、sense_id、來源主題與長度差，
   供上傳器再次驗證。
"""

import os
import re
import json
import math
import random
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

try:
    from tqdm import tqdm
    HAS_TQDM = True
except Exception:
    HAS_TQDM = False

# ================== 可調參數 ==================
INPUT_ODS   = "kautian.ods"          
SHEET_LEX   = "詞目"
SHEET_MEAN  = "義項"                  
OUT_ROOT    = "listen"               
# =============================================

from hakka_common import load_category_map, default_lesson_map
CATEGORY_MAP = load_category_map()
SMALL2BIG: Dict[str, str] = {s: big for big, arr in CATEGORY_MAP.items() for s in arr}

# ----------------- utils -----------------
def safe_str(x) -> str:
    if x is None: return ""
    try:
        if isinstance(x, float) and math.isnan(x): return ""
    except Exception: pass
    s = str(x)
    return s.strip()

def normalize_hakka(s: str) -> str:
    s = safe_str(s)
    x = unicodedata.normalize("NFC", s)
    x = x.replace("’", "'").replace("`", "'").replace("–", "-")
    x = re.sub(r"\s+", " ", x.strip())
    return x

def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def fuzzy_find_column(df: pd.DataFrame, keywords: List[str]) -> Optional[str]:
    cols = [safe_str(c) for c in df.columns]
    for kw in keywords:
        for c in cols:
            if c == kw: return c
    for kw in keywords:
        for c in cols:
            if kw in c: return c
    return None

def visible_char_count(value: str) -> int:
    """
    計算使用者實際看到的字數：
    - 空白與標點不計。
    - 漢字、拉丁字母、數字、客語標音變音字母皆計入。
    """
    text = unicodedata.normalize("NFC", safe_str(value))
    return sum(
        1
        for ch in text
        if not ch.isspace()
        and not unicodedata.category(ch).startswith(("P", "Z", "C"))
    )


def record_topics(record: dict) -> List[str]:
    value = record.get("categories_list")
    if isinstance(value, list):
        return [safe_str(item) for item in value if safe_str(item)]
    return split_smallcats(safe_str(record.get("categories")))


def other_topic_label(record: dict, target_small: str) -> str:
    for topic in record_topics(record):
        if topic != target_small:
            return topic
    return ""


def pick_other_topic_nearest(
    candidates: List[dict],
    *,
    target_small: str,
    target_length: int,
    length_key: str,
    k: int,
    usage: Dict[str, int],
    usage_key: str,
    unique_value_keys: Tuple[str, ...] = (),
    prefer_distinct_topics: bool = True,
) -> List[dict]:
    """
    嚴格從其他小分類抓干擾項，並優先挑字數最接近者。

    排序優先順序：
    1. 與正解的字數差
    2. 該干擾項過去被使用的次數
    3. 隨機 tie-break（固定 random.seed 時仍可重現）
    """
    prepared: List[dict] = []

    for raw in candidates:
        rec = dict(raw)
        topics = record_topics(rec)

        # 只要候選詞同時也屬於目前主題，就不算「其他主題」。
        if target_small in topics:
            continue

        topic = other_topic_label(rec, target_small)
        if not topic:
            continue

        length = int(rec.get(length_key, 0) or 0)
        rec["_picked_topic"] = topic
        rec["_length_diff"] = abs(length - target_length)
        rec["_usage_count"] = usage.get(safe_str(rec.get(usage_key)), 0)
        rec["_random_tie"] = random.random()
        prepared.append(rec)

    prepared.sort(
        key=lambda rec: (
            int(rec["_length_diff"]),
            int(rec["_usage_count"]),
            float(rec["_random_tie"]),
        )
    )

    selected: List[dict] = []
    used_topics = set()
    used_values = {key: set() for key in unique_value_keys}

    def can_add(rec: dict, require_new_topic: bool) -> bool:
        topic = safe_str(rec.get("_picked_topic"))
        if require_new_topic and topic in used_topics:
            return False

        for key in unique_value_keys:
            value = safe_str(rec.get(key))
            if not value or value in used_values[key]:
                return False

        return True

    def append_from_pool(require_new_topic: bool) -> None:
        for rec in prepared:
            if len(selected) >= k:
                return
            if rec in selected or not can_add(rec, require_new_topic):
                continue

            selected.append(rec)
            used_topics.add(safe_str(rec.get("_picked_topic")))
            for key in unique_value_keys:
                used_values[key].add(safe_str(rec.get(key)))

    if prefer_distinct_topics:
        append_from_pool(require_new_topic=True)

    append_from_pool(require_new_topic=False)
    return selected[:k]

# ----------------- 讀資料 -----------------
def read_relation_sheet(path: str, exact_sheet_name: str) -> pd.DataFrame:
    xls = pd.ExcelFile(path, engine="odf")
    if exact_sheet_name not in xls.sheet_names:
        print(f"  ⚠️ 找不到工作表「{exact_sheet_name}」，近義詞過濾將失效。")
        return pd.DataFrame(columns=["sense_id", "target_lex_id"])

    df = pd.read_excel(path, sheet_name=exact_sheet_name, engine="odf", keep_default_na=False)
    c_senseid = fuzzy_find_column(df, ["義項id", "sense_id"])
    c_targetid = fuzzy_find_column(df, ["對應詞目id", "對應id", "target_id", "target_lex_id"])
    
    out = pd.DataFrame({
        "sense_id": df[c_senseid].map(safe_str) if c_senseid else "",
        "target_lex_id": df[c_targetid].map(safe_str) if c_targetid else "",
    })
    return out[(out["sense_id"] != "") & (out["target_lex_id"] != "")]

def read_sheets(path: str) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    lex = pd.read_excel(path, sheet_name=SHEET_LEX, engine="odf", keep_default_na=False)
    
    mean_sheet: Optional[pd.DataFrame] = None
    try:
        mean_sheet = pd.read_excel(path, sheet_name=SHEET_MEAN, engine="odf", keep_default_na=False)
    except Exception:
        xls = pd.ExcelFile(path, engine="odf")
        for sname in xls.sheet_names:
            df = pd.read_excel(path, sheet_name=sname, engine="odf", keep_default_na=False)
            col = fuzzy_find_column(df, ["義項", "義", "釋義", "解釋", "定義", "意思"])
            idc = fuzzy_find_column(df, ["詞目id", "詞目ID", "詞目Id", "lex_id", "詞目"])
            if col and idc:
                mean_sheet = df
                break
        if mean_sheet is None:
            raise RuntimeError("找不到『義項』工作表，請確認 ODS 內容。")
            
    syn_sheet = read_relation_sheet(path, "義項tuì詞目近義")
    return lex, mean_sheet, syn_sheet

def normalize_lex_df(df: pd.DataFrame) -> pd.DataFrame:
    need = ["詞目id", "漢字", "羅馬字", "羅馬字音檔檔名", "分類"]
    colmap = {}
    for want in need:
        c = fuzzy_find_column(df, [want])
        if c: colmap[want] = c

    out = df.rename(columns={
        colmap["詞目id"]:"lex_id",
        colmap["漢字"]:"hanji",
        colmap["羅馬字"]:"hakka",
        colmap["羅馬字音檔檔名"]:"lex_audio",
        colmap["分類"]:"categories",
    }).copy()

    for c in ["lex_id","hanji","hakka","lex_audio","categories"]:
        out[c] = out[c].map(safe_str)

    out["hakka"] = out["hakka"].map(normalize_hakka)
    out["hakka_len"] = out["hakka"].map(visible_char_count)
    return out

def normalize_mean_df(df: pd.DataFrame) -> pd.DataFrame:
    c_lexid = fuzzy_find_column(df, ["詞目id", "lex_id"])
    c_senseid = fuzzy_find_column(df, ["義項id", "sense_id"])
    c_exp = fuzzy_find_column(df, ["解說", "釋義", "意義", "explanation", "meaning"])
    
    out = pd.DataFrame({
        "lex_id": df[c_lexid].map(safe_str),
        "sense_id": df[c_senseid].map(safe_str),
        "meaning": df[c_exp].map(safe_str),
    })
    
    out = out[(out["lex_id"] != "") & (out["sense_id"] != "") & (out["meaning"] != "")]
    
    # 🔥 防呆 1：過濾掉包含「參見」的釋義
    out = out[~out["meaning"].str.contains("參見", na=False)]
    return out

def split_smallcats(s: str) -> List[str]:
    text = safe_str(s)
    if not text:
        return []

    text = re.sub(r"[;/|]+", ",", text)
    result: List[str] = []
    seen = set()

    for segment in text.split(","):
        topic = segment.strip()
        if topic and topic not in seen:
            seen.add(topic)
            result.append(topic)

    return result

# ----------------- 主要流程 -----------------
def build_for_small(
    lex_df: pd.DataFrame,
    mean_df: pd.DataFrame,
    syn_df: pd.DataFrame,
    big: str,
    small: str,
    out_root: Path,
    max_rows: Optional[int] = None,
) -> int:
    in_small = lex_df[
        lex_df["categories"].map(
            lambda value: small in split_smallcats(value)
        )
    ].copy()

    if in_small.empty:
        return 0

    # 建立近義詞防護網：sense_id -> 對應近義 lex_id 集合。
    syn_map = defaultdict(set)
    for _, row in syn_df.iterrows():
        sense_id = safe_str(row.get("sense_id"))
        target_lex_id = safe_str(row.get("target_lex_id"))
        if sense_id and target_lex_id:
            syn_map[sense_id].add(target_lex_id)

    # 所有詞目都是跨主題候選池。候選是否為其他主題，會逐題嚴格檢查。
    all_lex_records = (
        lex_df[
            ["lex_id", "hanji", "hakka", "hakka_len", "lex_audio", "categories"]
        ]
        .drop_duplicates(subset=["lex_id", "hanji", "hakka"], keep="first")
        .to_dict(orient="records")
    )

    for rec in all_lex_records:
        rec["categories_list"] = split_smallcats(rec.get("categories", ""))

    # 義項繼承詞目的主題，建立全域其他主題義項池。
    lex_topics_df = (
        lex_df[["lex_id", "categories"]]
        .drop_duplicates(subset=["lex_id"], keep="first")
    )
    meaning_with_topics = mean_df.merge(
        lex_topics_df,
        on="lex_id",
        how="left",
    )
    meaning_with_topics["categories"] = (
        meaning_with_topics["categories"].map(safe_str)
    )
    meaning_with_topics["meaning_len"] = (
        meaning_with_topics["meaning"].map(visible_char_count)
    )

    all_meaning_records = meaning_with_topics.to_dict(orient="records")
    for rec in all_meaning_records:
        rec["categories_list"] = split_smallcats(rec.get("categories", ""))

    # 每個 lex_id 的可用義項。
    mean_by_lex = defaultdict(list)
    for _, row in mean_df.iterrows():
        mean_by_lex[safe_str(row["lex_id"])].append({
            "sense_id": safe_str(row["sense_id"]),
            "meaning": safe_str(row["meaning"]),
        })

    usage_hakka_by_lex: Dict[str, int] = {}
    usage_mean_by_text: Dict[str, int] = {}

    source_records = (
        in_small[
            ["lex_id", "hanji", "hakka", "hakka_len", "lex_audio", "categories"]
        ]
        .drop_duplicates(subset=["lex_id", "hanji", "hakka"], keep="first")
        .to_dict(orient="records")
    )

    if max_rows:
        source_records = source_records[:max_rows]

    rows: List[dict] = []
    skipped = defaultdict(int)

    iterator = (
        tqdm(source_records, desc=f"{small}", ncols=100)
        if HAS_TQDM
        else source_records
    )

    for rec in iterator:
        self_id = safe_str(rec.get("lex_id"))
        self_hanji = safe_str(rec.get("hanji"))
        self_hakka = safe_str(rec.get("hakka"))
        self_hakka_len = int(rec.get("hakka_len", 0) or 0)
        self_audio = safe_str(rec.get("lex_audio"))
        self_topics = split_smallcats(rec.get("categories", ""))

        self_means = mean_by_lex.get(self_id) or []
        if not self_means:
            skipped["NO_MEANING"] += 1
            continue

        correct_mean_obj = random.choice(self_means)
        correct_sense_id = safe_str(correct_mean_obj.get("sense_id"))
        correct_mean_text = safe_str(correct_mean_obj.get("meaning"))
        correct_mean_len = visible_char_count(correct_mean_text)

        if not correct_sense_id or not correct_mean_text:
            skipped["INVALID_CORRECT_MEANING"] += 1
            continue

        # 自身、同詞其他義項、近義詞不可成為干擾項。
        forbidden_lex_ids = set(syn_map[correct_sense_id]) | {self_id}

        # -------------------------------------------------
        # 客語標音／漢字／音檔干擾項：嚴格其他主題＋字數最近
        # -------------------------------------------------
        hakka_candidates = []

        for candidate in all_lex_records:
            candidate_id = safe_str(candidate.get("lex_id"))
            candidate_hanji = safe_str(candidate.get("hanji"))
            candidate_hakka = safe_str(candidate.get("hakka"))

            if candidate_id in forbidden_lex_ids:
                continue
            if not candidate_id or not candidate_hanji or not candidate_hakka:
                continue
            if normalize_hakka(candidate_hakka) == normalize_hakka(self_hakka):
                continue
            if candidate_hanji == self_hanji:
                continue

            hakka_candidates.append(candidate)

        hakka_picks = pick_other_topic_nearest(
            hakka_candidates,
            target_small=small,
            target_length=self_hakka_len,
            length_key="hakka_len",
            k=1,
            usage=usage_hakka_by_lex,
            usage_key="lex_id",
            unique_value_keys=("lex_id", "hakka", "hanji"),
        )

        if len(hakka_picks) != 1:
            skipped["NO_OTHER_TOPIC_HAKKA_DISTRACTOR"] += 1
            continue

        # -------------------------------------------------
        # 義項干擾項：嚴格其他主題＋字數最近
        # -------------------------------------------------
        meaning_candidates = []

        for candidate in all_meaning_records:
            candidate_id = safe_str(candidate.get("lex_id"))
            candidate_meaning = safe_str(candidate.get("meaning"))

            if candidate_id in forbidden_lex_ids:
                continue
            if not candidate_id or not candidate_meaning:
                continue
            if candidate_meaning == correct_mean_text:
                continue

            meaning_candidates.append(candidate)

        meaning_picks = pick_other_topic_nearest(
            meaning_candidates,
            target_small=small,
            target_length=correct_mean_len,
            length_key="meaning_len",
            k=2,
            usage=usage_mean_by_text,
            usage_key="meaning",
            unique_value_keys=("meaning", "lex_id"),
            prefer_distinct_topics=True,
        )

        if len(meaning_picks) != 2:
            skipped["NO_OTHER_TOPIC_MEANING_DISTRACTORS"] += 1
            continue

        hakka_distractor = hakka_picks[0]

        hakka_options = [
            self_hakka,
            safe_str(hakka_distractor.get("hakka")),
        ]
        hakka_options_hanji = [
            self_hanji,
            safe_str(hakka_distractor.get("hanji")),
        ]
        hakka_options_audio = [
            self_audio,
            safe_str(hakka_distractor.get("lex_audio")),
        ]
        hakka_option_lex_ids = [
            self_id,
            safe_str(hakka_distractor.get("lex_id")),
        ]
        hakka_option_categories = [
            self_topics or [small],
            record_topics(hakka_distractor),
        ]
        hakka_length_diffs = [
            0,
            int(hakka_distractor.get("_length_diff", 0) or 0),
        ]

        meaning_options = [correct_mean_text] + [
            safe_str(item.get("meaning"))
            for item in meaning_picks
        ]
        meaning_option_lex_ids = [self_id] + [
            safe_str(item.get("lex_id"))
            for item in meaning_picks
        ]
        meaning_option_sense_ids = [correct_sense_id] + [
            safe_str(item.get("sense_id"))
            for item in meaning_picks
        ]
        meaning_option_categories = [
            self_topics or [small],
        ] + [
            record_topics(item)
            for item in meaning_picks
        ]
        meaning_length_diffs = [0] + [
            int(item.get("_length_diff", 0) or 0)
            for item in meaning_picks
        ]

        # 所有干擾項必須再次確認不包含本題小分類。
        if any(
            small in topics
            for topics in hakka_option_categories[1:]
            + meaning_option_categories[1:]
        ):
            skipped["INTERNAL_TOPIC_VALIDATION_FAILED"] += 1
            continue

        usage_hakka_by_lex[
            safe_str(hakka_distractor.get("lex_id"))
        ] = usage_hakka_by_lex.get(
            safe_str(hakka_distractor.get("lex_id")),
            0,
        ) + 1

        for item in meaning_picks:
            meaning_text = safe_str(item.get("meaning"))
            usage_mean_by_text[meaning_text] = (
                usage_mean_by_text.get(meaning_text, 0) + 1
            )

        rows.append({
            "schema_version": "2",
            "question_type": "listen_choice",
            "status": "active",
            "lex_id": self_id,
            "sense_id": correct_sense_id,
            "hanji": self_hanji,
            "hakka": self_hakka,
            "hakka_len": self_hakka_len,
            "lex_audio": self_audio,

            "hakka_options": json.dumps(
                hakka_options,
                ensure_ascii=False,
            ),
            "hakka_options_hanji": json.dumps(
                hakka_options_hanji,
                ensure_ascii=False,
            ),
            "hakka_options_audio": json.dumps(
                hakka_options_audio,
                ensure_ascii=False,
            ),
            "hakka_option_lex_ids": json.dumps(
                hakka_option_lex_ids,
                ensure_ascii=False,
            ),
            "hakka_option_categories": json.dumps(
                hakka_option_categories,
                ensure_ascii=False,
            ),
            "hakka_length_diffs": json.dumps(
                hakka_length_diffs,
                ensure_ascii=False,
            ),
            "hakka_correct_index": 0,

            "meaning": correct_mean_text,
            "meaning_options": json.dumps(
                meaning_options,
                ensure_ascii=False,
            ),
            "meaning_option_lex_ids": json.dumps(
                meaning_option_lex_ids,
                ensure_ascii=False,
            ),
            "meaning_option_sense_ids": json.dumps(
                meaning_option_sense_ids,
                ensure_ascii=False,
            ),
            "meaning_option_categories": json.dumps(
                meaning_option_categories,
                ensure_ascii=False,
            ),
            "meaning_length_diffs": json.dumps(
                meaning_length_diffs,
                ensure_ascii=False,
            ),
            "meaning_correct_index": 0,

            "big_category": big,
            "small_category": small,
        })

    out_dir = out_root / big
    ensure_dir(out_dir)
    out_path = out_dir / f"{small}.csv"

    if skipped:
        summary = "、".join(
            f"{reason}={count}"
            for reason, count in sorted(skipped.items())
        )
        print(f"  ↳ 略過：{summary}")

    if not rows:
        return 0

    columns = [
        "schema_version", "question_type", "status",
        "lex_id", "sense_id", "hanji", "hakka", "hakka_len", "lex_audio",
        "hakka_options", "hakka_options_hanji", "hakka_options_audio",
        "hakka_option_lex_ids", "hakka_option_categories",
        "hakka_length_diffs", "hakka_correct_index",
        "meaning", "meaning_options",
        "meaning_option_lex_ids", "meaning_option_sense_ids",
        "meaning_option_categories", "meaning_length_diffs",
        "meaning_correct_index",
        "big_category", "small_category",
    ]

    dataframe = pd.DataFrame(rows, columns=columns)
    dataframe = dataframe.drop_duplicates(
        subset=["lex_id", "sense_id", "small_category"],
        keep="first",
    )
    dataframe.to_csv(
        out_path,
        index=False,
        encoding="utf-8-sig",
    )
    return len(dataframe)

def main(input_ods: str,
         out_root: str = OUT_ROOT,
         only_small: Optional[str] = None,
         limit_per_small: Optional[int] = None):
    print(f"==> 讀取：{input_ods}")
    lex_df_raw, mean_df_raw, syn_df_raw = read_sheets(input_ods)
    
    lex_df = normalize_lex_df(lex_df_raw)
    mean_df = normalize_mean_df(mean_df_raw)

    out_root_path = Path(out_root)
    ensure_dir(out_root_path)

    total_files = 0
    total_rows  = 0

    if only_small:
        big = SMALL2BIG.get(only_small, "未分組")
        n = build_for_small(lex_df, mean_df, syn_df_raw, big, only_small, out_root_path, limit_per_small)
        print(f"✓ 小分類「{only_small}」→ {n} 列")
        total_files += 1 if n > 0 else 0
        total_rows  += n
    else:
        for big, smalls in CATEGORY_MAP.items():
            for small in smalls:
                n = build_for_small(lex_df, mean_df, syn_df_raw, big, small, out_root_path, limit_per_small)
                if n > 0:
                    print(f"✓ {big}/{small} → {n} 列")
                    total_files += 1
                    total_rows  += n

    print(f"\n==> 完成：輸出 {total_files} 個 CSV，總列數 {total_rows}")

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=str, default=INPUT_ODS, help="ODS 檔路徑")
    ap.add_argument("--out", type=str, default=OUT_ROOT, help="輸出根目錄（預設 listen）")
    ap.add_argument("--only-small", type=str, default=None, help="只輸出某個『小分類』")
    ap.add_argument("--limit", type=int, default=None, help="每小分類最多輸出 N 筆（測試用）")
    args = ap.parse_args()
    random.seed(42)  
    main(args.input, args.out, args.only_small, args.limit)
