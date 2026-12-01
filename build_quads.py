# -*- coding: utf-8 -*-
"""
build_quads_by_category_v3.py — 同組客語標音唯一版

保留原本邏輯：
- 同一組四個詞目（不論順序）只出現一次。
- 每個 lex_id 有最大使用次數上限。
- 從「義項」表補 sense_id，沒有 sense_id 的詞不進題庫。
- 漢字彼此維持最小編輯距離限制。

V3 新增：
- 同一組內不允許出現相同客語標音，避免玩家無法判斷配對。
- 比對會統一 Unicode、引號、破折號及空白／單連字號格式。
- 保留雙連字號「--」的輕聲差異；sîn--khì 不會和 sîn-khì 視為相同。
- 有斜線、頓號或直線分隔的多種客語標音寫法，只要任一寫法重疊，就不會放在同組。
- 輸出前再做一次整組驗證，避免舊邏輯或資料異常漏網。
"""

import json
import math
import random
import unicodedata
import re
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import pandas as pd

# ================== 可調參數 ==================
INPUT_ODS    = "kautian.ods"
SHEET_LEX    = "詞目"
SHEET_SENSE  = "義項"
OUT_ROOT     = "quads"
GROUP_SIZE   = 4
MIN_HJ_DIFF  = 2
MAX_QUESTIONS_PER_SMALL = None
RANDOM_SEED  = 42
DEFAULT_MAX_PER_LEX = 2   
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


def _hakka_single_collision_key(value: str) -> str:
    """
    配對歧義判定用 key：
    - 保留聲調。
    - 統一 Unicode、大小寫、各種撇號與破折號。
    - 空白與單連字號視為相同分隔格式。
    - 雙連字號 -- 代表輕聲，保留其差異。
    - 去除不影響讀音辨識的外圍標點。
    """
    x = unicodedata.normalize("NFC", safe_str(value)).lower()
    x = (
        x.replace("’", "'")
         .replace("‘", "'")
         .replace("`", "'")
         .replace("ʼ", "'")
         .replace("‐", "-")
         .replace("‑", "-")
         .replace("‒", "-")
         .replace("–", "-")
         .replace("—", "-")
         .replace("―", "-")
    )

    # 先保護雙連字號，之後才統一空白與單連字號。
    x = re.sub(r"\s*--+\s*", "§", x)
    x = re.sub(r"[\s-]+", "", x)
    x = x.replace("§", "--")
    x = re.sub(r"[.,?!:;，。！？、；：()（）\[\]［］{}｛｝]+", "", x)
    return x.strip()


def hakka_collision_keys(value: str) -> set[str]:
    """
    一個詞目可能以 /、／、頓號或 | 列出多種讀音。
    任一讀音與同組其他詞目重疊，都視為衝突。
    """
    text = normalize_hakka(value)
    if not text:
        return set()

    parts = re.split(r"[/／、|]+", text)
    keys = {
        _hakka_single_collision_key(part)
        for part in parts
        if _hakka_single_collision_key(part)
    }
    return keys


def group_has_unique_hakka(group: List[dict]) -> bool:
    seen: set[str] = set()
    for item in group:
        keys = item.get("_hakka_keys") or hakka_collision_keys(item.get("hakka", ""))
        if not keys or seen.intersection(keys):
            return False
        seen.update(keys)
    return True

def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def normalize_colname(name: str) -> str:
    s = safe_str(name).replace("\ufeff", "")
    s = unicodedata.normalize("NFKC", s)
    return re.sub(r"\s+", "", s).lower()

def fuzzy_find_column(df: pd.DataFrame, keywords: List[str]) -> Optional[str]:
    norm_cols = {normalize_colname(c): c for c in df.columns}
    for k in [normalize_colname(x) for x in keywords]:
        if k in norm_cols: return norm_cols[k]
    for k in [normalize_colname(x) for x in keywords]:
        for nc, orig in norm_cols.items():
            if k in nc: return orig
    return None

def _norm_id(v) -> str:
    if v is None: return ""
    if isinstance(v, float):
        if math.isnan(v): return ""
        if v.is_integer(): return str(int(v))
    return safe_str(v)

def read_sheets(path: str) -> pd.DataFrame:
    try: return pd.read_excel(path, sheet_name=SHEET_LEX, engine="odf", keep_default_na=False)
    except Exception:
        xls = pd.ExcelFile(path, engine="odf")
        target = next((sname for sname in xls.sheet_names if "詞目" in sname), None)
        if target is None: raise RuntimeError("找不到『詞目』工作表")
        return pd.read_excel(path, sheet_name=target, engine="odf", keep_default_na=False)

def get_sense_id_map(path: str) -> Dict[str, str]:
    try:
        try: df = pd.read_excel(path, sheet_name=SHEET_SENSE, engine="odf", keep_default_na=False)
        except Exception:
            xls = pd.ExcelFile(path, engine="odf")
            target = next((sname for sname in xls.sheet_names if "義項" in sname), None)
            if not target: return {}
            df = pd.read_excel(path, sheet_name=target, engine="odf", keep_default_na=False)
            
        lex_col = fuzzy_find_column(df, ["詞目id","詞目ID","lex_id","詞目Id","詞目"])
        sense_col = fuzzy_find_column(df, ["義項id", "sense_id", "義項ID"])
        
        if not lex_col or not sense_col: return {}
        
        mapping = {}
        for _, row in df.iterrows():
            lid = _norm_id(row[lex_col])
            sid = _norm_id(row[sense_col])
            if lid and sid and lid not in mapping:
                mapping[lid] = sid
        return mapping
    except Exception as e:
        print(f"⚠️ 無法讀取義項表抓取 sense_id: {e}")
        return {}

def normalize_lex_df(df: pd.DataFrame, sense_map: Dict[str, str]) -> pd.DataFrame:
    need = {
        "lex_id": ["詞目id","詞目ID","lex_id","詞目Id","詞目"],
        "hanji": ["漢字","漢語","漢字詞目"],
        "hakka": ["羅馬字","客語標音","客語標音","客語標音拼音","羅馬拼音"],
        "lex_audio": ["羅馬字音檔檔名","音檔檔名","羅馬音檔","羅馬字音檔"],
        "categories": ["分類","語意分類","小分類"],
    }
    colmap: Dict[str, str] = {}
    for key, keys in need.items():
        col = fuzzy_find_column(df, keys)
        if col: colmap[key] = col
        
    missing = [k for k in need if k not in colmap]
    if missing:
        raise ValueError(f"詞目表缺欄位：{missing}；實際欄位：{list(df.columns)}")

    out = pd.DataFrame({
        "lex_id": df[colmap["lex_id"]].map(_norm_id),
        "hanji": df[colmap["hanji"]].map(safe_str),
        "hakka": df[colmap["hakka"]].map(normalize_hakka),
        "lex_audio": df[colmap["lex_audio"]].map(safe_str),
        "categories": df[colmap["categories"]].map(safe_str),
    })
    
    out["sense_id"] = out["lex_id"].map(lambda x: sense_map.get(x, ""))
    return out

def split_smallcats(s: str) -> List[str]:
    s = safe_str(s)
    if not s: return []
    return [seg.strip() for seg in s.split(",") if seg.strip()]

def levenshtein(a: str, b: str) -> int:
    a, b = list(a), list(b)
    n, m = len(a), len(b)
    if n == 0: return m
    if m == 0: return n
    dp = list(range(m+1))
    for i in range(1, n+1):
        prev = dp[0]
        dp[0] = i
        for j in range(1, m+1):
            cur = dp[j]
            cost = 0 if a[i-1] == b[j-1] else 1
            dp[j] = min(dp[j] + 1, dp[j-1] + 1, prev + cost)
            prev = cur
    return dp[m]

def ok_pair(h1: str, h2: str, min_diff: int) -> bool:
    return levenshtein(h1, h2) >= min_diff

def make_quads(df_small: pd.DataFrame,
               group_size: int = GROUP_SIZE,
               min_hj_diff: int = MIN_HJ_DIFF,
               limit: Optional[int] = MAX_QUESTIONS_PER_SMALL,
               max_per_lex: Optional[int] = DEFAULT_MAX_PER_LEX) -> List[dict]:
    
    pool = df_small[["lex_id", "sense_id", "hanji", "hakka", "lex_audio"]].copy()
    
    pool = pool[(pool["hanji"] != "") & (pool["hakka"] != "") & (pool["sense_id"] != "")].copy()

    # 每個詞目先算出所有客語標音變體的衝突 key。
    pool["_hakka_keys"] = pool["hakka"].map(hakka_collision_keys)
    pool = pool[pool["_hakka_keys"].map(bool)]

    items = pool.to_dict(orient="records")

    if len(items) < group_size: return []

    random.shuffle(items)

    used_combo_keys = set()
    per_lex_usage: Dict[str, int] = {}
    results: List[dict] = []

    attempts = 0
    MAX_ATTEMPTS = len(items) * 20

    while (limit is None or len(results) < limit) and attempts < MAX_ATTEMPTS:
        attempts += 1
        seed = random.choice(items)
        if max_per_lex is not None and per_lex_usage.get(seed["lex_id"], 0) >= max_per_lex:
            continue

        group = [seed]
        for cand in random.sample(items, k=min(len(items), 64)):
            if len(group) >= group_size: break
            lid = cand["lex_id"]
            if max_per_lex is not None and per_lex_usage.get(lid, 0) >= max_per_lex: continue
            if any(lid == g["lex_id"] for g in group): continue
            if not all(ok_pair(cand["hanji"], g["hanji"], min_hj_diff) for g in group): continue

            # 關鍵修正：同一組內任一客語標音寫法不可重複。
            cand_hakka_keys = cand.get("_hakka_keys") or set()
            if not cand_hakka_keys:
                continue
            if any(cand_hakka_keys.intersection(g.get("_hakka_keys") or set()) for g in group):
                continue

            group.append(cand)

        if len(group) != group_size: continue
        if not group_has_unique_hakka(group): continue

        combo_key = frozenset(g["lex_id"] for g in group)
        if combo_key in used_combo_keys: continue

        used_combo_keys.add(combo_key)
        for g in group:
            per_lex_usage[g["lex_id"]] = per_lex_usage.get(g["lex_id"], 0) + 1

        # 最後一道保護：寫出前再驗證一次，避免任何同客語標音題組漏網。
        if not group_has_unique_hakka(group):
            continue

        results.append({
            "lex_ids":   [g["lex_id"]    for g in group],
            "sense_ids": [g["sense_id"]  for g in group],
            "hanji":     [g["hanji"]     for g in group],
            "hakka":     [g["hakka"]     for g in group],
            "audio":     [g["lex_audio"] for g in group],
            "hakka_unique_keys": [sorted(g["_hakka_keys"]) for g in group],
        })

    return results

def build_for_small(lex_df: pd.DataFrame,
                    big: str,
                    small: str,
                    out_root: Path,
                    group_size: int = GROUP_SIZE,
                    min_hj_diff: int = MIN_HJ_DIFF,
                    limit: Optional[int] = MAX_QUESTIONS_PER_SMALL,
                    max_per_lex: Optional[int] = DEFAULT_MAX_PER_LEX) -> int:
    
    in_small = lex_df[lex_df["categories"].map(lambda s: small in split_smallcats(s))].copy()
    if in_small.empty: return 0

    quads = make_quads(in_small, group_size, min_hj_diff, limit, max_per_lex)
    if not quads: return 0

    out_dir = out_root / big
    ensure_dir(out_dir)
    out_path = out_dir / f"{small}.csv"

    rows = []
    for q in quads:
        rows.append({
            "lex_ids":   json.dumps(q["lex_ids"], ensure_ascii=False),
            "sense_ids": json.dumps(q["sense_ids"], ensure_ascii=False),
            "hanji":     json.dumps(q["hanji"], ensure_ascii=False),
            "hakka":     json.dumps(q["hakka"], ensure_ascii=False),
            "audio":     json.dumps(q["audio"], ensure_ascii=False),
            "big_category": big,
            "small_category": small,
        })

    df = pd.DataFrame(rows, columns=["lex_ids", "sense_ids", "hanji", "hakka", "audio", "big_category", "small_category"])
    df.to_csv(out_path, index=False, encoding="utf-8-sig")
    return len(df)

def main(input_ods: str,
         out_root: str = OUT_ROOT,
         only_small: Optional[str] = None,
         limit_per_small: Optional[int] = MAX_QUESTIONS_PER_SMALL,
         group_size: int = GROUP_SIZE,
         min_hj_diff: int = MIN_HJ_DIFF,
         max_per_lex: Optional[int] = DEFAULT_MAX_PER_LEX):
    
    print(f"==> 讀取：{input_ods}")
    
    sense_map = get_sense_id_map(input_ods)
    lex_df_raw = read_sheets(input_ods)
    lex_df = normalize_lex_df(lex_df_raw, sense_map)

    out_root_path = Path(out_root)
    ensure_dir(out_root_path)

    total_files = 0
    total_rows  = 0

    if only_small:
        big = SMALL2BIG.get(only_small, "未分組")
        n = build_for_small(lex_df, big, only_small, out_root_path,
                            group_size=group_size, min_hj_diff=min_hj_diff,
                            limit=limit_per_small, max_per_lex=max_per_lex)
        print(f"✓ 小分類「{only_small}」→ {n} 題")
        total_files += 1 if n > 0 else 0
        total_rows  += n
    else:
        for big, smalls in CATEGORY_MAP.items():
            for small in smalls:
                n = build_for_small(lex_df, big, small, out_root_path,
                                    group_size=group_size, min_hj_diff=min_hj_diff,
                                    limit=limit_per_small, max_per_lex=max_per_lex)
                if n > 0:
                    print(f"✓ {big}/{small} → {n} 題")
                    total_files += 1
                    total_rows  += n

    print(f"\n==> 完成：輸出 {total_files} 個 CSV，總題數 {total_rows}")

if __name__ == "__main__":
    import argparse
    random.seed(RANDOM_SEED)
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=str, default=INPUT_ODS)
    ap.add_argument("--out", type=str, default=OUT_ROOT)
    ap.add_argument("--only-small", type=str, default=None)
    ap.add_argument("--limit", type=int, default=None)
    ap.add_argument("--group-size", type=int, default=GROUP_SIZE)
    ap.add_argument("--min-hj-diff", type=int, default=MIN_HJ_DIFF)
    ap.add_argument("--max-per-lex", type=int, default=DEFAULT_MAX_PER_LEX, help="單一詞目最多可出現幾題（預設 2）")
    args = ap.parse_args()
    main(args.input, args.out, args.only_small, args.limit, args.group_size, args.min_hj_diff, args.max_per_lex)