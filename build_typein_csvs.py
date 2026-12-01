# -*- coding: utf-8 -*-
"""
build_typein_csvs.py  —  (V2 終極多音包容 + 聲調精準匹配版)

🔥 終極特色：
1. 產生整句的二維變體矩陣，解決客語「一詞多音 / 多種寫法」痛點！
2. 導入「最長向前匹配」且【嚴格保留聲調】，完美解決「真公道 (tsin kong tō)」被誤判為「進攻 (tsìn-kong)」的核彈級 Bug！
3. 容許連字號與空白的差異 (kong-tō == kong tō)，確保字典抓取 100% 準確！
"""

import re
import math
import json
import unicodedata
from collections import defaultdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

# ================== 可調參數（預設值） ==================
INPUT_ODS = "kautian.ods"
SHEET_LEX = "詞目"
SHEET_EX  = "例句"
OUT_ROOT  = "typein"          
# =====================================================

from hakka_common import load_category_map, default_lesson_map
CATEGORY_MAP = load_category_map()
SMALL2BIG: Dict[str, str] = {s: big for big, arr in CATEGORY_MAP.items() for s in arr}

def ensure_dir(p: Path): p.mkdir(parents=True, exist_ok=True)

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
    x = re.sub(r"[‐-‒–—―-]+", " ", x)   
    x = re.sub(r"--+", " ", x)          
    return re.sub(r"\s+", " ", x.strip())

# ====== 斷詞與匹配專用 Key ======

def hakka_lenient_key(s: str) -> str:
    """寬鬆 Key：拔掉聲調，供 2D 變體矩陣回推使用"""
    x = normalize_hakka(s).lower()
    x = x.replace("o\u0358", "oo").replace("O\u0358", "oo").replace("ⁿ", "n")
    nfd = unicodedata.normalize("NFD", x)
    x = "".join(ch for ch in nfd if unicodedata.category(ch) != "Mn")  
    x = re.sub(r"[^a-z'\s]+", " ", x)
    x = re.sub(r"\bj", "i", x)  
    return re.sub(r"\s+", " ", x).strip()

def segmentation_key(s: str) -> str:
    """
    🔥 斷詞專用 Key：【保留聲調】，拔除標點，統一把連字號與空白視為相同。
    這樣 tsin kong 就不會匹配到 tsìn-kong (進攻)！
    """
    x = normalize_hakka(s).lower()
    x = re.sub(r"[.,?!:;\"'\[\]()<>{}]+", "", x)
    x = re.sub(r"[\-‒–—―]+", " ", x)
    return re.sub(r"\s+", " ", x).strip()

# ==============================

_BRACKET_PAIRS = [(r"\(", r"\)"), (r"\[", r"\]"), (r"\{", r"\}"), (r"（", r"）"),
                  (r"［", r"］"), (r"【", r"】"), (r"〔", r"〕"), (r"〈", r"〉"),
                  (r"《", r"》"), (r"｛", r"｝")]
def extract_variants(s: str, is_hakka: bool = False) -> List[str]:
    s = safe_str(s)
    if not s: return []
    for l, r in _BRACKET_PAIRS:
        s = re.sub(l + r".*?" + r, "", s)
    parts = re.split(r"[\/／、,|]+", s)
    out = []
    for p in parts:
        p = normalize_hakka(p) if is_hakka else p.strip()
        if p and p not in out:
            out.append(p)
    return out

def normalize_colname(name: str) -> str:
    s = safe_str(name).replace("\ufeff", "")
    s = unicodedata.normalize("NFKC", s)
    return re.sub(r"\s+", "", s).lower()

def fuzzy_find_column(df: pd.DataFrame, keywords: List[str]) -> Optional[str]:
    norm_cols = {normalize_colname(c): c for c in df.columns}
    for k in [normalize_colname(x) for x in keywords]:
        if k in norm_cols: return norm_cols[k]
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

_CJK_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF\U00020000-\U0003134F]")
def han_char_count(s: str) -> int:
    return len(_CJK_RE.findall(safe_str(s)))

def contains_latin_or_hakka(s: str) -> bool:
    """
    只要句子含任何 Unicode LATIN 字母就視為混入客語標音／拉丁字。
    可抓 ASCII、全形拉丁、帶聲調字母與 ⁿ 等客語標音常見字元。
    """
    for ch in safe_str(s):
        if ch == "ⁿ":
            return True
        try:
            name = unicodedata.name(ch)
        except ValueError:
            continue
        if "LATIN" in name and ch.isalpha():
            return True
    return False

def filter_examples(
    ex_df: pd.DataFrame,
    max_sentence_hanji: int,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    kept_rows = []
    rejected_rows = []

    for _, row in ex_df.iterrows():
        item = row.to_dict()
        ex_hanji = safe_str(item.get("ex_hanji"))
        ex_huayu = safe_str(item.get("ex_huayu"))

        reasons = []

        if contains_latin_or_hakka(ex_hanji):
            reasons.append("HANJI_CONTAINS_LATIN_OR_HAKKA")
        if contains_latin_or_hakka(ex_huayu):
            reasons.append("HUAYU_CONTAINS_LATIN_OR_HAKKA")

        if max_sentence_hanji > 0:
            if han_char_count(ex_hanji) > max_sentence_hanji:
                reasons.append("HANJI_OVER_MAX")
            if ex_huayu and han_char_count(ex_huayu) > max_sentence_hanji:
                reasons.append("HUAYU_OVER_MAX")

        if reasons:
            rejected = dict(item)
            rejected["filter_reasons"] = "|".join(reasons)
            rejected["hanji_char_count"] = han_char_count(ex_hanji)
            rejected["huayu_char_count"] = han_char_count(ex_huayu)
            rejected_rows.append(rejected)
        else:
            kept_rows.append(item)

    kept_df = pd.DataFrame(kept_rows, columns=ex_df.columns)
    rejected_df = pd.DataFrame(rejected_rows)
    return kept_df, rejected_df

def split_smallcats(s: str) -> List[str]:
    s = safe_str(s)
    if not s: return []
    s = re.sub(r"[;/|]+", ",", s)
    return [seg.strip() for seg in s.split(",") if seg.strip()]

def token_split_hakka_sentence(hakka_sentence: str) -> List[str]:
    s = normalize_hakka(hakka_sentence)
    if not s: return []
    return s.split()

# 🔥 核心升級：最長向前匹配 (保留聲調)
def get_matched_tokens(ex_hakka: str, exact_lex_records: dict) -> Tuple[List[str], List[str], List[str]]:
    raw_tokens = normalize_hakka(ex_hakka).split()
    tokens = []
    token_lexids = []
    token_audios = []

    i = 0
    n = len(raw_tokens)
    while i < n:
        match_found = False
        # 由最長長度慢慢縮小測試，實現「多字優先」
        for k in range(n - i, 0, -1):
            cand_seq = " ".join(raw_tokens[i : i+k])
            # 使用保留聲調的 segmentation_key 來匹配！
            cand_key = segmentation_key(cand_seq)
            
            if cand_key in exact_lex_records:
                # 找到最長的多字詞組合！
                tokens.append(cand_seq)
                match_rec = exact_lex_records[cand_key]
                token_lexids.append(match_rec["lex_id"])
                token_audios.append(match_rec["lex_audio"])
                i += k
                match_found = True
                break
        
        # 真的找不到任何字典匹配，保留原單字
        if not match_found:
            tokens.append(raw_tokens[i])
            token_lexids.append("")
            token_audios.append("")
            i += 1

    return tokens, token_lexids, token_audios

def align_tokens_to_hanji(tokens: List[str], hanji_sentence: str) -> List[str]:
    pure_hanji = [c for c in hanji_sentence if unicodedata.category(c)[0] not in ('P', 'Z')]
    token_hanjis = []
    char_idx = 0
    for t in tokens:
        clean_t = t.replace("--", "-")
        for p in ".,?!:;\"'()[]{}<>，。！？；：「」『』、":
            clean_t = clean_t.replace(p, "")
            
        # 計算音節數：以空白和連字號拆分
        parts = [p for p in re.split(r"[\s\-]+", clean_t) if p.strip()]
        syl_count = max(1, len(parts))
        
        matched = "".join(pure_hanji[char_idx : char_idx + syl_count])
        token_hanjis.append(matched)
        char_idx += syl_count
    return token_hanjis

def read_sheet_with_fallback(path: str, hint: str, must_contains: str) -> pd.DataFrame:
    try: return pd.read_excel(path, sheet_name=hint, engine="odf", keep_default_na=False)
    except Exception:
        xls = pd.ExcelFile(path, engine="odf")
        target = next((sname for sname in xls.sheet_names if must_contains in sname), None)
        if target is None: raise RuntimeError(f"找不到『{must_contains}』工作表")
        return pd.read_excel(path, sheet_name=target, engine="odf", keep_default_na=False)

def read_lex_sheet(path: str) -> pd.DataFrame:
    df = read_sheet_with_fallback(path, SHEET_LEX, "詞目")
    need = {
        "lex_id":   ["詞目id","詞目ID","lex_id","詞目Id","詞目"],
        "hanji":    ["漢字","漢語","漢字詞目"],
        "hakka":    ["羅馬字","客語標音","客語標音","客語標音拼音","羅馬拼音"],
        "lex_audio":["羅馬字音檔檔名","音檔檔名","羅馬音檔","羅馬字音檔"],
        "categories":["分類","語意分類","小分類"],
    }
    colmap = {key: fuzzy_find_column(df, keys) for key, keys in need.items() if fuzzy_find_column(df, keys)}
    return pd.DataFrame({
        "lex_id":    normalize_lex_id_series(df[colmap["lex_id"]]),
        "lex_hanji": df[colmap["hanji"]].map(safe_str),
        "lex_hakka": df[colmap["hakka"]].map(normalize_hakka),
        "lex_audio": df[colmap["lex_audio"]].map(safe_str),
        "categories":df[colmap["categories"]].map(safe_str),
    })

def read_example_sheet(path: str) -> pd.DataFrame:
    df = read_sheet_with_fallback(path, SHEET_EX, "例句")
    need = {
        "lex_id": ["詞目id","詞目ID","lex_id","詞目Id","詞目"],
        "sense_id": ["義項id", "sense_id", "義項ID"], 
        "hanji":  ["漢字","例句漢字","漢語例句","例句(漢字)","例句漢語"],
        "hakka":  ["羅馬字","客語標音","客語標音","例句羅馬字","羅馬字例句"],
        "huayu":  ["華語","華語翻譯","意思","釋義","解釋"],
        "ex_audio":["音檔檔名","例句音檔檔名","例句音檔","音檔"],
    }
    colmap = {key: fuzzy_find_column(df, keys) for key, keys in need.items() if fuzzy_find_column(df, keys)}
    out = pd.DataFrame({
        "lex_id":   normalize_lex_id_series(df[colmap["lex_id"]]),
        "sense_id": normalize_lex_id_series(df[colmap["sense_id"]]) if "sense_id" in colmap else "",
        "ex_hanji": df[colmap["hanji"]].map(safe_str),
        "ex_hakka": df[colmap["hakka"]].map(normalize_hakka),
        "ex_huayu": df[colmap["huayu"]].map(safe_str),
        "ex_audio": df[colmap["ex_audio"]].map(safe_str),
    })
    return out[(out["ex_hanji"]!="") | (out["ex_hakka"]!="") | (out["ex_huayu"]!="")]

_BLANK = "______"            
_BRACKET_L = "［"; _BRACKET_R = "］"

def mask_hanji_once(ex_hanji: str, lex_hanji: str) -> Optional[str]:
    if not ex_hanji or not lex_hanji: return None
    s = ex_hanji; t = lex_hanji
    t_clean = extract_variants(t, is_hakka=False)[0] if extract_variants(t, False) else t
    idx = s.find(t_clean)
    if idx >= 0: return s[:idx] + _BRACKET_L + "＿"*max(2, len(t_clean)) + _BRACKET_R + s[idx+len(t_clean):]
    return None

def _split_with_delims(s: str) -> List[str]:
    return [p for p in re.split(r"(\s+|-)", s) if p != ""]

def mask_hakka_once(ex_hakka: str, lex_hakka: str) -> Optional[str]:
    if not ex_hakka or not lex_hakka: return None
    variants = extract_variants(lex_hakka, is_hakka=True)
    target_key = hakka_lenient_key(variants[0] if variants else lex_hakka)
    if not target_key: return None

    chunks = _split_with_delims(ex_hakka)
    out, replaced = [], False
    for ch in chunks:
        if re.fullmatch(r"(\s+|-)", ch):
            out.append(ch); continue
        if not replaced and hakka_lenient_key(ch) == target_key:
            out.append(_BRACKET_L + _BLANK + _BRACKET_R)
            replaced = True
        else: out.append(ch)
    if replaced: return "".join(out)
    return None

def build_small_unified(
    lex_df: pd.DataFrame,
    ex_df: pd.DataFrame,
    exact_lex_records: dict,
    hakka_variants_map: dict, 
    hanji_variants_map: dict, 
    small: str, out_root: Path
) -> Optional[Path]:
    
    big = SMALL2BIG.get(small, "未分組")
    in_small = lex_df[lex_df["categories"].map(lambda s: small in split_smallcats(s))].copy()
    if in_small.empty: return None

    merged = in_small.merge(ex_df, how="inner", on="lex_id")
    if merged.empty: return None

    rows = []
    for idx, r in merged.reset_index(drop=True).iterrows():
        lex_id = safe_str(r["lex_id"])
        sense_id = safe_str(r["sense_id"]) 
        lex_hanji = safe_str(r["lex_hanji"])
        lex_hakka = safe_str(r["lex_hakka"])
        lex_audio = safe_str(r["lex_audio"])
        ex_hanji = safe_str(r["ex_hanji"])
        ex_hakka = safe_str(r["ex_hakka"])
        ex_huayu = safe_str(r["ex_huayu"])
        ex_audio = safe_str(r["ex_audio"])

        mh = mask_hanji_once(ex_hanji, lex_hanji) if ex_hanji and lex_hanji else None
        mt = mask_hakka_once(ex_hakka, lex_hakka) if ex_hakka and lex_hakka else None
        if not mh and not mt: continue
        
        accepted_h = extract_variants(lex_hanji, is_hakka=False)
        accepted_t = extract_variants(lex_hakka, is_hakka=True)
        accepted_t_keys = [hakka_lenient_key(x) for x in accepted_t if hakka_lenient_key(x)]
        
        # 🔥 採用保留聲調的最長向前匹配取得 Tokens
        tokens, token_lexids, token_audios = get_matched_tokens(ex_hakka, exact_lex_records)
        token_hanjis = align_tokens_to_hanji(tokens, ex_hanji)
        
        # 建立整句 2D 變體矩陣，支援交叉比對
        sentence_hakka_variants = []
        for t in tokens:
            k = hakka_lenient_key(t)
            if k in hakka_variants_map:
                sentence_hakka_variants.append(list(hakka_variants_map[k]))
            else:
                sentence_hakka_variants.append([t])
                
        sentence_hanji_variants = []
        for h in token_hanjis:
            if h in hanji_variants_map:
                sentence_hanji_variants.append(list(hanji_variants_map[h]))
            else:
                sentence_hanji_variants.append([h])

        qid = f"{lex_id}-{idx}-U"
        rows.append({
            "qid": qid,
            "lex_id": lex_id,
            "sense_id": sense_id,
            "lex_hanji": lex_hanji,
            "lex_hakka": lex_hakka,
            "lex_audio": lex_audio,
            "ex_hanji": ex_hanji,
            "ex_hakka": ex_hakka,
            "ex_huayu": ex_huayu,
            "ex_audio": ex_audio,
            
            "target_tokens": json.dumps(tokens, ensure_ascii=False),
            "token_hanji": json.dumps(token_hanjis, ensure_ascii=False),
            "token_lex_ids": json.dumps(token_lexids, ensure_ascii=False),
            "token_audio": json.dumps(token_audios, ensure_ascii=False),
            
            "sentence_hakka_variants": json.dumps(sentence_hakka_variants, ensure_ascii=False),
            "sentence_hanji_variants": json.dumps(sentence_hanji_variants, ensure_ascii=False),
            
            "prompt_hanji_mask": mh or "",
            "prompt_hakka_mask": mt or "",
            "answer_hanji": lex_hanji,
            "answer_hakka": lex_hakka,
            "answer_hakka_key": hakka_lenient_key(lex_hakka) if lex_hakka else "",
            
            "accepted_hanji": json.dumps(accepted_h, ensure_ascii=False),
            "accepted_hakka": json.dumps(accepted_t, ensure_ascii=False),
            "accepted_hakka_keys": json.dumps(accepted_t_keys, ensure_ascii=False),
            
            "big_category": big,
            "small_category": small,
        })

    if not rows: return None

    out_dir = out_root / big
    ensure_dir(out_dir)
    out_path = out_dir / f"{small}.csv"
    df_out = pd.DataFrame(rows)
    df_out.to_csv(out_path, index=False, encoding="utf-8-sig")
    return out_path

def main(
    input_ods: str,
    out_root: str = OUT_ROOT,
    max_sentence_hanji: int = 20,
):
    print(f"==> 讀取：{input_ods}")
    lex_df = read_lex_sheet(input_ods)
    ex_df  = read_example_sheet(input_ods)

    original_count = len(ex_df)
    ex_df, filtered_df = filter_examples(
        ex_df,
        max_sentence_hanji=max_sentence_hanji,
    )

    out_root_path = Path(out_root)
    ensure_dir(out_root_path)

    if not filtered_df.empty:
        report_path = out_root_path / "_filtered_typein_questions.csv"
        filtered_df.to_csv(
            report_path,
            index=False,
            encoding="utf-8-sig",
        )
        print(
            f"==> 題目過濾：{original_count} → {len(ex_df)}；"
            f"略過 {len(filtered_df)} 題"
        )
        print(f"==> 過濾報告：{report_path}")
    else:
        print(
            f"==> 題目過濾：{original_count} → {len(ex_df)}；"
            "略過 0 題"
        )

    hakka_variants_map = defaultdict(set)
    hanji_variants_map = defaultdict(set)
    exact_lex_records = {}

    # 🔥 建立全域多音字庫與聲調精準字典
    for _, row in lex_df.iterrows():
        t_vars = extract_variants(row["lex_hakka"], is_hakka=True)
        h_vars = extract_variants(row["lex_hanji"], is_hakka=False)

        t_keys = [hakka_lenient_key(v) for v in t_vars if hakka_lenient_key(v)]
        for k in t_keys:
            hakka_variants_map[k].update(t_vars)

        for h in h_vars:
            if h: hanji_variants_map[h].update(h_vars)
            
        lid, la = safe_str(row["lex_id"]), safe_str(row["lex_audio"])
        
        # 允許包含空白與連字號的詞彙進入字典匹配池
        for t_var in t_vars:
            # 這裡改用 segmentation_key 來儲存！
            k_seg = segmentation_key(t_var)
            if k_seg and k_seg not in exact_lex_records:
                exact_lex_records[k_seg] = {"lex_id": lid, "lex_audio": la}

    smalls = [s for arr in CATEGORY_MAP.values() for s in arr]
    total_files, total_items = 0, 0
    for small in smalls:
        p = build_small_unified(
            lex_df, ex_df, exact_lex_records, 
            hakka_variants_map, hanji_variants_map, 
            small, out_root_path
        )
        if p:
            df = pd.read_csv(p)
            total_files += 1
            total_items += len(df)
            print(f"✓ {SMALL2BIG.get(small,'未分組')}/{small} → {p}（{len(df)} 題）")
            
    print(f"\n==> 🎯 完成：輸出 {total_files} 個 CSV、共 {total_items} 題 到 {out_root}")

if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--input",
        type=str,
        default=INPUT_ODS,
        help="ODS 檔案路徑",
    )
    ap.add_argument(
        "--out",
        type=str,
        default=OUT_ROOT,
        help="輸出根目錄（預設 typein）",
    )
    ap.add_argument(
        "--max-sentence-hanji",
        type=int,
        default=20,
        help=(
            "漢字與華語句最多 CJK 字數；"
            "預設 20，0 表示不限制"
        ),
    )
    args = ap.parse_args()

    main(
        input_ods=args.input,
        out_root=args.out,
        max_sentence_hanji=args.max_sentence_hanji,
    )
