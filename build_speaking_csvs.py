# -*- coding: utf-8 -*-
"""
build_speaking_csvs.py (with optional Han count filters & Token Alignment)
把 kautian.ods 的「詞目」與「例句」用 詞目id 串接，依小分類輸出：
speak/<大分類>/<小分類>.csv

更新特色：
- 修正 categories 合併時的 KeyError。
- 引入 WordTile 邏輯：自動將例句切分，並對齊客語標音、漢字、單字詞目ID、單字音檔。
- 新增欄位：target_tokens, token_hanji, token_lex_ids, token_audio (皆為 JSON Array 格式)
"""

import re
import json
import math
import unicodedata
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

# ================== 可調參數（預設值） ==================
INPUT_ODS = "kautian.ods"
SHEET_LEX = "詞目"
SHEET_EX  = "例句"
OUT_ROOT  = "speak"
# =====================================================

from hakka_common import load_category_map, default_lesson_map
CATEGORY_MAP = load_category_map()
SMALL2BIG: Dict[str, str] = {s: big for big, arr in CATEGORY_MAP.items() for s in arr}

# ----------------- utils -----------------
def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def safe_str(x) -> str:
    if x is None:
        return ""
    try:
        if isinstance(x, float) and math.isnan(x):
            return ""
    except Exception:
        pass
    s = str(x)
    return s.strip()

def normalize_hakka(s: str) -> str:
    s = safe_str(s)
    x = unicodedata.normalize("NFC", s)
    x = x.replace("’", "'").replace("`", "'").replace("–", "-")
    return re.sub(r"\s+", " ", x.strip())

def normalize_colname(name: str) -> str:
    s = safe_str(name)
    s = s.replace("\ufeff", "")
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"\s+", "", s)
    return s.lower()

def fuzzy_find_column(df: pd.DataFrame, keywords: List[str]) -> Optional[str]:
    norm_cols = {normalize_colname(c): c for c in df.columns}
    norm_keys = [normalize_colname(k) for k in keywords]
    for nk in norm_keys:
        if nk in norm_cols:
            return norm_cols[nk]
    for nk in norm_keys:
        for nc, orig in norm_cols.items():
            if nk in nc:
                return orig
    return None

def normalize_lex_id_series(s: pd.Series) -> pd.Series:
    def _norm(v):
        if v is None: return ""
        if isinstance(v, int): return str(v)
        if isinstance(v, float):
            if math.isnan(v): return ""
            iv = int(v)
            return str(iv) if abs(v - iv) < 1e-9 else str(v)
        return safe_str(v)
    return s.map(_norm)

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
def han_char_count(s: str) -> int:
    return len(_CJK_RE.findall(safe_str(s)))

def split_smallcats(s: str) -> List[str]:
    s = safe_str(s)
    if not s: return []
    s = re.sub(r"[;/|]+", ",", s)
    return [seg.strip() for seg in s.split(",") if seg.strip()]

# ====== 新增：WordTile 的斷詞與對齊工具 ======
def strip_diacritics(s: str) -> str:
    s = normalize_hakka(s)
    nfkd = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()

def token_split_hakka_sentence(hakka_sentence: str) -> List[str]:
    s = normalize_hakka(hakka_sentence)
    if not s: return []
    return s.split()

def align_tokens_to_hanji(tokens: List[str], hanji_sentence: str) -> List[str]:
    """透過計算音節數量精準切分台文漢字"""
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

# ----------------- 讀資料 -----------------
def read_sheet_with_fallback(path: str, hint: str, must_contains: str) -> pd.DataFrame:
    try:
        return pd.read_excel(path, sheet_name=hint, engine="odf", keep_default_na=False)
    except Exception:
        xls = pd.ExcelFile(path, engine="odf")
        target = None
        for sname in xls.sheet_names:
            if must_contains in sname:
                target = sname; break
        if target is None:
            raise RuntimeError(f"找不到『{must_contains}』工作表")
        return pd.read_excel(path, sheet_name=target, engine="odf", keep_default_na=False)

def read_lex_sheet(path: str, debug: bool=False) -> pd.DataFrame:
    df = read_sheet_with_fallback(path, SHEET_LEX, "詞目")
    need = {
        "lex_id":   ["詞目id","詞目ID","lex_id","詞目Id","詞目"],
        "hanji":    ["漢字","漢語","漢字詞目"],
        "hakka":    ["羅馬字","客語標音","客語標音","客語標音拼音","羅馬拼音"],
        "lex_audio":["羅馬字音檔檔名","音檔檔名","羅馬音檔","羅馬字音檔","lex_audio"],
        "categories":["分類","語意分類","小分類","categories"],
    }
    colmap: Dict[str, str] = {}
    for key, keys in need.items():
        col = fuzzy_find_column(df, keys)
        if col: colmap[key] = col
        
    out = pd.DataFrame({
        "lex_id":    normalize_lex_id_series(df[colmap["lex_id"]]),
        "lex_hanji": df[colmap["hanji"]].map(safe_str),
        "lex_hakka": df[colmap["hakka"]].map(normalize_hakka),
        "lex_audio": df[colmap["lex_audio"]].map(safe_str),
        "categories":df[colmap["categories"]].map(safe_str),
    })
    return out

def read_example_sheet(path: str, debug: bool=False) -> pd.DataFrame:
    df = read_sheet_with_fallback(path, SHEET_EX, "例句")
    need = {
        "lex_id":   ["詞目id","詞目ID","lex_id","詞目Id","詞目"],
        "sense_id": ["義項id","義項ID","sense_id"],
        "hanji":    ["例句漢字","漢字例句","句漢字","漢字句","例句","漢字"],
        "hakka":    ["例句客語標音","例句羅馬字","客語標音例句","羅馬字例句","句客語標音","客語標音句","羅馬字","客語標音"],
        "huayu":    ["華語","華語例句","例句華語","華語翻譯","意思","釋義","解釋"],
        "ex_audio": ["音檔檔名","例句音檔檔名","例句音檔","音檔"],
        "categories":["分類","小分類","category","categories"]
    }
    colmap: Dict[str, str] = {}
    for key, keys in need.items():
        col = fuzzy_find_column(df, keys)
        if col: colmap[key] = col
        
    out = pd.DataFrame({
        "lex_id":     normalize_lex_id_series(df[colmap["lex_id"]]) if "lex_id" in colmap else "",
        "sense_id":   normalize_lex_id_series(df[colmap["sense_id"]]) if "sense_id" in colmap else "",
        "ex_hanji":   df[colmap["hanji"]].map(safe_str) if "hanji" in colmap else "",
        "ex_hakka":   df[colmap["hakka"]].map(normalize_hakka) if "hakka" in colmap else "",
        "ex_huayu":   df[colmap["huayu"]].map(safe_str) if "huayu" in colmap else "",
        "ex_audio":   df[colmap["ex_audio"]].map(safe_str) if "ex_audio" in colmap else "",
        "categories": df[colmap["categories"]].map(safe_str) if "categories" in colmap else "",
    })
    out = out[(out["ex_hanji"] != "") | (out["ex_hakka"] != "") | (out["ex_huayu"] != "")]
    return out

# ----------------- 主流程 -----------------
def split_smallcats_list(s: str, small: str) -> bool:
    return small in split_smallcats(s)

def build_small_examples(
    lex_df: pd.DataFrame,
    ex_df: pd.DataFrame,
    small: str,
    out_root: Path,
    exact_lex_records: dict,
    min_ex_hanji: int = 0,
    max_ex_hanji: int = 20,
    min_lex_hanji: int = 0
) -> Optional[Path]:
    
    big = SMALL2BIG.get(small, "未分類")
    in_small = ex_df[ex_df["categories"].map(lambda s: split_smallcats_list(s, small))].copy()
    if in_small.empty:
        return None

    if min_ex_hanji and min_ex_hanji > 0:
        in_small = in_small[
            in_small["ex_hanji"].map(han_char_count) >= int(min_ex_hanji)
        ]
        if in_small.empty:
            return None

    # Speak 例句最多 20 個漢字；只計 CJK，標點與空白不算。
    if max_ex_hanji and max_ex_hanji > 0:
        in_small = in_small[
            in_small["ex_hanji"].map(han_char_count) <= int(max_ex_hanji)
        ]
        if in_small.empty:
            return None

    merged = in_small.merge(lex_df[["lex_id", "lex_hanji", "lex_hakka", "lex_audio"]], on="lex_id", how="left")

    if min_lex_hanji and min_lex_hanji > 0:
        merged = merged[merged["lex_hanji"].map(han_char_count) >= int(min_lex_hanji)]
        if merged.empty: return None

    merged["big_category"] = big
    merged["small_category"] = small

    for c in ["lex_hanji", "lex_hakka", "lex_audio"]:
        merged[c] = merged[c].map(safe_str)

    # 🔥 執行 WordTile 的斷詞對齊邏輯
    tokens_list = []
    token_hanji_list = []
    token_lex_ids_list = []
    token_audio_list = []

    for _, row in merged.iterrows():
        tl_sent = safe_str(row["ex_hakka"])
        hj_sent = safe_str(row["ex_hanji"])
        
        tokens = token_split_hakka_sentence(tl_sent)
        token_hanjis = align_tokens_to_hanji(tokens, hj_sent)
        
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

        tokens_list.append(json.dumps(tokens, ensure_ascii=False))
        token_hanji_list.append(json.dumps(token_hanjis, ensure_ascii=False))
        token_lex_ids_list.append(json.dumps(token_lexids, ensure_ascii=False))
        token_audio_list.append(json.dumps(token_audios, ensure_ascii=False))
        
    merged["target_tokens"] = tokens_list
    merged["token_hanji"] = token_hanji_list
    merged["token_lex_ids"] = token_lex_ids_list
    merged["token_audio"] = token_audio_list

    cols = [
        "lex_id", "sense_id",
        "lex_hanji", "lex_hakka", "lex_audio",
        "ex_hanji", "ex_hakka", "ex_huayu", "ex_audio",
        "target_tokens", "token_hanji", "token_lex_ids", "token_audio",
        "big_category", "small_category"
    ]
    merged = merged[cols]

    out_dir = out_root / big
    ensure_dir(out_dir)
    out_path = out_dir / f"{small}.csv"
    merged.to_csv(out_path, index=False, encoding="utf-8-sig")
    return out_path

def main(
    input_ods: str,
    out_root: str = OUT_ROOT,
    only_small: Optional[str] = None,
    debug: bool = False,
    min_ex_hanji: int = 0,
    max_ex_hanji: int = 20,
    min_lex_hanji: int = 0
):
    print(f"==> 讀取：{input_ods}")
    lex_df = read_lex_sheet(input_ods, debug=debug)
    ex_df  = read_example_sheet(input_ods, debug=debug)

    # 🔥 建立精準單字對照表 (供切字後比對音檔與 lex_id 用)
    exact_lex_records = {}
    for _, row in lex_df.iterrows():
        lid = safe_str(row["lex_id"])
        hj  = safe_str(row["lex_hanji"])
        tl  = safe_str(row["lex_hakka"])
        la  = safe_str(row["lex_audio"])
        toks = tl.split() if tl else []
        if len(toks) == 1:
            clean_tl = strip_diacritics(tl).strip(".,?!:;\"'-")
            if clean_tl and clean_tl not in exact_lex_records:
                exact_lex_records[clean_tl] = {"lex_id": lid, "hanji": hj, "lex_audio": la}

    # 🔥 修正 KeyError：妥善處理 categories 欄位的 Merge 衝突
    if "categories" in ex_df.columns:
        ex = ex_df.merge(lex_df[["lex_id","categories"]], on="lex_id", how="left", suffixes=("","_lex"))
        ex["categories"] = ex.apply(
            lambda r: r["categories"] if safe_str(r["categories"]) else safe_str(r.get("categories_lex","")), axis=1
        )
        ex_df = ex.drop(columns=[c for c in ex.columns if c.endswith("_lex")])
    else:
        ex_df = ex_df.merge(lex_df[["lex_id","categories"]], on="lex_id", how="left")
        ex_df["categories"] = ex_df["categories"].map(safe_str)

    out_root_path = Path(out_root)
    ensure_dir(out_root_path)

    smalls = [only_small] if only_small else [s for arr in CATEGORY_MAP.values() for s in arr]

    total = 0
    for small in smalls:
        p = build_small_examples(
            lex_df, ex_df, small, out_root_path,
            exact_lex_records=exact_lex_records,
            min_ex_hanji=min_ex_hanji,
            max_ex_hanji=max_ex_hanji,
            min_lex_hanji=min_lex_hanji
        )
        if p:
            total += 1
            print(f"✓ {SMALL2BIG.get(small,'未分類')}/{small} → {p}")
            
    print(f"\n==> 完成：輸出 {total} 個 CSV 到 {out_root}")

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=str, default=INPUT_ODS)
    ap.add_argument("--out", type=str, default=OUT_ROOT)
    ap.add_argument("--only-small", type=str, default=None)
    ap.add_argument("--debug", action="store_true")
    ap.add_argument(
        "--min-ex-hanji",
        type=int,
        default=4,
        help="例句漢字數 < N 的列移除（只計 CJK）；0 表示不過濾"
    )
    ap.add_argument(
        "--max-ex-hanji",
        type=int,
        default=20,
        help="例句漢字數 > N 的列移除（只計 CJK）；預設 20，0 表示不過濾"
    )
    ap.add_argument(
        "--min-lex-hanji",
        type=int,
        default=0,
        help="詞目漢字數 < N 的列移除（只計 CJK）；0 表示不過濾"
    )
    args = ap.parse_args()
    main(
        args.input, args.out, args.only_small, args.debug,
        min_ex_hanji=args.min_ex_hanji,
        max_ex_hanji=args.max_ex_hanji,
        min_lex_hanji=args.min_lex_hanji
    )