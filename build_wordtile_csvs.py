# -*- coding: utf-8 -*-
"""
build_wordtile_csvs.py
從 kautian.ods 直接建立「WordTiles」題庫（句子→客語標音重組）。
- 讀兩張表：詞目（索引/分類/單詞音檔）、例句（例句客語標音/漢字/華語/音檔）
- 自動對齊客語標音與台文漢字、使用 Jieba 斷詞華語句
- 🎯 生成 3 語言干擾項：客語標音 (choices_json), 漢字 (hanji_choices_json), 華語 (chinese_choices_json)
- 排除 hanji_sentence 內含拉丁／客語標音字母的題目。
- 排除漢字數超過 20 字的題目（只計 CJK，標點與空白不算）。
"""

import re
import os
import json
import hashlib
import math
import random
import unicodedata
from collections import defaultdict, Counter
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd
import jieba

try:
    from tqdm import tqdm
    HAS_TQDM = True
except Exception:
    HAS_TQDM = False

# ================== 分類地圖 ==================
from hakka_common import load_category_map, default_lesson_map
CATEGORY_MAP = load_category_map()
SMALL2BIG: Dict[str, str] = {s: big for big, arr in CATEGORY_MAP.items() for s in arr}
_EMPTY_TOKENS = {"", "none", "None", "NULL", "null"}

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


# ================== utils ==================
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

def han_char_count(s: str) -> int:
    """只計 CJK 漢字；標點、空白、數字與客語標音不計。"""
    return len(_CJK_RE.findall(safe_str(s)))


def contains_latin_script(s: str) -> bool:
    """
    偵測漢字欄位內的拉丁文字。

    會抓 ASCII、聲調拉丁字母、全形拉丁字母與上標拉丁字母。
    """
    for ch in unicodedata.normalize("NFC", safe_str(s)):
        if "LATIN" in unicodedata.name(ch, ""):
            return True
    return False


def normalize_hakka(s: str) -> str:
    s = safe_str(s)
    x = unicodedata.normalize("NFC", s)
    x = x.replace("’", "'").replace("`", "'").replace("–", "-").replace("—","-")
    x = re.sub(r"\s+", " ", x.strip())
    return x

def strip_diacritics(s: str) -> str:
    s = normalize_hakka(s)
    nfkd = unicodedata.normalize("NFKD", s)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch)).lower()

def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)

def fuzzy_find_column(df: pd.DataFrame, keywords: List[str]) -> Optional[str]:
    cols = [safe_str(c) for c in df.columns]
    for kw in keywords:
        for c in cols:
            if c == kw:
                return c
    for kw in keywords:
        for c in cols:
            if kw in c:
                return c
    return None

def split_smallcats(s: str) -> List[str]:
    s = safe_str(s)
    if not s:
        return []
    parts = [p.strip() for p in s.split(",")]
    out, seen = [], set()
    for p in parts:
        if not p or p in _EMPTY_TOKENS:
            continue
        if p not in seen:
            seen.add(p)
            out.append(p)
    return out

def token_split_hakka_sentence(hakka_sentence: str) -> List[str]:
    s = normalize_hakka(hakka_sentence)
    if not s:
        return []
    return s.split()

def align_tokens_to_hanji(tokens: List[str], hanji_sentence: str) -> List[str]:
    """客語標音與漢字對齊器：透過計算客語標音的音節數量，精準切分連續的台文漢字句"""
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

def stable_wordtile_source_key(
    lex_id: str,
    sense_id: str,
    hanji: str,
    hakka: str,
    sentence_audio: str,
    small_category: str,
) -> str:
    parts = [
        safe_str(lex_id),
        safe_str(sense_id),
        unicodedata.normalize("NFC", safe_str(hanji)),
        normalize_hakka(hakka),
        Path(safe_str(sentence_audio)).stem.lower(),
        safe_str(small_category),
    ]
    return "|".join(parts)


def stable_wordtile_ids(
    lex_id: str,
    sense_id: str,
    hanji: str,
    hakka: str,
    sentence_audio: str,
    small_category: str,
) -> tuple[str, str]:
    source_key = stable_wordtile_source_key(
        lex_id,
        sense_id,
        hanji,
        hakka,
        sentence_audio,
        small_category,
    )
    digest = hashlib.sha1(source_key.encode("utf-8")).hexdigest()[:24]
    return f"wordtile_{digest}", f"wordtile_ex_{digest}"


# =============== 讀 ODS：詞目 / 例句 ===============
def read_lex_sheet(path: str) -> pd.DataFrame:
    lex = pd.read_excel(path, sheet_name="詞目", engine="odf", keep_default_na=False)
    need = ["詞目id","漢字","羅馬字","羅馬字音檔檔名","分類"]
    colmap = {}
    for want in need:
        c = fuzzy_find_column(lex, [want])
        if c:
            colmap[want] = c
    missing = [w for w in need if w not in colmap]
    if missing:
        raise ValueError(f"詞目表缺欄位：{missing}；實際欄位：{list(lex.columns)}")

    out = lex.rename(columns={
        colmap["詞目id"]: "lex_id",
        colmap["漢字"]: "hanji",
        colmap["羅馬字"]: "hakka",
        colmap["羅馬字音檔檔名"]: "lex_audio",
        colmap["分類"]: "categories",
    }).copy()

    for c in ["lex_id","hanji","hakka","lex_audio","categories"]:
        out[c] = out[c].map(safe_str)

    out["hakka"] = out["hakka"].map(normalize_hakka)
    out["hakka_len"] = out["hakka"].map(lambda s: len(safe_str(s)))
    return out

def read_example_sheet(path: str) -> pd.DataFrame:
    xls = pd.ExcelFile(path, engine="odf")
    target_name = None
    for name in xls.sheet_names:
        if name in ("例句", "例句集", "句庫", "example", "examples"):
            target_name = name; break
    if target_name is None:
        for name in xls.sheet_names:
            if "句" in name or "example" in name.lower():
                target_name = name; break
    if target_name is None:
        raise RuntimeError("找不到例句工作表（例句/句庫）。")

    df = pd.read_excel(path, sheet_name=target_name, engine="odf", keep_default_na=False)

    c_hakka = fuzzy_find_column(df, ["例句客語標音","例句羅馬字","客語標音例句","羅馬字例句","句客語標音","客語標音句","羅馬字"])
    c_hanji = fuzzy_find_column(df, ["例句漢字","漢字例句","句漢字","漢字句","例句","漢字"])
    c_chinese = fuzzy_find_column(df, ["華語", "華語例句", "例句華語", "華語翻譯"])
    c_audio = fuzzy_find_column(df, ["例句音檔","音檔","句音檔","例句羅馬字音檔檔名","羅馬字音檔檔名","音檔檔名"])
    c_lexid = fuzzy_find_column(df, ["詞目id","lex_id","詞目ID","詞目Id"])
    c_senseid = fuzzy_find_column(df, ["義項id","義項ID","sense_id"])
    c_cats  = fuzzy_find_column(df, ["分類","小分類","category","categories"])

    if not c_hakka or not c_hanji:
        raise ValueError(f"例句表缺欄位（客語標音/漢字）。實際欄位：{list(df.columns)}")

    out = pd.DataFrame({
        "hanji_sentence": df[c_hanji].map(safe_str),
        "hakka_sentence": df[c_hakka].map(normalize_hakka),
        "chinese_sentence": df[c_chinese].map(safe_str) if c_chinese else "",
        "sentence_audio": df[c_audio].map(safe_str) if c_audio else "",
        "lex_id": df[c_lexid].map(safe_str) if c_lexid else "",
        "sense_id": df[c_senseid].map(safe_str) if c_senseid else "",
        "categories": df[c_cats].map(safe_str) if c_cats else "",
    })
    out = out[(out["hakka_sentence"] != "") & (out["hanji_sentence"] != "")]
    return out

# =============== 階層與索引 ===============
def build_hierarchy_maps(category_map: dict):
    large_names = list(category_map.keys())
    large_to_id = {name: i+1 for i, name in enumerate(large_names)}
    id_to_large = {i+1: name for i, name in enumerate(large_names)}
    small_to_id, id_to_small, small_to_large_name = {}, {}, {}
    cur = 0
    for L in large_names:
        for s in category_map[L]:
            if s not in small_to_id:
                cur += 1
                small_to_id[s] = cur
                id_to_small[cur] = s
                small_to_large_name[s] = L
    if "未分類" not in large_to_id:
        large_to_id["未分類"] = len(large_to_id) + 1
        id_to_large[large_to_id["未分類"]] = "未分類"
    if "未分類" not in small_to_id:
        sid = len(small_to_id) + 1
        small_to_id["未分類"] = sid
        id_to_small[sid] = "未分類"
        small_to_large_name["未分類"] = "未分類"

    small_id_to_large_id = { small_to_id[s]: large_to_id[ small_to_large_name[s] ] for s in small_to_id }
    return {
        "large_to_id": large_to_id, "id_to_large": id_to_large,
        "small_to_id": small_to_id, "id_to_small": id_to_small,
        "small_to_large_name": small_to_large_name, "small_id_to_large_id": small_id_to_large_id,
    }

def sequence_similarity(a: str, b: str) -> float:
    from difflib import SequenceMatcher
    return SequenceMatcher(None, a, b).ratio()

def build_lex_indices(lex_df: pd.DataFrame, hier):
    small_to_id = hier["small_to_id"]
    large_to_id = hier["large_to_id"]
    small_to_large_name = hier["small_to_large_name"]

    token_to_small_gids = defaultdict(set)
    token_to_large_gids = defaultdict(set)
    bucket_by_small = defaultdict(list)
    bucket_by_large = defaultdict(list)
    bucket_all      = defaultdict(list)
    
    exact_lex_records: Dict[str, dict] = {}
    tokens_by_small = defaultdict(list)
    all_tokens_list = []

    for _, row in lex_df.iterrows():
        lid = safe_str(row["lex_id"])
        hj  = safe_str(row["hanji"])
        tl  = safe_str(row["hakka"])
        la  = safe_str(row["lex_audio"])
        cats = split_smallcats(row.get("categories",""))
        if not cats: cats = ["未分類"]
        toks = tl.split() if tl else []
        if not toks:
            continue
            
        # 建立精準單字字典
        if len(toks) == 1:
            clean_tl = strip_diacritics(tl).strip(".,?!:;\"'-")
            if clean_tl and clean_tl not in exact_lex_records:
                exact_lex_records[clean_tl] = {"lex_id": lid, "hanji": hj, "lex_audio": la}

        small_ids, large_ids = set(), set()
        for cname in cats:
            sname = cname if cname in small_to_id else "未分類"
            sid = small_to_id[sname]
            lid_ = large_to_id[ small_to_large_name[sname] ]
            small_ids.add(sid); large_ids.add(lid_)

        for t in toks:
            t_norm = strip_diacritics(t)
            if not t_norm:
                continue
                
            for sid in small_ids:
                tokens_by_small[sid].append(t)
            all_tokens_list.append(t)

            key_lead = t_norm[:1]
            key_len  = len(t_norm)
            for sid in small_ids:
                bucket_by_small[(key_lead, key_len, sid)].append((t, t_norm))
                token_to_small_gids[t].add(sid)
            for lid__ in large_ids:
                bucket_by_large[(key_lead, key_len, lid__)].append((t, t_norm))
                token_to_large_gids[t].add(lid__)
            bucket_all[(key_lead, key_len)].append((t, t_norm))

    return {
        "token_to_small_gids": token_to_small_gids,
        "token_to_large_gids": token_to_large_gids,
        "bucket_by_small": bucket_by_small,
        "bucket_by_large": bucket_by_large,
        "bucket_all": bucket_all,
        "exact_lex_records": exact_lex_records,
        "tokens_by_small": tokens_by_small,
        "all_tokens_list": all_tokens_list,
    }

def candidate_pool(base: str, prefer_small_gids, prefer_large_gids, indices, widen: int):
    L = len(base); out = []
    for gid in (prefer_small_gids or []):
        for Lk in range(max(1, L - widen), L + widen + 1):
            out.extend(indices["bucket_by_small"].get((base[:1], Lk, gid), []))
    for gid in (prefer_large_gids or []):
        for Lk in range(max(1, L - widen), L + widen + 1):
            out.extend(indices["bucket_by_large"].get((base[:1], Lk, gid), []))
    for Lk in range(max(1, L - widen), L + widen + 1):
        out.extend(indices["bucket_all"].get((base[:1], Lk), []))
    seen, uniq = set(), []
    for t, b in out:
        if t not in seen:
            uniq.append((t, b)); seen.add(t)
    return uniq

def find_similars_fuzzy(base_token: str, prefer_small_gids, prefer_large_gids, k: int, indices, threshold: float = 0.6):
    base = strip_diacritics(base_token)
    if not base:
        return []
    results, used = [], {base_token}
    for widen in (1, 2):
        cands = candidate_pool(base, prefer_small_gids, prefer_large_gids, indices, widen=widen)
        scored = []
        for cand, b in cands:
            if cand in used:
                continue
            score = sequence_similarity(base, b)
            if score >= threshold:
                scored.append((score, len(cand), cand))
        scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
        for score, _, cand in scored:
            if cand not in used:
                results.append(cand); used.add(cand)
            if len(results) >= k:
                return results
    return results[:k]

def hakka_tokens_of_lex(lex_df: pd.DataFrame) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    for _, row in lex_df.iterrows():
        lid = safe_str(row.get("lex_id",""))
        tl  = normalize_hakka(row.get("hakka",""))
        if not lid:
            continue
        toks = tl.split() if tl else []
        out[lid] = toks
    return out

# =============== 小分類輸出 ===============
def build_for_small(example_df: pd.DataFrame, lex_df: pd.DataFrame, hier, indices, 
                    global_hanji_pool: List[str], global_chinese_pool: List[str],
                    big: str, small: str, out_root: Path, mins: int, want: int, 
                    threshold: float, limit_per_small: Optional[int] = None, 
                    lex_tokens_by_id: Optional[Dict[str, List[str]]] = None, choices_mode: str = "multiset") -> int:
    
    in_small = example_df[example_df["categories"].map(lambda s: small in split_smallcats(s))].copy()
    if in_small.empty:
        return 0

    in_small["tokens"] = in_small["hakka_sentence"].map(token_split_hakka_sentence)
    in_small = in_small[in_small["tokens"].map(len) >= max(1, mins)]
    if in_small.empty:
        return 0

    small_gid = hier["small_to_id"].get(small, hier["small_to_id"]["未分類"])
    large_gid = hier["small_id_to_large_id"].get(small_gid, hier["large_to_id"]["未分類"])

    rows = []
    it = in_small.to_dict(orient="records")
    if limit_per_small:
        it = it[:limit_per_small]
    iterator = tqdm(it, desc=f"{big}/{small}", ncols=100) if HAS_TQDM else it

    for rec in iterator:
        hj_sent = rec["hanji_sentence"]
        ch_sent = safe_str(rec.get("chinese_sentence", ""))
        tl_sent = rec["hakka_sentence"]
        sent_audio = rec.get("sentence_audio","") or ""
        cur_lex_id = safe_str(rec.get("lex_id",""))
        cur_sense_id = safe_str(rec.get("sense_id", ""))
        tokens: List[str] = rec["tokens"]
        
        target_lex_tokens = lex_tokens_by_id.get(cur_lex_id, []) if lex_tokens_by_id and cur_lex_id else []

        # ====================================================
        # 1. 生成 客語標音 (Hakka) 干擾項與選項
        # ====================================================
        distractor_uniq = []
        seen_d = set(tokens)

        def try_add_distractors(candidates, limit):
            added = 0
            for d in candidates:
                if added >= limit: break
                if d not in seen_d:
                    seen_d.add(d)
                    distractor_uniq.append(d)
                    added += 1

        # 模糊相似
        bases = target_lex_tokens if target_lex_tokens else [t for t in tokens if len(t) >= 2]
        if not bases: bases = tokens
        fuzzy_cands = []
        for base_tok in bases[:2]:
            sims = find_similars_fuzzy(
                base_tok, prefer_small_gids=[small_gid], prefer_large_gids=[large_gid],
                k=5, indices=indices, threshold=threshold
            )
            fuzzy_cands.extend(sims)
        random.shuffle(fuzzy_cands)
        try_add_distractors(fuzzy_cands, max(1, want // 2))

        # 同小分類
        same_cat_cands = list(indices["tokens_by_small"].get(small_gid, []))
        random.shuffle(same_cat_cands)
        try_add_distractors(same_cat_cands, max(1, want // 3))

        # 隨機補滿
        all_cands = indices["all_tokens_list"]
        random_cands = random.sample(all_cands, min(20, len(all_cands))) if all_cands else []
        try_add_distractors(random_cands, want)

        final_distractors = distractor_uniq[:want]

        # 組合 Hakka Choices
        if choices_mode == "set":
            choices_set = set(tokens)
            for d in final_distractors:
                choices_set.add(d)
            hakka_choices = list(choices_set)
        else:
            hakka_choices = list(tokens)
            hakka_choices.extend(final_distractors)
        random.shuffle(hakka_choices)

        # ====================================================
        # 2. 生成 台文漢字 (Hanji) 干擾項與選項
        # ====================================================
        token_hanjis: List[str] = align_tokens_to_hanji(tokens, hj_sent)
        
        hanji_distractors = []
        seen_h = set(token_hanjis)
        
        # 優先從客語標音干擾項翻譯過來，確保語意同步
        for dt in final_distractors:
            clean_dt = strip_diacritics(dt).strip(".,?!:;\"'-")
            rec_match = indices["exact_lex_records"].get(clean_dt)
            if rec_match and rec_match.get("hanji"):
                h_val = rec_match["hanji"]
                if h_val not in seen_h:
                    hanji_distractors.append(h_val)
                    seen_h.add(h_val)
        
        # 不夠的話從全域漢字池補滿
        if len(hanji_distractors) < want and global_hanji_pool:
            needed = want - len(hanji_distractors)
            pool_h = [x for x in global_hanji_pool if x not in seen_h]
            random.shuffle(pool_h)
            for h_val in pool_h[:needed]:
                hanji_distractors.append(h_val)
                seen_h.add(h_val)

        if choices_mode == "set":
            h_set = set(token_hanjis)
            for d in hanji_distractors:
                h_set.add(d)
            hanji_choices = list(h_set)
        else:
            hanji_choices = list(token_hanjis)
            hanji_choices.extend(hanji_distractors)
        random.shuffle(hanji_choices)

        # ====================================================
        # 3. 生成 華語 (Chinese) 干擾項與選項
        # ====================================================
        chinese_tokens = list(jieba.cut(ch_sent)) if ch_sent else []
        
        chinese_distractors = []
        seen_c = set(chinese_tokens)
        
        # 從全域華語詞庫池隨機抽取
        if global_chinese_pool:
            pool_c = [x for x in global_chinese_pool if x not in seen_c]
            random.shuffle(pool_c)
            for c_val in pool_c[:want]:
                chinese_distractors.append(c_val)
                seen_c.add(c_val)
                
        if choices_mode == "set":
            c_set = set(chinese_tokens)
            for d in chinese_distractors:
                c_set.add(d)
            chinese_choices = list(c_set)
        else:
            chinese_choices = list(chinese_tokens)
            chinese_choices.extend(chinese_distractors)
        random.shuffle(chinese_choices)

        # ====================================================
        # 音檔與字典 ID 對齊 (依附在正解 token 上)
        # ====================================================
        token_audios: List[str] = []
        token_lexids: List[str]  = []
        for t in tokens:
            clean_t = strip_diacritics(t).strip(".,?!:;\"'-")
            match_rec = indices["exact_lex_records"].get(clean_t)
            if match_rec:
                token_audios.append(match_rec.get("lex_audio",""))
                token_lexids.append(match_rec.get("lex_id",""))
            else:
                token_audios.append("")
                token_lexids.append("")

        import_key, source_example_id = stable_wordtile_ids(
            cur_lex_id,
            cur_sense_id,
            hj_sent,
            tl_sent,
            sent_audio,
            small,
        )

        rows.append({
            "schema_version": "2",
            "import_key": import_key,
            "question_type": "wordtile_example",
            "source_example_id": source_example_id,
            "status": "active",
            "hanji_sentence": hj_sent,
            "chinese_sentence": ch_sent,
            "hakka_sentence": tl_sent,
            "sentence_audio": sent_audio,
            "target_lex_id": cur_lex_id,
            "target_sense_id": cur_sense_id,
            "target_tokens": json.dumps(tokens, ensure_ascii=False),
            "choices_json": json.dumps(hakka_choices, ensure_ascii=False),             # 客語標音選項
            "hanji_choices_json": json.dumps(hanji_choices, ensure_ascii=False),       # 漢字選項
            "chinese_choices_json": json.dumps(chinese_choices, ensure_ascii=False),   # 華語選項
            "token_audio": json.dumps(token_audios, ensure_ascii=False),
            "token_hanji": json.dumps(token_hanjis, ensure_ascii=False),               # 台文對齊正解
            "chinese_tokens": json.dumps(chinese_tokens, ensure_ascii=False),          # 華語斷詞正解
            "big_category": big,
            "small_category": small,
            "token_lex_ids": json.dumps(token_lexids, ensure_ascii=False),
        })

    out_dir = out_root / big
    ensure_dir(out_dir)
    out_path = out_dir / f"{small}.csv"
    if rows:
        df = pd.DataFrame(rows, columns=[
            "schema_version", "import_key", "question_type",
            "source_example_id", "status",
            "hanji_sentence", "chinese_sentence", "hakka_sentence", "sentence_audio",
            "target_lex_id", "target_sense_id", "target_tokens", 
            "choices_json", "hanji_choices_json", "chinese_choices_json", 
            "token_audio", "token_hanji", "chinese_tokens", 
            "big_category", "small_category", "token_lex_ids"
        ])
        df.to_csv(out_path, index=False, encoding="utf-8-sig")
        return len(df)
    return 0

# =============== main ===============
def main(
    input_ods: str,
    out_root: str,
    mins: int,
    want: int,
    threshold: float,
    limit_per_small: Optional[int] = None,
    choices_mode: str = "multiset",
    target_small: Optional[str] = None,
    max_hanji: int = 20,
):
    print(f"==> 讀取 ODS：{input_ods}")
    lex_df = read_lex_sheet(input_ods)
    example_df = read_example_sheet(input_ods)

    if "categories" in example_df.columns:
        ex = example_df.merge(lex_df[["lex_id","categories"]], on="lex_id", how="left", suffixes=("","_lex"))
        ex["categories"] = ex.apply(
            lambda r: r["categories"] if safe_str(r["categories"]) else safe_str(r.get("categories_lex","")), axis=1
        )
        example_df = ex.drop(columns=[c for c in ex.columns if c.endswith("_lex")])
    else:
        example_df = example_df.merge(lex_df[["lex_id","categories"]], on="lex_id", how="left")
        example_df["categories"] = example_df["categories"].map(safe_str)

    out_root_path = Path(out_root)
    ensure_dir(out_root_path)

    # ======================================================
    # 題目安全過濾
    # ======================================================
    filter_rows = []
    keep_mask = []

    for _, rec in example_df.iterrows():
        hanji = safe_str(rec.get("hanji_sentence", ""))
        cjk_count = han_char_count(hanji)
        reasons = []

        if contains_latin_script(hanji):
            reasons.append("HANJI_CONTAINS_LATIN_OR_HAKKA")

        if max_hanji > 0 and cjk_count > max_hanji:
            reasons.append(f"HANJI_OVER_{max_hanji}")

        if cjk_count <= 0:
            reasons.append("HANJI_HAS_NO_CJK")

        keep = not reasons
        keep_mask.append(keep)

        if reasons:
            filter_rows.append({
                "filter_reason": "|".join(reasons),
                "hanji_char_count": cjk_count,
                "hanji_sentence": hanji,
                "hakka_sentence": safe_str(rec.get("hakka_sentence", "")),
                "chinese_sentence": safe_str(rec.get("chinese_sentence", "")),
                "sentence_audio": safe_str(rec.get("sentence_audio", "")),
                "lex_id": safe_str(rec.get("lex_id", "")),
                "sense_id": safe_str(rec.get("sense_id", "")),
                "categories": safe_str(rec.get("categories", "")),
            })

    before_filter_count = len(example_df)
    example_df = example_df.loc[keep_mask].copy()

    print(
        f"==> 題目過濾：{before_filter_count} -> {len(example_df)}；"
        f"略過 {len(filter_rows)} 題"
    )

    if filter_rows:
        report_path = out_root_path / "_filtered_wordtile_questions.csv"
        pd.DataFrame(filter_rows).to_csv(
            report_path,
            index=False,
            encoding="utf-8-sig",
        )
        print(f"==> 過濾報告：{report_path}")

    hier = build_hierarchy_maps(CATEGORY_MAP)
    indices = build_lex_indices(lex_df, hier)
    lex_tokens_by_id = hakka_tokens_of_lex(lex_df)

    # ==========================================
    # 建立全域漢字池與華語池 (供擴充干擾項使用)
    # ==========================================
    print("==> 正在建立漢字與華語干擾池...")
    global_hanji_pool = list(set([safe_str(h) for h in lex_df["hanji"] if safe_str(h)]))
    
    chinese_corpus = set()
    for ch_sent in example_df["chinese_sentence"]:
        ch_str = safe_str(ch_sent)
        if ch_str:
            for tk in jieba.cut(ch_str):
                tk_clean = tk.strip(".,?!:;\"'()[]{}<>，。！？；：「」『』、 ")
                if tk_clean:
                    chinese_corpus.add(tk_clean)
    global_chinese_pool = list(chinese_corpus)

    total_files = 0
    total_rows  = 0

    for big, smalls in CATEGORY_MAP.items():
        for small in smalls:
            if target_small and small != target_small:
                continue

            n = build_for_small(
                example_df=example_df, lex_df=lex_df, hier=hier, indices=indices,
                global_hanji_pool=global_hanji_pool, global_chinese_pool=global_chinese_pool,
                big=big, small=small, out_root=out_root_path, mins=mins, want=want,
                threshold=threshold, limit_per_small=limit_per_small,
                lex_tokens_by_id=lex_tokens_by_id, choices_mode=choices_mode
            )
            if n > 0:
                print(f"✓ {big}/{small} → {n} 列")
                total_files += 1
                total_rows  += n

    if not target_small or target_small == "未分類":
        leftover = example_df[example_df["categories"].map(lambda s: not split_smallcats(s))].copy()
        if not leftover.empty:
            print("… 另外處理無分類例句 → 未分類/未分類")
            n2 = build_for_small(
                example_df=leftover.assign(categories="未分類"), lex_df=lex_df, hier=hier, indices=indices,
                global_hanji_pool=global_hanji_pool, global_chinese_pool=global_chinese_pool,
                big="未分類", small="未分類", out_root=out_root_path, mins=mins, want=want,
                threshold=threshold, limit_per_small=limit_per_small,
                lex_tokens_by_id=lex_tokens_by_id, choices_mode=choices_mode
            )
            if n2 > 0:
                print(f"✓ 未分類/未分類 → {n2} 列")
                total_files += 1
                total_rows  += n2

    print(f"\n==> 完成：輸出 {total_files} 個 CSV，總列數 {total_rows}")

if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=str, default="kautian.ods", help="ODS 檔路徑")
    ap.add_argument("--out", type=str, default="wordtile", help="輸出根目錄（預設 wordtile）")
    ap.add_argument("--mins", type=int, default=5, help="例句客語標音 token 最小長度")
    ap.add_argument("--want", type=int, default=4, help="每個句子額外加入的干擾項總數")
    ap.add_argument("--threshold", type=float, default=0.6, help="模糊相似門檻")
    ap.add_argument("--limit", type=int, default=None, help="每小分類最多輸出 N 筆（測試用）")
    ap.add_argument("--choices-mode", choices=["multiset","set"], default="multiset", help="multiset: 保留 target 的重複；set: 去重。")
    ap.add_argument("--small", type=str, default=None, help="只跑指定的小分類 (例如: 反應、表情)")
    ap.add_argument(
        "--max-hanji",
        type=int,
        default=20,
        help="漢字句最多 CJK 字數；預設 20，0 表示不限制",
    )
    args = ap.parse_args()
    
    random.seed(42)
    main(
        args.input,
        args.out,
        args.mins,
        args.want,
        args.threshold,
        args.limit,
        args.choices_mode,
        args.small,
        args.max_hanji,
    )