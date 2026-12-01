# -*- coding: utf-8 -*-
"""
build_mcq_csvs_v3.py

用途
----
從 kautian.ods 的「詞目」與「例句」工作表建立 MCQ 題庫 CSV。

本版本只負責：
1. 讀取題目資料。
2. 建立正解與錯誤選項。
3. 輸出分類 CSV 與一份總表 CSV。

本版本不負責：
- 例句切字
- 即時釋義 token
- token 對齊
- token 音檔或 token lex_id

選項規則
--------
- 每題固定 N_OPTIONS 個選項，包含正解。
- 錯誤選項不得與正解或其他選項有相同漢字、羅馬字或華語釋義。
- 錯誤選項不得來自同一筆例句或同一個來源副本。
- 華語釋義錯誤選項優先從不同大分類抽取。
- 不足時才回退到同大分類、不同小分類。
- 永遠不從相同小分類抽取華語釋義錯誤選項。
- 排除與正解華語文字過度相似的選項。
- 選項亂數採用固定種子，重跑時結果穩定。

後台整合預留
------------
CSV 會輸出：
- import_key：匯入時做 upsert 的穩定鍵
- question_type：後台辨識題型
- source_example_id：追蹤原始例句
- status：預設 active

正式資料庫的永久 question_id、created_at、updated_at、deleted_at 等欄位，
應由「上傳／匯入 API」建立與維護，不應由離線 CSV 腳本反覆產生。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import time
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Set, Tuple

import pandas as pd

try:
    from tqdm import tqdm

    HAS_TQDM = True
except Exception:
    HAS_TQDM = False


# =========================================================
# 可調整參數
# =========================================================
DEFAULT_INPUT = "kautian.ods"
DEFAULT_OUT_ROOT = "mcq"
QUESTION_TYPE = "mcq_example"
SCHEMA_VERSION = "1"

N_OPTIONS = 8
MIN_HANZI_LEN = 5
RANDOM_SEED = 20260726
HEARTBEAT_EVERY = 500

# 釋義相似度門檻；越低越嚴格。
MANDARIN_SEQUENCE_THRESHOLD = 0.72
MANDARIN_BIGRAM_THRESHOLD = 0.55

# 若不足指定選項數，是否略過該題並寫入錯誤報表。
SKIP_IF_NOT_ENOUGH_OPTIONS = True

# 每個小分類輸出一份 CSV，另外輸出一份總表。
MASTER_FILENAME = "_all_mcq_questions.csv"
ERROR_FILENAME = "_build_errors.csv"


from hakka_common import load_category_map, default_lesson_map
CATEGORY_MAP = load_category_map()

SMALL2BIG: Dict[str, str] = {
    small: big for big, small_categories in CATEGORY_MAP.items() for small in small_categories
}

_EMPTY = {"", "none", "null"}
_HAN_RE = re.compile(r"[\u3400-\u4DBF\u4E00-\u9FFF\uF900-\uFAFF]")
_BRACKET_NOTE_PATTERNS = (
    re.compile(r"【[^】]*】"),
    re.compile(r"\[[^\]]*\]"),
)


# =========================================================
# 資料模型
# =========================================================
@dataclass(frozen=True)
class QuestionRecord:
    source_example_id: str
    lex_id: str
    sense_id: str
    ex_hanji: str
    ex_hakka: str
    ex_mandarin: str
    ex_audio: str
    big_category: str
    small_category: str

    @property
    def import_key(self) -> str:
        raw = "|".join(
            [
                QUESTION_TYPE,
                self.source_example_id,
                self.big_category,
                self.small_category,
            ]
        )
        return f"{QUESTION_TYPE}_{stable_hash(raw, 24)}"


# =========================================================
# 共用工具
# =========================================================
def safe_str(value: object) -> str:
    if value is None:
        return ""

    try:
        if isinstance(value, float) and math.isnan(value):
            return ""
    except Exception:
        pass

    text = str(value).strip()
    return "" if text.lower() in _EMPTY else text


def normalize_hakka(text: object) -> str:
    value = safe_str(text)
    value = unicodedata.normalize("NFC", value)
    value = (
        value.replace("’", "'")
        .replace("‘", "'")
        .replace("`", "'")
        .replace("–", "-")
        .replace("—", "-")
        .replace("−", "-")
    )
    return re.sub(r"\s+", " ", value).strip()


def strip_bracket_notes(text: object) -> str:
    value = safe_str(text)
    for pattern in _BRACKET_NOTE_PATTERNS:
        value = pattern.sub("", value)
    return re.sub(r"\s+", " ", value).strip()


def stable_hash(text: str, length: int = 20) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def ensure_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)


def han_count(text: str) -> int:
    return len(_HAN_RE.findall(text or ""))


def heartbeat(index: int, total: int, started_at: float, note: str = "") -> None:
    total = max(total, 1)
    elapsed = time.time() - started_at
    rate = (index + 1) / elapsed if elapsed > 0 else 0.0
    print(
        f"[{index + 1}/{total}] {note} elapsed={elapsed:.1f}s ~{rate:.1f} rows/s",
        flush=True,
    )


def fuzzy_find_column(df: pd.DataFrame, candidates: Sequence[str]) -> Optional[str]:
    columns = [safe_str(column) for column in df.columns]

    for wanted in candidates:
        for column in columns:
            if column == wanted:
                return column

    lowered = [column.lower() for column in columns]
    for wanted in candidates:
        wanted_lower = wanted.lower()
        for index, column_lower in enumerate(lowered):
            if wanted_lower in column_lower:
                return columns[index]

    return None


def split_small_categories(value: object) -> List[str]:
    text = safe_str(value)
    if not text:
        return []

    # Hakka module-plan v2 stores exactly one planned module name in 分類.
    # Some valid module names contain Chinese commas (e.g. 「動一動，出發！」).
    # If the full value is already a known category from profile.json, keep it
    # intact instead of treating punctuation inside the title as a separator.
    if text in SMALL2BIG:
        return [text]

    translation = str.maketrans(
        {
            " ": " ",
            "　": " ",
            "，": ",",
            "；": ";",
            "／": "/",
            "\u3000": " ",
        }
    )
    text = text.translate(translation)
    parts = re.split(r"[,;/]+", text)

    output: List[str] = []
    seen: Set[str] = set()
    for part in parts:
        category = part.strip()
        if not category or category.lower() in _EMPTY or category in seen:
            continue
        seen.add(category)
        output.append(category)

    return output


# =========================================================
# 比對與相似度
# =========================================================
def compact_text_key(text: object) -> str:
    """移除空白、標點與符號，但保留文字內容與音調。"""
    value = unicodedata.normalize("NFC", safe_str(text)).lower()
    return "".join(
        character
        for character in value
        if not unicodedata.category(character).startswith(("P", "Z", "S"))
    )


def hanji_key(text: object) -> str:
    return compact_text_key(text)


def hakka_key(text: object) -> str:
    return compact_text_key(normalize_hakka(text))


def mandarin_key(text: object) -> str:
    return compact_text_key(text)


def character_bigrams(text: str) -> Set[str]:
    if len(text) < 2:
        return {text} if text else set()
    return {text[index : index + 2] for index in range(len(text) - 1)}


def jaccard_similarity(left: Set[str], right: Set[str]) -> float:
    if not left or not right:
        return 0.0
    union = left | right
    return len(left & right) / len(union) if union else 0.0


def is_mandarin_too_similar(answer: str, candidate: str) -> bool:
    answer_key = mandarin_key(answer)
    candidate_key = mandarin_key(candidate)

    if not answer_key or not candidate_key:
        return True

    if answer_key == candidate_key:
        return True

    shorter_length = min(len(answer_key), len(candidate_key))
    if shorter_length >= 4 and (
        answer_key in candidate_key or candidate_key in answer_key
    ):
        return True

    sequence_ratio = SequenceMatcher(None, answer_key, candidate_key).ratio()
    if sequence_ratio >= MANDARIN_SEQUENCE_THRESHOLD:
        return True

    bigram_ratio = jaccard_similarity(
        character_bigrams(answer_key),
        character_bigrams(candidate_key),
    )
    return bigram_ratio >= MANDARIN_BIGRAM_THRESHOLD


def same_source(left: QuestionRecord, right: QuestionRecord) -> bool:
    if left.source_example_id and left.source_example_id == right.source_example_id:
        return True

    return (
        left.lex_id == right.lex_id
        and left.sense_id == right.sense_id
        and hanji_key(left.ex_hanji) == hanji_key(right.ex_hanji)
        and hakka_key(left.ex_hakka) == hakka_key(right.ex_hakka)
        and mandarin_key(left.ex_mandarin) == mandarin_key(right.ex_mandarin)
    )


# =========================================================
# ODS 讀取
# =========================================================
def read_lex_sheet(path: str) -> pd.DataFrame:
    df = pd.read_excel(path, sheet_name="詞目", engine="odf", keep_default_na=False)

    required_columns = {
        "lex_id": ["詞目id", "詞目ID", "lex_id"],
        "categories": ["分類", "categories"],
    }

    resolved: Dict[str, str] = {}
    for output_name, candidates in required_columns.items():
        column = fuzzy_find_column(df, candidates)
        if not column:
            raise ValueError(
                f"詞目表缺少欄位 {candidates[0]}；實際欄位：{list(df.columns)}"
            )
        resolved[output_name] = column

    output = pd.DataFrame(
        {
            "lex_id": df[resolved["lex_id"]].map(safe_str),
            "categories": df[resolved["categories"]].map(safe_str),
        }
    )

    # 同一 lex_id 若重複，保留第一筆非空分類。
    output = output[output["lex_id"] != ""].copy()
    output = output.drop_duplicates(subset=["lex_id"], keep="first")
    return output


def find_example_sheet_name(path: str) -> str:
    workbook = pd.ExcelFile(path, engine="odf")

    if "例句" in workbook.sheet_names:
        return "例句"

    for sheet_name in workbook.sheet_names:
        lowered = sheet_name.lower()
        if "例句" in sheet_name or "example" in lowered or "句" in sheet_name:
            return sheet_name

    raise RuntimeError("找不到例句工作表（例句／句庫／example）。")


def read_example_sheet(path: str) -> pd.DataFrame:
    sheet_name = find_example_sheet_name(path)
    df = pd.read_excel(path, sheet_name=sheet_name, engine="odf", keep_default_na=False)

    c_lex_id = fuzzy_find_column(df, ["詞目id", "詞目ID", "lex_id"])
    c_sense_id = fuzzy_find_column(df, ["義項id", "義項ID", "sense_id"])
    c_example_id = fuzzy_find_column(
        df,
        ["例句id", "例句ID", "example_id", "sentence_id", "句子id", "句子ID"],
    )
    c_hanji = fuzzy_find_column(df, ["漢字", "例句漢字"])
    c_hakka = fuzzy_find_column(df, ["羅馬字", "客語標音", "例句羅馬字"])
    c_mandarin = fuzzy_find_column(df, ["華語", "華語釋義", "中文"])
    c_audio = fuzzy_find_column(df, ["音檔檔名", "例句音檔", "音檔"])

    missing = []
    if not c_lex_id:
        missing.append("詞目id")
    if not c_hanji:
        missing.append("漢字")
    if not c_hakka:
        missing.append("羅馬字")
    if not c_mandarin:
        missing.append("華語")

    if missing:
        raise ValueError(
            f"例句表缺少欄位：{', '.join(missing)}；實際欄位：{list(df.columns)}"
        )

    output = pd.DataFrame(
        {
            "source_row": [index + 2 for index in range(len(df))],
            "source_example_id": (
                df[c_example_id].map(safe_str) if c_example_id else ""
            ),
            "lex_id": df[c_lex_id].map(safe_str),
            "sense_id": df[c_sense_id].map(safe_str) if c_sense_id else "",
            "ex_hanji": df[c_hanji].map(lambda value: strip_bracket_notes(value)),
            "ex_hakka": df[c_hakka].map(
                lambda value: strip_bracket_notes(normalize_hakka(value))
            ),
            "ex_mandarin": df[c_mandarin].map(
                lambda value: strip_bracket_notes(value)
            ),
            "ex_audio": df[c_audio].map(safe_str) if c_audio else "",
        }
    )

    # 若 ODS 沒有例句 id，建立可重現的 fallback id。
    # 最佳做法仍是日後在 ODS 補一個永久「例句id」欄位。
    def fill_source_example_id(row: pd.Series) -> str:
        existing = safe_str(row["source_example_id"])
        if existing:
            return existing

        raw = "|".join(
            [
                safe_str(row["lex_id"]),
                safe_str(row["sense_id"]),
                safe_str(row["ex_audio"]),
                safe_str(row["ex_hanji"]),
                normalize_hakka(row["ex_hakka"]),
                safe_str(row["ex_mandarin"]),
            ]
        )
        return f"auto_ex_{stable_hash(raw, 24)}"

    output["source_example_id"] = output.apply(fill_source_example_id, axis=1)

    output = output[
        (output["lex_id"] != "")
        & (output["ex_hanji"] != "")
        & (output["ex_hakka"] != "")
        & (output["ex_mandarin"] != "")
    ].copy()

    # 完全重複的例句只保留一筆。
    output = output.drop_duplicates(
        subset=[
            "source_example_id",
            "lex_id",
            "sense_id",
            "ex_hanji",
            "ex_hakka",
            "ex_mandarin",
        ],
        keep="first",
    )

    return output


# =========================================================
# 題目與選項建立
# =========================================================
def build_question_records(merged: pd.DataFrame) -> List[QuestionRecord]:
    records: List[QuestionRecord] = []
    seen: Set[Tuple[str, str]] = set()

    for _, row in merged.iterrows():
        small_categories = row.get("small_categories") or []
        if not small_categories:
            small_categories = ["未分類"]

        for small_category in small_categories:
            big_category = SMALL2BIG.get(small_category, "未分類")
            dedupe_key = (safe_str(row["source_example_id"]), small_category)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            records.append(
                QuestionRecord(
                    source_example_id=safe_str(row["source_example_id"]),
                    lex_id=safe_str(row["lex_id"]),
                    sense_id=safe_str(row["sense_id"]),
                    ex_hanji=safe_str(row["ex_hanji"]),
                    ex_hakka=normalize_hakka(row["ex_hakka"]),
                    ex_mandarin=safe_str(row["ex_mandarin"]),
                    ex_audio=safe_str(row["ex_audio"]),
                    big_category=big_category,
                    small_category=small_category,
                )
            )

    records.sort(
        key=lambda record: (
            record.big_category,
            record.small_category,
            record.source_example_id,
        )
    )
    return records


def candidate_conflicts(
    target: QuestionRecord,
    candidate: QuestionRecord,
    used_hanji: Set[str],
    used_hakka: Set[str],
    used_mandarin: Set[str],
) -> bool:
    if same_source(target, candidate):
        return True

    candidate_hanji = hanji_key(candidate.ex_hanji)
    candidate_hakka = hakka_key(candidate.ex_hakka)
    candidate_mandarin = mandarin_key(candidate.ex_mandarin)

    if not candidate_hanji or not candidate_hakka or not candidate_mandarin:
        return True

    if candidate_hanji in used_hanji:
        return True

    if candidate_hakka in used_hakka:
        return True

    if candidate_mandarin in used_mandarin:
        return True

    # 此 MCQ CSV 同時保留漢字、羅馬字、華語選項，
    # 因此候選資料任一主要欄位與正解重複都必須排除。
    if candidate_hanji == hanji_key(target.ex_hanji):
        return True

    if candidate_hakka == hakka_key(target.ex_hakka):
        return True

    if candidate_mandarin == mandarin_key(target.ex_mandarin):
        return True

    if is_mandarin_too_similar(target.ex_mandarin, candidate.ex_mandarin):
        return True

    return False


def add_candidates_from_pool(
    target: QuestionRecord,
    pool: Sequence[QuestionRecord],
    selected: List[QuestionRecord],
    used_hanji: Set[str],
    used_hakka: Set[str],
    used_mandarin: Set[str],
    required_count: int,
) -> None:
    for candidate in pool:
        if len(selected) >= required_count:
            return

        if candidate_conflicts(
            target,
            candidate,
            used_hanji,
            used_hakka,
            used_mandarin,
        ):
            continue

        selected.append(candidate)
        used_hanji.add(hanji_key(candidate.ex_hanji))
        used_hakka.add(hakka_key(candidate.ex_hakka))
        used_mandarin.add(mandarin_key(candidate.ex_mandarin))


def question_rng(import_key: str) -> random.Random:
    seed_material = f"{RANDOM_SEED}|{import_key}"
    seed = int(stable_hash(seed_material, 16), 16)
    return random.Random(seed)


def choose_options_for_question(
    target: QuestionRecord,
    all_records: Sequence[QuestionRecord],
    n_options: int,
) -> Tuple[List[QuestionRecord], int]:
    if n_options < 2:
        raise ValueError("n_options 必須至少為 2")

    rng = question_rng(target.import_key)

    # 第一優先：不同大分類。
    other_big_pool = [
        record
        for record in all_records
        if record.big_category != target.big_category
    ]

    # 第二優先：同大分類、不同小分類。
    same_big_other_small_pool = [
        record
        for record in all_records
        if record.big_category == target.big_category
        and record.small_category != target.small_category
    ]

    rng.shuffle(other_big_pool)
    rng.shuffle(same_big_other_small_pool)

    distractors: List[QuestionRecord] = []
    used_hanji = {hanji_key(target.ex_hanji)}
    used_hakka = {hakka_key(target.ex_hakka)}
    used_mandarin = {mandarin_key(target.ex_mandarin)}

    required_distractors = n_options - 1

    add_candidates_from_pool(
        target=target,
        pool=other_big_pool,
        selected=distractors,
        used_hanji=used_hanji,
        used_hakka=used_hakka,
        used_mandarin=used_mandarin,
        required_count=required_distractors,
    )

    if len(distractors) < required_distractors:
        add_candidates_from_pool(
            target=target,
            pool=same_big_other_small_pool,
            selected=distractors,
            used_hanji=used_hanji,
            used_hakka=used_hakka,
            used_mandarin=used_mandarin,
            required_count=required_distractors,
        )

    if len(distractors) < required_distractors:
        raise ValueError(
            f"可用錯誤選項不足：需要 {required_distractors} 個，"
            f"實際只有 {len(distractors)} 個"
        )

    options = [target, *distractors[:required_distractors]]
    rng.shuffle(options)
    correct_index = options.index(target)
    return options, correct_index


def build_output_row(
    target: QuestionRecord,
    options: Sequence[QuestionRecord],
    correct_index: int,
) -> Dict[str, object]:
    return {
        "schema_version": SCHEMA_VERSION,
        "import_key": target.import_key,
        "question_type": QUESTION_TYPE,
        "source_example_id": target.source_example_id,
        "lex_id": target.lex_id,
        "sense_id": target.sense_id,
        "ex_hanji": target.ex_hanji,
        "ex_hakka": target.ex_hakka,
        "ex_mandarin": target.ex_mandarin,
        "ex_audio": target.ex_audio,
        "big_category": target.big_category,
        "small_category": target.small_category,
        "correct_index": correct_index,
        "options_hanji": json.dumps(
            [option.ex_hanji for option in options],
            ensure_ascii=False,
        ),
        "options_hakka": json.dumps(
            [option.ex_hakka for option in options],
            ensure_ascii=False,
        ),
        "options_mandarin": json.dumps(
            [option.ex_mandarin for option in options],
            ensure_ascii=False,
        ),
        "options_audio": json.dumps(
            [option.ex_audio for option in options],
            ensure_ascii=False,
        ),
        "status": "active",
    }


OUTPUT_COLUMNS = [
    "schema_version",
    "import_key",
    "question_type",
    "source_example_id",
    "lex_id",
    "sense_id",
    "ex_hanji",
    "ex_hakka",
    "ex_mandarin",
    "ex_audio",
    "big_category",
    "small_category",
    "correct_index",
    "options_hanji",
    "options_hakka",
    "options_mandarin",
    "options_audio",
    "status",
]

ERROR_COLUMNS = [
    "source_example_id",
    "lex_id",
    "sense_id",
    "ex_hanji",
    "ex_hakka",
    "ex_mandarin",
    "big_category",
    "small_category",
    "reason",
]


# =========================================================
# 主流程
# =========================================================
def main(input_ods: str, out_root: str, limit: Optional[int] = None) -> None:
    started_at = time.time()
    print(f"==> 讀取 ODS：{input_ods}")

    lex_df = read_lex_sheet(input_ods)
    example_df = read_example_sheet(input_ods)

    print(
        f"   讀入完成：詞目 {len(lex_df)} 列，合格原始例句 {len(example_df)} 列"
    )

    merged = example_df.merge(lex_df, on="lex_id", how="left")
    merged["categories"] = merged["categories"].fillna("").map(safe_str)
    merged["small_categories"] = merged["categories"].map(split_small_categories)

    before_length_filter = len(merged)
    merged["hanji_length"] = merged["ex_hanji"].map(han_count)
    merged = merged[merged["hanji_length"] >= MIN_HANZI_LEN].copy()

    print(
        f"   字數過濾：至少 {MIN_HANZI_LEN} 個漢字，保留 {len(merged)} 列，"
        f"排除 {before_length_filter - len(merged)} 列"
    )

    if limit is not None:
        merged = merged.head(limit).copy()
        print(f"   測試模式：僅處理前 {limit} 筆原始例句")

    records = build_question_records(merged)
    print(f"==> 建立題目：分類展開後共 {len(records)} 題")

    rows_by_category: Dict[Tuple[str, str], List[Dict[str, object]]] = {}
    all_rows: List[Dict[str, object]] = []
    errors: List[Dict[str, object]] = []

    iterator: Iterable[int]
    if HAS_TQDM:
        iterator = tqdm(range(len(records)), ncols=100, desc="Build MCQ")
    else:
        iterator = range(len(records))

    loop_started_at = time.time()
    for index in iterator:
        if not HAS_TQDM and index % HEARTBEAT_EVERY == 0:
            heartbeat(index, len(records), loop_started_at, note="building")

        target = records[index]

        try:
            options, correct_index = choose_options_for_question(
                target=target,
                all_records=records,
                n_options=N_OPTIONS,
            )
            output_row = build_output_row(target, options, correct_index)
        except Exception as exc:
            errors.append(
                {
                    "source_example_id": target.source_example_id,
                    "lex_id": target.lex_id,
                    "sense_id": target.sense_id,
                    "ex_hanji": target.ex_hanji,
                    "ex_hakka": target.ex_hakka,
                    "ex_mandarin": target.ex_mandarin,
                    "big_category": target.big_category,
                    "small_category": target.small_category,
                    "reason": str(exc),
                }
            )

            if SKIP_IF_NOT_ENOUGH_OPTIONS:
                continue
            raise

        all_rows.append(output_row)
        rows_by_category.setdefault(
            (target.big_category, target.small_category), []
        ).append(output_row)

    out_root_path = Path(out_root)
    ensure_dir(out_root_path)

    print(f"==> 輸出分類 CSV：{len(rows_by_category)} 個分類")
    for big_category, small_category in sorted(rows_by_category.keys()):
        output_directory = out_root_path / big_category
        ensure_dir(output_directory)

        output_path = output_directory / f"{small_category}.csv"
        category_rows = rows_by_category[(big_category, small_category)]
        pd.DataFrame(category_rows, columns=OUTPUT_COLUMNS).to_csv(
            output_path,
            index=False,
            encoding="utf-8-sig",
        )

    master_path = out_root_path / MASTER_FILENAME
    pd.DataFrame(all_rows, columns=OUTPUT_COLUMNS).to_csv(
        master_path,
        index=False,
        encoding="utf-8-sig",
    )

    error_path = out_root_path / ERROR_FILENAME
    pd.DataFrame(errors, columns=ERROR_COLUMNS).to_csv(
        error_path,
        index=False,
        encoding="utf-8-sig",
    )

    elapsed = time.time() - started_at
    print("\n==> 完成")
    print(f"   成功題目：{len(all_rows)}")
    print(f"   略過題目：{len(errors)}")
    print(f"   分類檔案：{len(rows_by_category)}")
    print(f"   題目總表：{master_path}")
    print(f"   錯誤報表：{error_path}")
    print(f"   總耗時：{elapsed:.1f} 秒")

    auto_id_count = sum(
        1
        for value in example_df["source_example_id"].tolist()
        if safe_str(value).startswith("auto_ex_")
    )
    if auto_id_count:
        print(
            f"\n⚠ 目前有 {auto_id_count} 筆例句沒有永久例句id，"
            "已用內容雜湊產生 fallback id。"
        )
        print(
            "   為了讓後台編輯與重新匯入更穩定，建議日後在 ODS 例句表新增「例句id」欄位。"
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--input",
        type=str,
        default=DEFAULT_INPUT,
        help="ODS 檔路徑",
    )
    parser.add_argument(
        "--out",
        type=str,
        default=DEFAULT_OUT_ROOT,
        help="輸出根目錄，預設 mcq",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="僅處理前 N 筆原始例句，測試用",
    )
    arguments = parser.parse_args()

    main(arguments.input, arguments.out, arguments.limit)
