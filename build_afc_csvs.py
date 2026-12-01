# -*- coding: utf-8 -*-
"""
build_afc_csvs.py (V2 升級版：支援字典雙 ID + 單字斷詞陣列)

將 kautain.ods（詞目/例句）整理成 audio_fill_choice 題庫 CSV，
依 CATEGORY_MAP 的「大分類/小分類」輸出到 afc/<大分類>/<小分類>.csv

🔥 V3 特色：
- 加入 lex_id 與 sense_id，支援前端查字典功能。
- 加入 target_tokens, token_hanji, token_lex_ids, token_audio，支援前端「點擊單字發音」。
- 排除顯示用漢字／華語欄位中含羅馬字或數字的題目。
"""

import os
import re
import json
import time
import math
import unicodedata
import random
from pathlib import Path
from typing import List, Dict, Tuple, Optional

import pandas as pd

try:
    from tqdm import tqdm
    HAS_TQDM = True
except Exception:
    HAS_TQDM = False

# ========== 可調整參數 ==========
INPUT_ODS = "kautian.ods"
SHEET_LEX = "詞目"
SHEET_EX  = "例句"
OUT_ROOT  = "afc"
MAX_DISTRACTORS = 3
CLOZE_TOKEN = "____"
HEARTBEAT_EVERY = 500
FILTER_REPORT_NAME = "_filtered_afc_questions.csv"
# =================================

from hakka_common import load_category_map, default_lesson_map
CATEGORY_MAP = load_category_map()
SMALL2BIG: Dict[str, str] = {s: big for big, arr in CATEGORY_MAP.items() for s in arr}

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

def contains_latin_or_digit(s: str) -> bool:
    """
    檢查顯示用漢字／華語欄位是否含：
    - ASCII、全形或帶聲調的 Latin 字母
    - 一般、全形或其他 Unicode 十進位數字

    客語標音欄位本來就應含 Latin 字母，因此不使用這個函式過濾
    lex_hakka / ex_hakka。
    """
    x = unicodedata.normalize("NFKD", safe_str(s))

    for ch in x:
        if unicodedata.category(ch) == "Nd":
            return True

        if ch.isalpha():
            try:
                if "LATIN" in unicodedata.name(ch):
                    return True
            except ValueError:
                pass

    return False

def strip_bracket_notes(s: str) -> str:
    if s is None: return ""
    x = str(s)
    x = re.sub(r"【[^】]*】", "", x)
    x = re.sub(r"\[[^\]]*\]", "", x)
    return " ".join(x.split()).strip()

def cloze_text(sentence, target) -> str:
    sentence = strip_bracket_notes(safe_str(sentence))
    target   = strip_bracket_notes(safe_str(target))
    if not sentence or not target:
        return sentence
    if target and sentence.find(target) != -1:
        return sentence.replace(target, CLOZE_TOKEN)
    patt = r'(?<!\w){}(?!\w)'.format(re.escape(target))
    return re.sub(patt, CLOZE_TOKEN, sentence, flags=re.IGNORECASE)

def best_distractors(target: str, candidates: List[str], k=3) -> List[str]:
    t_norm = normalize_hakka(target)
    cand = [normalize_hakka(c) for c in candidates if safe_str(c)]
    cand = [c for c in cand if c and c != t_norm]
    same_len = [c for c in cand if len(c) == len(t_norm)]
    same_len_head = [c for c in same_len if (c[:1] == t_norm[:1] if t_norm else False)]
    picks: List[str] = []
    
    for c in same_len_head:
        if c not in picks: picks.append(c)
        if len(picks) >= k: return picks[:k]
    for c in same_len:
        if c not in picks: picks.append(c)
        if len(picks) >= k: return picks[:k]
    if t_norm:
        for c in cand:
            if c.startswith(t_norm[:1]) and c not in picks:
                picks.append(c)
            if len(picks) >= k: return picks[:k]
            
    # 如果還是不夠，直接隨機補滿
    random.shuffle(cand)
    for c in cand:
        if c not in picks: picks.append(c)
        if len(picks) >= k: return picks[:k]
        
    return picks[:k]

def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def heartbeat(i: int, total: int, t0: float, note: str = ""):
    elapsed = time.time() - t0
    rate = (i+1) / elapsed if elapsed > 0 else 0
    print(f"[{i+1}/{total}] {note} elapsed={elapsed:.1f}s, ~{rate:.1f} rows/s", flush=True)

def fuzzy_find_column(df: pd.DataFrame, keywords: List[str]) -> Optional[str]:
    cols = [safe_str(c) for c in df.columns]
    for kw in keywords:
        for c in cols:
            if c == kw: return c
    for kw in keywords:
        for c in cols:
            if kw in c: return c
    return None

# ====== Token Alignment ======
def strip_diacritics(s: str) -> str:
    s = normalize_hakka(s)
    nfkd = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()

def token_split_hakka_sentence(hakka_sentence: str) -> List[str]:
    s = normalize_hakka(hakka_sentence)
    if not s: return []
    return s.split()

def align_tokens_to_hanji(tokens: List[str], hanji_sentence: str) -> List[str]:
    pure_hanji = [c for c in hanji_sentence if unicodedata.category(c)[0] not in ('P', 'Z')]
    token_hanjis = []
    char_idx = 0
    for t in tokens:
        clean_t = t.replace("--", "-")
        for p in ".,?!:;\"'()[]{}<>，。！？；：「」『』、":
            clean_t = clean_t.replace(p, "")
        parts = [p for p in clean_t.split("-") if p.strip()]
        syl_count = len(parts) if len(parts) > 0 else 1
        matched = "".join(pure_hanji[char_idx : char_idx + syl_count])
        token_hanjis.append(matched)
        char_idx += syl_count
    return token_hanjis

def main(input_ods: str = INPUT_ODS, limit: Optional[int] = None):
    t_start = time.time()
    print(f"==> Reading ODS: {input_ods}")
    lex_df = pd.read_excel(input_ods, sheet_name=SHEET_LEX, engine="odf", keep_default_na=False)
    ex_df  = pd.read_excel(input_ods, sheet_name=SHEET_EX,  engine="odf", keep_default_na=False)
    print(f"   讀入完成：詞目 {len(lex_df)} 列，例句 {len(ex_df)} 列")

    # 詞目表欄位對應
    need_lex = ["詞目id","漢字","羅馬字","羅馬字音檔檔名","分類"]
    colmap_lex = {}
    for want in need_lex:
        c = fuzzy_find_column(lex_df, [want])
        if c: colmap_lex[want] = c

    lex_df = lex_df.rename(columns={
        colmap_lex.get("詞目id", "詞目id"):"lex_id",
        colmap_lex.get("漢字", "漢字"):"lex_hanji",
        colmap_lex.get("羅馬字", "羅馬字"):"lex_hakka",
        colmap_lex.get("羅馬字音檔檔名", "音檔"):"lex_audio",
        colmap_lex.get("分類", "分類"):"lex_categories",
    })

    # 例句表欄位對應 (🔥 加入義項 ID)
    need_ex = ["詞目id","義項id","漢字","羅馬字","華語","音檔檔名"]
    colmap_ex = {}
    for want in need_ex:
        c = fuzzy_find_column(ex_df, [want, want.replace("id", "ID"), want.replace("id", "Id")])
        if c: colmap_ex[want] = c

    ex_df = ex_df.rename(columns={
        colmap_ex.get("詞目id", "詞目id"):"lex_id",
        colmap_ex.get("義項id", "sense_id"):"sense_id", # 🔥 
        colmap_ex.get("漢字", "漢字"):"ex_hanji",
        colmap_ex.get("羅馬字", "羅馬字"):"ex_hakka",
        colmap_ex.get("華語", "華語"):"ex_mandarin",
        colmap_ex.get("音檔檔名", "音檔"):"ex_audio",
    })

    # 清洗
    for df, cols in [
        (lex_df, ["lex_id","lex_hanji","lex_hakka","lex_audio","lex_categories"]),
        (ex_df,  ["lex_id","sense_id","ex_hanji","ex_hakka","ex_mandarin","ex_audio"]),
    ]:
        for c in cols:
            if c in df.columns:
                df[c] = df[c].map(safe_str)

    # 濾除沒有中文字的廢行
    ex_df = ex_df[(ex_df["ex_hanji"] != "") | (ex_df["ex_hakka"] != "")]

    # 🔥 建立精準單字對照表 (供切字後比對音檔與 lex_id 用)
    exact_lex_records = {}
    for _, row in lex_df.iterrows():
        lid = safe_str(row.get("lex_id"))
        hj  = safe_str(row.get("lex_hanji"))
        tl  = safe_str(row.get("lex_hakka"))
        la  = safe_str(row.get("lex_audio"))
        toks = tl.split() if tl else []
        if len(toks) == 1:
            clean_tl = strip_diacritics(tl).strip(".,?!:;\"'-")
            if clean_tl and clean_tl not in exact_lex_records:
                exact_lex_records[clean_tl] = {"lex_id": lid, "hanji": hj, "lex_audio": la}

    # 合併
    print("==> 合併詞目與例句…")
    merged = ex_df.merge(
        lex_df[["lex_id","lex_hanji","lex_hakka","lex_audio","lex_categories"]],
        on="lex_id", how="left"
    )
    if limit:
        merged = merged.head(limit).copy()
        print(f"   僅取前 {limit} 筆測試")
    print(f"   合併完成：{len(merged)} 列")

    # 候選池
    all_hanji = list(set([safe_str(x) for x in merged["lex_hanji"].tolist() if safe_str(x)]))
    all_hakka = list(set([normalize_hakka(x) for x in merged["lex_hakka"].tolist() if safe_str(x)]))

    # 分類切分
    def split_smallcats_logic(s: str) -> List[str]:
        s = safe_str(s)
        if not s: return []
        return [seg.strip() for seg in s.split(",") if seg.strip()]
    merged["small_cats"] = merged["lex_categories"].map(split_smallcats_logic)

    # 逐列產生
    print("==> 生成題目列…")
    rows_per_small: Dict[Tuple[str,str], List[dict]] = {}
    filtered_rows: List[dict] = []
    it = merged.to_dict(orient="records")
    total = len(it)
    t0 = time.time()
    iterator = tqdm(it, total=total, ncols=100, desc="Build rows") if HAS_TQDM else it

    for idx, rec in enumerate(iterator):
        if not HAS_TQDM and (idx % HEARTBEAT_EVERY == 0):
            heartbeat(idx, total, t0, note="building")

        lex_id   = safe_str(rec.get("lex_id"))
        sense_id = safe_str(rec.get("sense_id")) # 🔥
        l_hanji  = safe_str(rec.get("lex_hanji"))
        l_hakka  = normalize_hakka(rec.get("lex_hakka"))
        l_audio  = safe_str(rec.get("lex_audio"))
        e_hanji  = strip_bracket_notes(safe_str(rec.get("ex_hanji")))
        e_hakka  = strip_bracket_notes(normalize_hakka(rec.get("ex_hakka")))
        e_zh     = strip_bracket_notes(safe_str(rec.get("ex_mandarin")))
        e_audio  = safe_str(rec.get("ex_audio"))
        smalls   = rec.get("small_cats") or []

        # 僅檢查使用者畫面會看到的漢字／華語欄位。
        # lex_hakka 與 ex_hakka 本來就必須含羅馬字，不能拿來過濾。
        invalid_fields = [
            field_name
            for field_name, field_value in (
                ("lex_hanji", l_hanji),
                ("ex_hanji", e_hanji),
                ("ex_mandarin", e_zh),
            )
            if contains_latin_or_digit(field_value)
        ]

        if invalid_fields:
            filtered_rows.append({
                "source_row": idx + 2,
                "lex_id": lex_id,
                "sense_id": sense_id,
                "lex_hanji": l_hanji,
                "ex_hanji": e_hanji,
                "ex_mandarin": e_zh,
                "invalid_fields": ",".join(invalid_fields),
                "reason": "CONTAINS_LATIN_OR_DIGIT",
            })
            continue

        cloze_h = cloze_text(e_hanji, l_hanji) if e_hanji and l_hanji else e_hanji
        cloze_t = cloze_text(e_hakka, l_hakka) if e_hakka and l_hakka else e_hakka

        distract_h = best_distractors(l_hanji, all_hanji, k=MAX_DISTRACTORS)
        distract_t = best_distractors(l_hakka, all_hakka, k=MAX_DISTRACTORS)
        
        opts_h = [l_hanji] + [x for x in distract_h if x != l_hanji]
        opts_t = [l_hakka] + [x for x in distract_t if x != l_hakka]
        
        # 確保選項長度對齊，避免後端報錯
        opts_h = (opts_h + [""] * (MAX_DISTRACTORS + 1))[:MAX_DISTRACTORS + 1]
        opts_t = (opts_t + [""] * (MAX_DISTRACTORS + 1))[:MAX_DISTRACTORS + 1]

        # 🔥 Token 斷詞對齊處理
        tokens = token_split_hakka_sentence(e_hakka)
        token_hanjis = align_tokens_to_hanji(tokens, e_hanji)
        
        token_audios = []
        token_lexids = []
        for t in tokens:
            clean_t = strip_diacritics(t).strip(".,?!:;\"'-")
            match_rec = exact_lex_records.get(clean_t)
            if match_rec:
                token_audios.append(match_rec.get("lex_audio", ""))
                token_lexids.append(match_rec.get("lex_id", ""))
            else:
                token_audios.append("")
                token_lexids.append("")

        if not smalls:
            smalls = ["未分類"]

        for small in smalls:
            big = SMALL2BIG.get(small, "未分類")
            key = (big, small)
            rows_per_small.setdefault(key, []).append({
                "lex_id": lex_id,
                "sense_id": sense_id, # 🔥
                "lex_hanji": l_hanji,
                "lex_hakka": l_hakka,
                "lex_audio": l_audio,
                "ex_hanji": e_hanji,
                "ex_hakka": e_hakka,
                "ex_mandarin": e_zh,
                "ex_audio": e_audio,
                "cloze_hanji": cloze_h,
                "cloze_hakka": cloze_t,
                "answer_hanji": l_hanji,
                "answer_hakka": l_hakka,
                
                # 🔥 加入單字陣列
                "target_tokens": json.dumps(tokens, ensure_ascii=False),
                "token_hanji": json.dumps(token_hanjis, ensure_ascii=False),
                "token_lex_ids": json.dumps(token_lexids, ensure_ascii=False),
                "token_audio": json.dumps(token_audios, ensure_ascii=False),
                
                "options_hanji": json.dumps(opts_h, ensure_ascii=False),
                "options_hakka": json.dumps(opts_t, ensure_ascii=False),
                "big_category": big,
                "small_category": small,
            })

    # 準備輸出
    out_root = Path(OUT_ROOT)
    ensure_dir(out_root)
    print(f"==> 準備輸出 CSV（分類數：{len(rows_per_small)}）…")

    t1 = time.time()
    keys = list(rows_per_small.keys())
    keys_iter = tqdm(keys, ncols=100, desc="Write CSV") if HAS_TQDM else keys

    total_files = 0
    total_rows = 0

    for i, (big, small) in enumerate(keys_iter):
        out_dir = out_root / big
        out_dir.mkdir(parents=True, exist_ok=True)
        out_path = out_dir / f"{small}.csv"
        rows = rows_per_small[(big, small)]
        
        df = pd.DataFrame(rows, columns=[
            "lex_id", "sense_id",
            "lex_hanji","lex_hakka","lex_audio",
            "ex_hanji","ex_hakka","ex_mandarin","ex_audio",
            
            "target_tokens", "token_hanji", "token_lex_ids", "token_audio", # 🔥
            
            "cloze_hanji","cloze_hakka",
            "answer_hanji","answer_hakka",
            "options_hanji","options_hakka",
            "big_category","small_category"
        ])
        if not df.empty:
            # 依據 lex_id 去重，避免一題重複出現
            df = df.drop_duplicates(subset=["lex_id","small_category"], keep="first")
            
        df.to_csv(out_path, index=False, encoding="utf-8-sig")
        total_files += 1
        total_rows += len(df)

        if not HAS_TQDM and (i % 20 == 0):
            print(f"   wrote {out_path} ({len(df)} rows)", flush=True)

    report_path = out_root / FILTER_REPORT_NAME
    report_columns = [
        "source_row", "lex_id", "sense_id",
        "lex_hanji", "ex_hanji", "ex_mandarin",
        "invalid_fields", "reason",
    ]
    pd.DataFrame(filtered_rows, columns=report_columns).to_csv(
        report_path,
        index=False,
        encoding="utf-8-sig",
    )

    elapsed = time.time() - t_start
    print(
        f"==> 完成：共輸出 {total_files} 個小分類檔，"
        f"總列數 {total_rows}，排除 {len(filtered_rows)} 列，"
        f"總耗時 {elapsed:.1f}s"
    )
    print(f"==> 排除報告：{report_path}")

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=str, default=INPUT_ODS, help="ODS 檔路徑")
    ap.add_argument("--limit", type=int, default=None, help="只處理前 N 筆（用於測試）")
    args = ap.parse_args()
    main(input_ods=args.input, limit=args.limit)