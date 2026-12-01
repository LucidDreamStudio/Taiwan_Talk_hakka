# -*- coding: utf-8 -*-
"""
build_theme_bank_csvs_v2.py

以舊版 build_theme_bank_csvs_lexid_review.py 為基礎的小幅修正版。

保留：
1. ODS -> theme_bank 分類 CSV。
2. 單字直接綁定自身 lex_id。
3. 例句使用漢字最長詞優先，並用客語標音讀法驗證。
4. 原本 CSV 主要欄位與分類目錄結構。

只修改：
1. 客語標音比對忽略大小寫（使用 Unicode casefold），但保留輸出原始大小寫。
2. 聲調仍必須一致，不再用去聲調的 loose match 自動綁定。
3. 同漢字 + 同客語標音仍有多個 lex_id 時，不再選第一筆；lex_id 留空並標記 AMBIGUOUS_MATCH。
4. 不再產生 Streamlit GUI、review CSV、override CSV、lexicon CSV、token preview CSV。
5. 每列追加 lookup_status / token_statuses / token_candidates_json，供之後 uploader 寫入後台。
6. 可用 --include-big / --include-small 只產生指定分類；lesson 選擇應由 uploader 處理。
7. 額外輸出未匹配、客語標音不符、歧義與歧義候選展開報告，不修改正式 CSV 的用途。
"""

from __future__ import annotations

import argparse
import json
import math
import os
import random
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, List, Optional, Tuple, Any

import pandas as pd

try:
    from tqdm import tqdm
    HAS_TQDM = True
except Exception:
    HAS_TQDM = False

# ========== 可調整參數 ==========
INPUT_ODS = "kautian_0331.ods"
SHEET_LEX = "詞目"
SHEET_EX = "例句"
SHEET_MEAN = "義項"
OUT_ROOT = "theme_bank"
REPORT_DIR_NAME = "_reports"

PROBLEM_STATUS_REASON_ZH = {
    "UNMATCHED": "沒有找到可同時符合漢字與客語標音的詞目",
    "HAKKA_MISMATCH": "找到相同漢字詞目，但目前客語標音讀法不符合",
    "HAKKA_MISMATCH_LONG": "找到相同多字漢字詞目，但目前客語標音讀法不符合",
    "AMBIGUOUS_MATCH": "相同漢字與相同客語標音仍對應多個不同 lex_id，依規則不自動選擇",
    "SUFFIX_SKIP": "客語標音附著語尾沒有可由漢字與客語標音共同確認的詞目，因此不綁定",
}

UNMATCHED_REPORT_STATUSES = {
    "UNMATCHED",
    "HAKKA_MISMATCH",
    "HAKKA_MISMATCH_LONG",
    "SUFFIX_SKIP",
}
AMBIGUOUS_REPORT_STATUSES = {"AMBIGUOUS_MATCH"}

# 單字多讀法是否在 target_tokens 裡全部放出來。
# True: target_tokens = [讀法1, 讀法2]，都綁同一 lex_id
# False: target_tokens = [原始羅馬字整串]
WORD_EXPAND_VARIANTS = True

# 是否把已經成功但有特殊處理的 token 也丟進審核。
# 一般建議 False，避免審核檔爆量。

# 排除不拿來做主題題庫 / 即時釋義匹配的詞目類型
EXCLUDED_LEX_TYPES = {"附錄", "單字不成詞者"}

# 不再使用純客語標音預設綁定，也不再以人工寫死規則自動選 lex_id。
# 每個可查 token 都必須由相同漢字 + 相同客語標音讀法配對成功。
DEFAULT_HAKKA_LEX_BINDINGS: Dict[str, str] = {}

# 例句找不到詞時，fallback token 以客語標音 token 為單位輸出，lex_id 空白。
# 這可以讓畫面仍顯示完整羅馬字，但不能點查。
# =================================

from hakka_common import load_category_map, default_lesson_map
CATEGORY_MAP = load_category_map()
SMALL2BIG = {s: big for big, arr in CATEGORY_MAP.items() for s in arr}

PUNCT_CHARS = set(".,?!:;\"'()[]{}<>，。！？；：「」『』、／/\n\t\r 　")
HAKKA_SENT_PUNCT_RE = re.compile(r"^[\s,\.\?!:;，。！？、：；「」『』“”‘’\(\)\[\]{}]+|[\s,\.\?!:;，。！？、：；「」『』“”‘’\(\)\[\]{}]+$")


def safe_str(x: Any) -> str:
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
    x = x.replace("’", "'").replace("`", "'").replace("–", "-").replace("—", "-").replace("／", "/")
    return re.sub(r"\s+", " ", x.strip())


def strip_bracket_notes(s: str) -> str:
    x = safe_str(s)
    x = re.sub(r"【[^】]*】", "", x)
    x = re.sub(r"\[[^\]]*\]", "", x)
    x = re.sub(r"\([^\)]*\)", "", x)
    return " ".join(x.split()).strip()


def clean_hanji(s: str) -> str:
    x = strip_bracket_notes(s)
    # 只移除標點與空白，不移除漢字本身。
    return "".join(ch for ch in x if ch not in PUNCT_CHARS and unicodedata.category(ch)[0] not in ("P", "Z"))


def clean_hakka_for_match(s: str) -> str:
    x = normalize_hakka(strip_bracket_notes(s)).casefold()
    x = HAKKA_SENT_PUNCT_RE.sub("", x)
    # 保留 hyphen、apostrophe、聲調符號、數字；去掉句讀。
    for p in ".,?!:;\"()[]{}<>，。！？；：「」『』、":
        x = x.replace(p, "")
    x = re.sub(r"\s+", " ", x).strip()
    return x




def clean_hakka_flexible_for_match(s: str) -> str:
    """
    比對用的客語標音清洗：
    1. 先用原本 clean_hakka_for_match。
    2. 修正 GUI 曾看到的 tshù---lí 這種意外三連字號成 tshù--lí。
    3. 詞首 -- 視為附著符號，允許 --khì 對 khì、--tsi̍t-kuá 對 tsi̍t-kuá。
       但詞中 -- 保留，例如 tshù--lí 仍然是 tshù--lí。
    """
    x = clean_hakka_for_match(s)
    while "---" in x:
        x = x.replace("---", "--")
    # 移除每個空白 token 開頭的 --，但不動詞中 --。
    x = re.sub(r"(^|\s)--(?=\S)", r"\1", x)
    # 詞目和例句有時一邊用空白、一邊用連字號表示同一組音節；比對時統一。
    x = re.sub(r"\s+", "-", x)
    return x.strip()



def exact_hakka_key(s: str) -> str:
    """保留 -- 的精準 key，用來區分 ê / --ê。"""
    x = clean_hakka_for_match(s)
    while "---" in x:
        x = x.replace("---", "--")
    return re.sub(r"\s+", " ", x).strip()

def hakka_tokens(s: str) -> List[str]:
    x = normalize_hakka(s)
    if not x:
        return []
    out = []
    for raw in x.split():
        t = HAKKA_SENT_PUNCT_RE.sub("", raw)
        if t:
            out.append(t)
    return out


def hakka_syllables_of_token(token: str) -> List[str]:
    """
    把一個客語標音空白 token 切成音節。

    hiann-tī-á      -> [hiann, tī, á]
    tsia̍h-pá--ah  -> [tsia̍h, pá, --ah]
    --ah            -> [--ah]

    重點：--ah 這類雙連字號語尾不能被切成 ah，否則會失去詞目 --ah 的 lex_id。
    """
    token = HAKKA_SENT_PUNCT_RE.sub("", normalize_hakka(token))
    if not token:
        return []

    # 單獨語尾：--ah、--e...
    # 但 --tsi̍t-kuá 這種「詞首附著」其實有多個音節，不能整串當 1 音節，
    # 否則會只吃 tsi̍t，造成後面全部錯位。
    if token.startswith("--"):
        body = token[2:]
        if "-" in body:
            return [x for x in body.split("-") if x]
        return [token]

    base, suffix = strip_token_suffix(token)
    syls = [x for x in base.split("-") if x]
    if suffix:
        syls.append(suffix)
    return syls


def hakka_syllable_count(s: str) -> int:
    return sum(len(hakka_syllables_of_token(t)) for t in hakka_tokens(s))


@dataclass
class HakkaUnit:
    syllable: str
    word_index: int
    syllable_index: int


class HakkaSeq:
    """
    用「音節」當 cursor，不用空白 token 當 cursor。
    這樣 hiann-tī-á 會被視為 3 個音節，才不會把「兄」吃掉整個 hiann-tī-á。
    """
    def __init__(self, hakka: str):
        self.words = hakka_tokens(hakka)
        self.units: List[HakkaUnit] = []
        for wi, word in enumerate(self.words):
            syls = hakka_syllables_of_token(word)
            for si, syl in enumerate(syls):
                self.units.append(HakkaUnit(syl, wi, si))

    def __len__(self) -> int:
        return len(self.units)

    def slice_display(self, pos: int, n: int) -> str:
        picked = self.units[pos:pos + n]
        if not picked:
            return ""

        def join_syllables(syls: List[str]) -> str:
            # 重要：--lí 這種附著成分不能用 "-" join，否則會變 tshù---lí。
            out = ""
            for syl in syls:
                if not out:
                    out = syl
                elif syl.startswith("--"):
                    out += syl
                else:
                    out += "-" + syl
            return out

        parts: List[str] = []
        current_word_index = picked[0].word_index
        current_syls: List[str] = []

        for u in picked:
            if u.word_index != current_word_index:
                parts.append(join_syllables(current_syls))
                current_syls = [u.syllable]
                current_word_index = u.word_index
            else:
                current_syls.append(u.syllable)

        if current_syls:
            parts.append(join_syllables(current_syls))

        return " ".join(parts)


def strip_token_suffix(token: str) -> Tuple[str, str]:
    """tsia̍h-pá--ah -> (tsia̍h-pá, --ah)"""
    token = normalize_hakka(token)
    m = re.match(r"^(.+?)(--[^\s\-]+)$", token)
    if m:
        return m.group(1), m.group(2)
    return token, ""


def split_hakka_variants(hakka: str) -> List[str]:
    """
    把詞目羅馬字的斜線讀法展開為完整讀法。
    例：tsi̍t gue̍h-ji̍t/tsi̍t ge̍h-li̍t
    -> [tsi̍t gue̍h-ji̍t, tsi̍t ge̍h-li̍t]

    注意：這裡把 / 視為「整個詞目的異讀」，不是要拆解詞義或拆字。
    """
    x = normalize_hakka(strip_bracket_notes(hakka)).replace("／", "/")
    if not x:
        return []
    parts = [p.strip() for p in x.split("/") if p.strip()]
    # 去重但保序
    seen = set()
    out = []
    for p in parts:
        cp = clean_hakka_for_match(p)
        if cp and cp not in seen:
            seen.add(cp)
            out.append(p)
    return out or [x]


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


def split_smallcats_logic(s: str) -> List[str]:
    s = safe_str(s)
    if not s:
        return []
    return [seg.strip() for seg in re.split(r"[,，]", s) if seg.strip()]


def assign_random_difficulty(val: Any) -> int:
    s = safe_str(val)
    if s.isdigit() and int(s) in [1, 2, 3]:
        return int(s)
    return random.choice([1, 2, 3])


def ensure_dir(p: Path):
    p.mkdir(parents=True, exist_ok=True)


@dataclass
class LexRecord:
    lex_id: str
    hanji: str
    hakka_raw: str
    hakka_variants: List[str]
    lex_audio: str
    difficulty: int
    categories: str
    sense_id: str = ""
    meaning: str = ""

    @property
    def clean_hanji(self) -> str:
        return clean_hanji(self.hanji)


@dataclass
class TokenResult:
    token_hakka: str
    token_hanji: str
    lex_id: str
    audio: str
    status: str = "OK"
    candidates: Optional[List[Dict[str, Any]]] = None
    suffix: str = ""


class LexiconMatcher:
    def __init__(self, records: List[LexRecord]):
        self.records = records
        self.by_hanji: Dict[str, List[LexRecord]] = {}
        self.by_lex_id: Dict[str, LexRecord] = {}
        self.max_hanji_len = 1

        for rec in records:
            ch = rec.clean_hanji
            if not ch:
                continue
            self.by_lex_id[rec.lex_id] = rec
            self.by_hanji.setdefault(ch, []).append(rec)
            self.max_hanji_len = max(self.max_hanji_len, len(ch))

    def candidates_for_hanji(self, hanji: str) -> List[LexRecord]:
        return self.by_hanji.get(clean_hanji(hanji), [])

    def rec_to_candidate(self, rec: LexRecord) -> Dict[str, Any]:
        return {
            "lex_id": rec.lex_id,
            "hanji": rec.hanji,
            "hakka": rec.hakka_raw,
            "variants": rec.hakka_variants,
            "audio": rec.lex_audio,
            "meaning": rec.meaning,
        }

    def default_hakka_binding(self, hakka: str) -> Optional[TokenResult]:
        """停用純客語標音綁定；必須由漢字 + 客語標音 pair 正常匹配。"""
        return None

    def variant_matches_actual_display(self, variant: str, actual_display: str) -> Tuple[bool, str, str]:
        """
        用音節 slice 後的 display 客語標音去比對詞目讀法。
        允許：
        1. 最後帶 --ah / --e 等語氣尾。
        2. 詞首附著 -- 可忽略：--khì == khì、--tsi̍t-kuá == tsi̍t-kuá。
        3. 修正意外三連字號：tshù---lí == tshù--lí。
        """
        # 1. 先用完整 actual 比對。這可以讓 ji̍p--khì 對 ji̍p-khì，
        #    不會被誤切成 ji̍p + --khì 而失敗。
        v_exact = exact_hakka_key(variant)
        a_exact = exact_hakka_key(actual_display)
        if v_exact == a_exact:
            return True, actual_display, ""

        # 2. 格式等價比對：只允許大小寫、空白/連字號、詞首附著 -- 等格式差異。
        #    聲調符號必須一致，不能再用去聲調方式自動綁定。
        if clean_hakka_flexible_for_match(variant) == clean_hakka_flexible_for_match(actual_display):
            return True, actual_display, ""

        # 3. 最後才嘗試語尾切除：tsia̍h-pá--ah -> tsia̍h-pá + --ah。
        actual_base, suffix = strip_token_suffix(actual_display)
        v_clean = clean_hakka_flexible_for_match(variant)
        a_clean = clean_hakka_flexible_for_match(actual_base)
        if v_clean == a_clean:
            return True, actual_base, suffix
        return False, "", ""

    def match_at(
        self,
        hanji_seq: str,
        h_pos: int,
        t_seq: HakkaSeq,
        t_pos: int,
    ) -> Tuple[Optional[TokenResult], int, int]:
        """
        從 hanji_seq[h_pos]、客語標音音節 t_pos 開始做最大匹配。
        回傳 TokenResult、吃掉漢字數、吃掉客語標音「音節」數。
        """
        remaining_h = len(hanji_seq) - h_pos
        max_len = min(self.max_hanji_len, remaining_h)

        for length in range(max_len, 0, -1):
            sub_hanji = hanji_seq[h_pos:h_pos + length]
            candidates = self.candidates_for_hanji(sub_hanji)
            if not candidates:
                continue

            matched: List[Tuple[LexRecord, str, str, int]] = []

            for rec in candidates:
                for variant in rec.hakka_variants:
                    n = hakka_syllable_count(variant)
                    if n <= 0 or t_pos + n > len(t_seq):
                        continue

                    actual_display = t_seq.slice_display(t_pos, n)
                    ok, display_hakka, suffix = self.variant_matches_actual_display(
                        variant,
                        actual_display
                    )

                    if ok:
                        matched.append((rec, display_hakka, suffix, n))
                        break

            if len(matched) == 1:
                rec, display_hakka, suffix, n = matched[0]
                return TokenResult(
                    token_hakka=display_hakka,
                    token_hanji=sub_hanji,
                    lex_id=rec.lex_id,
                    audio=rec.lex_audio,
                    status="OK_SUFFIX_STRIPPED" if suffix else "OK",
                    suffix=suffix,
                ), length, n

            if len(matched) > 1:
                # 同一漢字 + 同一客語標音仍對到多個不同 lex_id：不再猜第一筆。
                # 相同 lex_id 因多讀法重複命中時先去重；若去重後只剩一筆即可使用。
                unique_by_lex: Dict[str, Tuple[LexRecord, str, str, int]] = {}
                for rec, display_hakka, suffix, n in matched:
                    unique_by_lex.setdefault(rec.lex_id, (rec, display_hakka, suffix, n))

                if len(unique_by_lex) == 1:
                    rec, display_hakka, suffix, n = next(iter(unique_by_lex.values()))
                    return TokenResult(
                        token_hakka=display_hakka,
                        token_hanji=sub_hanji,
                        lex_id=rec.lex_id,
                        audio=rec.lex_audio,
                        status="OK_SUFFIX_STRIPPED" if suffix else "OK",
                        suffix=suffix,
                    ), length, n

                rec, display_hakka, suffix, n = matched[0]
                cands = [self.rec_to_candidate(x[0]) for x in unique_by_lex.values()]
                return TokenResult(
                    token_hakka=display_hakka,
                    token_hanji=sub_hanji,
                    lex_id="",
                    audio="",
                    status="AMBIGUOUS_MATCH",
                    candidates=cands,
                    suffix=suffix,
                ), length, n

            # 有漢字候選但客語標音不匹配：絕對長詞優先，不退短詞。
            # 用候選詞目的音節數吃客語標音，避免「兄」吃掉整個 hiann-tī-á 後造成後面全部錯位。
            variant_lengths = [hakka_syllable_count(v) for rec in candidates for v in rec.hakka_variants]
            variant_lengths = [x for x in variant_lengths if x > 0]
            consume_n = max(1, min(max(variant_lengths) if variant_lengths else length, len(t_seq) - t_pos))
            actual_display = t_seq.slice_display(t_pos, consume_n)
            cands = [self.rec_to_candidate(x) for x in candidates]

            return TokenResult(
                token_hakka=actual_display,
                token_hanji=sub_hanji,
                lex_id="",
                audio="",
                status="HAKKA_MISMATCH_LONG" if length > 1 else "HAKKA_MISMATCH",
                candidates=cands,
            ), length, consume_n

        return None, 0, 0

    def fallback_unmatched(self, hanji_seq: str, h_pos: int, t_seq: HakkaSeq, t_pos: int) -> Tuple[TokenResult, int, int]:
        """
        找不到任何詞目時，輸出一個 token。
        如果客語標音剛好是預設綁定語尾，例如 --ah，直接綁定 3336。
        """
        actual = t_seq.slice_display(t_pos, 1) if t_pos < len(t_seq) else ""
        token_hanji = hanji_seq[h_pos:h_pos + 1] if h_pos < len(hanji_seq) else ""

        default_tok = self.default_hakka_binding(actual) if actual else None
        if default_tok:
            # 若原句漢字剛好有對應字，例如 矣，保留原句漢字；否則用詞目漢字。
            if token_hanji:
                default_tok.token_hanji = token_hanji
            return default_tok, 1 if token_hanji else 0, 1

        base, suffix = strip_token_suffix(actual)
        return TokenResult(
            token_hakka=base or actual,
            token_hanji=token_hanji,
            lex_id="",
            audio="",
            status="UNMATCHED",
            candidates=[],
            suffix=suffix,
        ), 1 if token_hanji else 0, 1 if actual else 0

    def segment_sentence(self, hanji: str, hakka: str) -> List[TokenResult]:
        hanji_seq = clean_hanji(hanji)
        t_seq = HakkaSeq(hakka)

        results: List[TokenResult] = []
        h_pos = 0
        t_pos = 0

        while h_pos < len(hanji_seq) or t_pos < len(t_seq):
            if h_pos < len(hanji_seq) and t_pos < len(t_seq):
                tok, h_used, t_used = self.match_at(hanji_seq, h_pos, t_seq, t_pos)
                if tok is not None and (h_used > 0 or t_used > 0):
                    results.append(tok)
                    h_pos += h_used
                    t_pos += t_used
                    if tok.suffix and tok.status == "OK_SUFFIX_STRIPPED":
                        default_suffix = self.default_hakka_binding(tok.suffix)
                        if default_suffix:
                            results.append(default_suffix)
                        else:
                            results.append(TokenResult(tok.suffix, "", "", "", status="SUFFIX_SKIP"))
                    continue

            tok, h_used, t_used = self.fallback_unmatched(hanji_seq, h_pos, t_seq, t_pos)
            if h_used == 0 and t_used == 0:
                break
            results.append(tok)
            h_pos += h_used
            t_pos += t_used

        return results


def find_meaning_sheet(input_ods: str) -> pd.DataFrame:
    try:
        return pd.read_excel(input_ods, sheet_name=SHEET_MEAN, engine="odf", keep_default_na=False)
    except Exception:
        xls = pd.ExcelFile(input_ods, engine="odf")
        for sname in xls.sheet_names:
            df_temp = pd.read_excel(input_ods, sheet_name=sname, engine="odf", keep_default_na=False)
            if fuzzy_find_column(df_temp, ["義項", "釋義", "解釋", "解說"]):
                return df_temp
        return pd.DataFrame()


def lookup_status_from_tokens(tokens: List[TokenResult]) -> str:
    """依嚴格 pair 規則彙整整筆資料狀態。"""
    if not tokens:
        return "failed"
    if any(t.status in AMBIGUOUS_REPORT_STATUSES for t in tokens):
        return "needs_review"
    lookup_count = sum(1 for t in tokens if safe_str(t.lex_id))
    if lookup_count == len(tokens):
        return "ready"
    if lookup_count > 0:
        return "partial"
    return "failed"


def write_report_csv(path: Path, rows: List[Dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if not rows:
        # 保留空檔與固定表頭的需求較難通用；至少產生可辨識的空 CSV。
        path.write_text("", encoding="utf-8-sig")
        return

    columns: List[str] = []
    for row in rows:
        for key in row.keys():
            if key not in columns:
                columns.append(key)

    pd.DataFrame(rows, columns=columns).to_csv(
        path,
        index=False,
        encoding="utf-8-sig",
    )


def collect_token_problem_reports(
    *,
    item_type: str,
    source_key: str,
    source_lex_id: str,
    source_sense_id: str,
    text_hanji: str,
    text_hakka: str,
    text_mandarin: str,
    audio_id: str,
    category_pairs: List[Tuple[str, str]],
    tokens: List[TokenResult],
    all_problem_rows: List[Dict[str, Any]],
    unmatched_rows: List[Dict[str, Any]],
    ambiguous_rows: List[Dict[str, Any]],
    ambiguous_candidate_rows: List[Dict[str, Any]],
) -> None:
    """
    只收集違反或無法滿足嚴格規則的 token：
    - 漢字與客語標音必須同時符合。
    - 大小寫忽略，但聲調保留。
    - 多字優先。
    - 相同 pair 有多個 lex_id 時不猜第一筆。
    """
    if not category_pairs:
        return

    big_categories = "、".join(dict.fromkeys(big for big, _ in category_pairs))
    small_categories = "、".join(dict.fromkeys(small for _, small in category_pairs))

    for token_index, token in enumerate(tokens):
        status = safe_str(token.status) or ("OK" if token.lex_id else "UNMATCHED")
        has_problem = (
            status in UNMATCHED_REPORT_STATUSES
            or status in AMBIGUOUS_REPORT_STATUSES
            or not safe_str(token.lex_id)
        )
        if not has_problem:
            continue

        candidates = token.candidates or []
        reason = PROBLEM_STATUS_REASON_ZH.get(
            status,
            "此 token 沒有可用 lex_id，無法提供即時釋義",
        )

        base_row: Dict[str, Any] = {
            "source_key": source_key,
            "item_type": item_type,
            "source_lex_id": source_lex_id,
            "source_sense_id": source_sense_id,
            "big_category": big_categories,
            "small_category": small_categories,
            "text_hanji": text_hanji,
            "text_hakka": text_hakka,
            "text_mandarin": text_mandarin,
            "audio_id": audio_id,
            "token_index": token_index,
            "token_hanji": token.token_hanji,
            "token_hakka": token.token_hakka,
            "current_lex_id": token.lex_id,
            "status": status,
            "reason_zh": reason,
            "rule_hanji_hakka_pair_required": True,
            "rule_case_insensitive": True,
            "rule_tone_sensitive": True,
            "rule_longest_hanji_first": True,
            "candidate_count": len(candidates),
            "candidate_lex_ids": " | ".join(
                safe_str(c.get("lex_id")) for c in candidates if safe_str(c.get("lex_id"))
            ),
            "candidate_pairs": " | ".join(
                f"{safe_str(c.get('hanji'))}｜{safe_str(c.get('hakka'))}"
                for c in candidates
            ),
            "candidates_json": json.dumps(candidates, ensure_ascii=False),
        }
        all_problem_rows.append(base_row.copy())

        if status in AMBIGUOUS_REPORT_STATUSES:
            ambiguous_rows.append(base_row.copy())

            # 使用者要求「歧異多拉一個出來」：每個候選 lex_id 各自一列，方便直接看與篩選。
            if candidates:
                for candidate_rank, candidate in enumerate(candidates, start=1):
                    expanded = base_row.copy()
                    expanded.update({
                        "candidate_rank": candidate_rank,
                        "candidate_lex_id": safe_str(candidate.get("lex_id")),
                        "candidate_hanji": safe_str(candidate.get("hanji")),
                        "candidate_hakka": safe_str(candidate.get("hakka")),
                        "candidate_variants": json.dumps(
                            candidate.get("variants") or [],
                            ensure_ascii=False,
                        ),
                        "candidate_meaning": safe_str(candidate.get("meaning")),
                        "candidate_audio": safe_str(candidate.get("audio")),
                    })
                    ambiguous_candidate_rows.append(expanded)
            else:
                expanded = base_row.copy()
                expanded.update({
                    "candidate_rank": "",
                    "candidate_lex_id": "",
                    "candidate_hanji": "",
                    "candidate_hakka": "",
                    "candidate_variants": "[]",
                    "candidate_meaning": "",
                    "candidate_audio": "",
                })
                ambiguous_candidate_rows.append(expanded)
        else:
            unmatched_rows.append(base_row.copy())


def write_problem_reports(
    *,
    report_dir: Path,
    all_problem_rows: List[Dict[str, Any]],
    unmatched_rows: List[Dict[str, Any]],
    ambiguous_rows: List[Dict[str, Any]],
    ambiguous_candidate_rows: List[Dict[str, Any]],
) -> None:
    report_dir.mkdir(parents=True, exist_ok=True)

    write_report_csv(report_dir / "all_problem_tokens.csv", all_problem_rows)
    write_report_csv(report_dir / "unmatched_tokens.csv", unmatched_rows)
    write_report_csv(report_dir / "ambiguous_tokens.csv", ambiguous_rows)
    write_report_csv(
        report_dir / "ambiguous_candidates_expanded.csv",
        ambiguous_candidate_rows,
    )

    status_counts = Counter(safe_str(r.get("status")) for r in all_problem_rows)
    category_counts = Counter(
        (safe_str(r.get("big_category")), safe_str(r.get("small_category")))
        for r in all_problem_rows
    )

    summary_rows: List[Dict[str, Any]] = [
        {"scope": "TOTAL", "key": "all_problem_tokens", "count": len(all_problem_rows)},
        {"scope": "TOTAL", "key": "unmatched_tokens", "count": len(unmatched_rows)},
        {"scope": "TOTAL", "key": "ambiguous_tokens", "count": len(ambiguous_rows)},
        {
            "scope": "TOTAL",
            "key": "ambiguous_candidate_rows",
            "count": len(ambiguous_candidate_rows),
        },
    ]
    summary_rows.extend(
        {"scope": "STATUS", "key": status, "count": count}
        for status, count in sorted(status_counts.items())
    )
    summary_rows.extend(
        {
            "scope": "CATEGORY",
            "key": f"{big}/{small}",
            "count": count,
        }
        for (big, small), count in sorted(category_counts.items())
    )

    write_report_csv(report_dir / "report_summary.csv", summary_rows)
    (report_dir / "report_summary.json").write_text(
        json.dumps(
            {
                "rules": {
                    "hanji_and_hakka_must_both_match": True,
                    "hakka_case_insensitive": True,
                    "hakka_tone_sensitive": True,
                    "longest_hanji_match_first": True,
                    "ambiguous_pair_never_auto_select_first": True,
                },
                "totals": {
                    "all_problem_tokens": len(all_problem_rows),
                    "unmatched_tokens": len(unmatched_rows),
                    "ambiguous_tokens": len(ambiguous_rows),
                    "ambiguous_candidate_rows": len(ambiguous_candidate_rows),
                },
                "status_counts": dict(sorted(status_counts.items())),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )


def main(
    input_ods: str = INPUT_ODS,
    out_root_value: str = OUT_ROOT,
    include_big: Optional[List[str]] = None,
    include_small: Optional[List[str]] = None,
    report_dir_value: Optional[str] = None,
):
    include_big_set = {safe_str(x) for x in (include_big or []) if safe_str(x)}
    include_small_set = {safe_str(x) for x in (include_small or []) if safe_str(x)}
    print(f"==> Reading ODS: {input_ods}")
    lex_df = pd.read_excel(input_ods, sheet_name=SHEET_LEX, engine="odf", keep_default_na=False)
    ex_df = pd.read_excel(input_ods, sheet_name=SHEET_EX, engine="odf", keep_default_na=False)
    mean_df = find_meaning_sheet(input_ods)

    # 欄位正規化
    lex_df = lex_df.rename(columns={
        fuzzy_find_column(lex_df, ["詞目id", "詞目ID", "lex_id"]): "lex_id",
        fuzzy_find_column(lex_df, ["漢字"]): "lex_hanji",
        fuzzy_find_column(lex_df, ["羅馬字"]): "lex_hakka",
        fuzzy_find_column(lex_df, ["羅馬字音檔檔名", "音檔檔名"]): "lex_audio",
        fuzzy_find_column(lex_df, ["分類"]): "lex_categories",
        fuzzy_find_column(lex_df, ["難度", "難度區分"]): "difficulty",
        fuzzy_find_column(lex_df, ["詞目類型", "類型"]): "lex_type",
    })

    if "difficulty" not in lex_df.columns:
        lex_df["difficulty"] = ""
    lex_df["difficulty"] = lex_df["difficulty"].apply(assign_random_difficulty)

    if "lex_type" not in lex_df.columns:
        lex_df["lex_type"] = ""

    # 先排除不適合做主題題庫與即時釋義匹配的詞目。
    # 例如：附錄、單字不成詞者。
    before_count = len(lex_df)
    lex_df["lex_type"] = lex_df["lex_type"].map(safe_str)
    lex_df = lex_df[~lex_df["lex_type"].isin(EXCLUDED_LEX_TYPES)].copy()
    print(f"==> Filtered lex types {sorted(EXCLUDED_LEX_TYPES)}: {before_count} -> {len(lex_df)}")

    if not mean_df.empty:
        mean_df = mean_df.rename(columns={
            fuzzy_find_column(mean_df, ["詞目id", "詞目ID", "lex_id"]): "lex_id",
            fuzzy_find_column(mean_df, ["義項id", "sense_id"]): "sense_id",
            fuzzy_find_column(mean_df, ["解說", "釋義", "義項", "解釋"]): "meaning",
        })
        for col in ["lex_id", "sense_id", "meaning"]:
            if col not in mean_df.columns:
                mean_df[col] = ""
        mean_df = mean_df[~mean_df["meaning"].astype(str).str.contains("參見", na=False)]
        mean_first = mean_df.drop_duplicates(subset=["lex_id"], keep="first")[["lex_id", "sense_id", "meaning"]]
    else:
        mean_first = pd.DataFrame(columns=["lex_id", "sense_id", "meaning"])

    ex_df = ex_df.rename(columns={
        fuzzy_find_column(ex_df, ["詞目id", "詞目ID", "lex_id"]): "lex_id",
        fuzzy_find_column(ex_df, ["義項id", "sense_id"]): "sense_id",
        fuzzy_find_column(ex_df, ["漢字"]): "ex_hanji",
        fuzzy_find_column(ex_df, ["羅馬字"]): "ex_hakka",
        fuzzy_find_column(ex_df, ["華語"]): "ex_mandarin",
        fuzzy_find_column(ex_df, ["音檔檔名"]): "sentence_audio_id",
    })

    for df in [lex_df, ex_df, mean_first]:
        for c in df.columns:
            df[c] = df[c].map(safe_str)

    # 合併第一個 sense_id / meaning 到詞目。
    words_merged = lex_df.merge(mean_first, on="lex_id", how="left")

    records: List[LexRecord] = []
    for _, row in words_merged.iterrows():
        lex_id = safe_str(row.get("lex_id"))
        hanji = strip_bracket_notes(row.get("lex_hanji"))
        hakka_raw = strip_bracket_notes(normalize_hakka(row.get("lex_hakka")))
        if not lex_id or not hanji or not hakka_raw:
            continue
        records.append(LexRecord(
            lex_id=lex_id,
            hanji=hanji,
            hakka_raw=hakka_raw,
            hakka_variants=split_hakka_variants(hakka_raw),
            lex_audio=safe_str(row.get("lex_audio")),
            difficulty=int(row.get("difficulty", 1) or 1),
            categories=safe_str(row.get("lex_categories")),
            sense_id=safe_str(row.get("sense_id")),
            meaning=safe_str(row.get("meaning")),
        ))

    matcher = LexiconMatcher(records)

    rows_per_small: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
    all_problem_rows: List[Dict[str, Any]] = []
    unmatched_rows: List[Dict[str, Any]] = []
    ambiguous_rows: List[Dict[str, Any]] = []
    ambiguous_candidate_rows: List[Dict[str, Any]] = []

    def selected_category_pairs(smalls: List[str]) -> List[Tuple[str, str]]:
        actual_smalls = smalls or ["未分類"]
        pairs: List[Tuple[str, str]] = []
        for small in actual_smalls:
            big = SMALL2BIG.get(small, "未分類")
            if include_big_set and big not in include_big_set:
                continue
            if include_small_set and small not in include_small_set:
                continue
            pairs.append((big, small))
        return pairs

    def append_to_categories(smalls: List[str], row_dict: Dict[str, Any]):
        for big, small in selected_category_pairs(smalls):
            row_copy = row_dict.copy()
            row_copy["big_category"] = big
            row_copy["small_category"] = small
            rows_per_small.setdefault((big, small), []).append(row_copy)

    # 單字輸出：直接綁自己的 lex_id，不斷詞。
    print("==> Processing words...")
    iterator = words_merged.to_dict(orient="records")
    if HAS_TQDM:
        iterator = tqdm(iterator)
    for rec in iterator:
        lex_id = safe_str(rec.get("lex_id"))
        t_hanji = strip_bracket_notes(safe_str(rec.get("lex_hanji")))
        t_hakka = strip_bracket_notes(normalize_hakka(rec.get("lex_hakka")))
        if not lex_id or not t_hanji or not t_hakka:
            continue

        smalls = split_smallcats_logic(rec.get("lex_categories"))
        diff_val = int(rec.get("difficulty", 1) or 1)
        audio = safe_str(rec.get("lex_audio"))
        sense_id = safe_str(rec.get("sense_id"))

        variants = split_hakka_variants(t_hakka)
        if WORD_EXPAND_VARIANTS:
            tokens = variants
            token_hanjis = [t_hanji for _ in variants]
            token_lexids = [lex_id for _ in variants]
            token_audios = [audio for _ in variants]
        else:
            tokens = [t_hakka]
            token_hanjis = [t_hanji]
            token_lexids = [lex_id]
            token_audios = [audio]

        token_objs = [TokenResult(t, h, l, a) for t, h, l, a in zip(tokens, token_hanjis, token_lexids, token_audios)]

        row_dict = {
            "item_type": "單字",
            "lex_id": lex_id,
            "sense_id": sense_id,
            "difficulty": diff_val,
            "text_hanji": t_hanji,
            "text_hakka": t_hakka,
            "text_mandarin": "",
            "audio_id": audio,
            "target_tokens": json.dumps([x.token_hakka for x in token_objs], ensure_ascii=False),
            "token_hanji": json.dumps([x.token_hanji for x in token_objs], ensure_ascii=False),
            "token_lex_ids": json.dumps([x.lex_id for x in token_objs], ensure_ascii=False),
            "token_audio": json.dumps([x.audio for x in token_objs], ensure_ascii=False),
            "lookup_status": lookup_status_from_tokens(token_objs),
            "token_statuses": json.dumps([x.status for x in token_objs], ensure_ascii=False),
            "token_candidates_json": json.dumps([x.candidates or [] for x in token_objs], ensure_ascii=False),
        }
        append_to_categories(smalls, row_dict)

    # 例句輸出：漢字最大匹配 + 客語標音驗證。
    print("==> Processing sentences...")
    ex_df = ex_df[(ex_df.get("ex_hanji", "") != "") | (ex_df.get("ex_hakka", "") != "")]
    sentences_merged = ex_df.merge(lex_df[["lex_id", "lex_categories", "difficulty"]], on="lex_id", how="left")

    iterator = list(enumerate(sentences_merged.to_dict(orient="records")))
    if HAS_TQDM:
        iterator = tqdm(iterator)
    for row_idx, rec in iterator:
        src_lex_id = safe_str(rec.get("lex_id"))
        src_sense_id = safe_str(rec.get("sense_id"))
        t_hanji = strip_bracket_notes(safe_str(rec.get("ex_hanji")))
        t_hakka = strip_bracket_notes(normalize_hakka(rec.get("ex_hakka")))
        if not t_hanji and not t_hakka:
            continue

        smalls = split_smallcats_logic(rec.get("lex_categories"))
        sentence_audio = safe_str(rec.get("sentence_audio_id"))
        token_objs = matcher.segment_sentence(t_hanji, t_hakka)

        # 例句難度：用已綁定 token 的詞目難度平均；都沒有就用原詞目難度或 2。
        diffs = []
        for tok in token_objs:
            rec_obj = matcher.by_lex_id.get(tok.lex_id)
            if rec_obj:
                diffs.append(rec_obj.difficulty)
        if diffs:
            diff_val = max(1, min(3, int(sum(diffs) / len(diffs) + 0.5)))
        else:
            diff_val = assign_random_difficulty(rec.get("difficulty", 2))

        text_mandarin = strip_bracket_notes(safe_str(rec.get("ex_mandarin")))
        row_dict = {
            "item_type": "例句",
            "lex_id": src_lex_id,
            "sense_id": src_sense_id,
            "difficulty": diff_val,
            "text_hanji": t_hanji,
            "text_hakka": t_hakka,
            "text_mandarin": text_mandarin,
            "audio_id": sentence_audio,
            "target_tokens": json.dumps([x.token_hakka for x in token_objs], ensure_ascii=False),
            "token_hanji": json.dumps([x.token_hanji for x in token_objs], ensure_ascii=False),
            "token_lex_ids": json.dumps([x.lex_id for x in token_objs], ensure_ascii=False),
            "token_audio": json.dumps([x.audio for x in token_objs], ensure_ascii=False),
            "lookup_status": lookup_status_from_tokens(token_objs),
            "token_statuses": json.dumps([x.status for x in token_objs], ensure_ascii=False),
            "token_candidates_json": json.dumps([x.candidates or [] for x in token_objs], ensure_ascii=False),
        }
        category_pairs = selected_category_pairs(smalls)
        append_to_categories(smalls, row_dict)

        collect_token_problem_reports(
            item_type="例句",
            source_key=f"sent:{src_lex_id}:{src_sense_id}:{sentence_audio or row_idx}",
            source_lex_id=src_lex_id,
            source_sense_id=src_sense_id,
            text_hanji=t_hanji,
            text_hakka=t_hakka,
            text_mandarin=text_mandarin,
            audio_id=sentence_audio,
            category_pairs=category_pairs,
            tokens=token_objs,
            all_problem_rows=all_problem_rows,
            unmatched_rows=unmatched_rows,
            ambiguous_rows=ambiguous_rows,
            ambiguous_candidate_rows=ambiguous_candidate_rows,
        )

    # 輸出正式 CSV
    out_root = Path(out_root_value)
    ensure_dir(out_root)
    print("==> Writing theme_bank CSV files...")

    for (big, small), rows in rows_per_small.items():
        out_dir = out_root / big
        ensure_dir(out_dir)
        out_path = out_dir / f"{small}.csv"
        df = pd.DataFrame(rows, columns=[
            "item_type", "lex_id", "sense_id", "difficulty",
            "text_hanji", "text_hakka", "text_mandarin", "audio_id",
            "target_tokens", "token_hanji", "token_lex_ids", "token_audio",
            "big_category", "small_category",
            "lookup_status", "token_statuses", "token_candidates_json",
        ])
        if df.empty:
            continue
        df_words = df[df["item_type"] == "單字"].drop_duplicates(subset=["lex_id", "small_category"], keep="first")
        df_sents = df[df["item_type"] == "例句"].drop_duplicates(subset=["text_hakka", "small_category"], keep="first")
        df_out = pd.concat([df_words, df_sents], ignore_index=True)
        df_out.to_csv(out_path, index=False, encoding="utf-8-sig")

    report_dir = Path(report_dir_value) if report_dir_value else out_root / REPORT_DIR_NAME
    write_problem_reports(
        report_dir=report_dir,
        all_problem_rows=all_problem_rows,
        unmatched_rows=unmatched_rows,
        ambiguous_rows=ambiguous_rows,
        ambiguous_candidate_rows=ambiguous_candidate_rows,
    )

    print(f"✅ CSV 製造完成：{out_root}/")
    print(f"✅ 問題總表：{report_dir / 'all_problem_tokens.csv'}｜{len(all_problem_rows)} 筆")
    print(f"✅ 沒抓到報告：{report_dir / 'unmatched_tokens.csv'}｜{len(unmatched_rows)} 筆")
    print(f"✅ 歧義報告：{report_dir / 'ambiguous_tokens.csv'}｜{len(ambiguous_rows)} 筆")
    print(f"✅ 歧義候選展開：{report_dir / 'ambiguous_candidates_expanded.csv'}｜{len(ambiguous_candidate_rows)} 筆")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="從 ODS 產生 theme_bank 分類 CSV（舊版小幅修正版）")
    parser.add_argument("--input-ods", default=INPUT_ODS)
    parser.add_argument("--out-root", default=OUT_ROOT)
    parser.add_argument("--include-big", nargs="*", default=[])
    parser.add_argument("--include-small", nargs="*", default=[])
    parser.add_argument("--report-dir", default=None, help="報告輸出資料夾；預設為 <out-root>/_reports")
    args = parser.parse_args()

    main(
        input_ods=args.input_ods,
        out_root_value=args.out_root,
        include_big=args.include_big,
        include_small=args.include_small,
        report_dir_value=args.report_dir,
    )
