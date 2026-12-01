#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
build_hakka_local_dictionary_v3.py

客語 ResultBar 地端文字字典 builder / audit（音檔維持 Firebase Storage）。

核心 key：
    dialect + lesson_id + lex_id + sense_id

重要：
- lex_id / sense_id 只在各 level 內部編號，跨 level 會正常重號。
- 不再把 basic / elementary / intermediate 相同 lex/sense 視為 collision。
- 不從 lesson 數字推 level。
- lesson_id 直接讀 normalized ODS 詞目表，以及同 level 的 lesson_map.json。
- Quad Pack 無單一 target，不納入 ResultBar dictionary audit。
- theme_bank 為彙總資料，不納入。

輸入：
generated/
  sixian/
    basic/
      hakka_normalized.ods
      lesson_map.json
      csv/...
    elementary/...
    intermediate/...
  hailu/...

輸出：
generated/_local_dictionary/
  hakka_dictionary_sixian.json
  hakka_dictionary_hailu.json
  audit_summary.json
  unresolved_question_refs.csv
  duplicate_composite_keys.csv

完全地端，不連 Firebase / API。
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import pandas as pd


DEFAULT_ROOT = (
    "/Users/yuxuanwen/development/Taiwan_talk/"
    "taiwantalk_hakka_script/generated"
)

DIALECTS = ("sixian", "hailu")
LEVELS = ("basic", "elementary", "intermediate")

QUESTION_DIRS = {
    "afc",
    "listen",
    "listen_choice",
    "mcq",
    "speak",
    "typein",
    "wordtile",
}

SKIP_CSV_PREFIXES = (
    "_filtered",
    "_invalid",
    "_rejected",
    "_error",
    "_errors",
    "_audit",
)

ALL_FILE_PREFIX = "_all_"


def clean(value: Any) -> str:
    if value is None:
        return ""

    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass

    text = str(value).strip()

    if text.endswith(".0"):
        body = text[:-2]
        if body.isdigit():
            return body

    return text


def find_column(
    df: pd.DataFrame,
    candidates: Iterable[str],
    *,
    required: bool = True,
) -> Optional[str]:
    exact = {
        str(col).strip().lower(): col
        for col in df.columns
    }

    for candidate in candidates:
        key = candidate.strip().lower()
        if key in exact:
            return exact[key]

    def squash(value: str) -> str:
        return (
            str(value)
            .strip()
            .lower()
            .replace("_", "")
            .replace(" ", "")
        )

    loose = {
        squash(col): col
        for col in df.columns
    }

    for candidate in candidates:
        key = squash(candidate)
        if key in loose:
            return loose[key]

    if required:
        raise ValueError(
            f"找不到欄位 {list(candidates)}；"
            f"實際欄位={list(df.columns)}"
        )

    return None


@dataclass
class LocalExample:
    ex_hanji: str
    ex_hakka: str
    ex_chinese: str
    ex_audio: str
    ex_audio_storage_path: str
    order: int


@dataclass
class LocalEntry:
    lesson_id: str
    lex_id: str
    sense_id: str

    lex_hanji: str
    lex_hakka: str
    lex_audio: str
    lex_audio_storage_path: str

    pos: str
    explanation: str

    synonyms: Optional[List[str]]
    antonyms: Optional[List[str]]

    examples: List[Dict[str, str]]

    # debug metadata
    dialect: str
    source_level: str

    @property
    def composite_key(self) -> Tuple[str, str, str]:
        return (
            self.lesson_id,
            self.lex_id,
            self.sense_id,
        )


@dataclass
class DuplicateCompositeKey:
    dialect: str
    lesson_id: str
    lex_id: str
    sense_id: str
    count: int
    details: str


@dataclass
class UnresolvedQuestionRef:
    dialect: str
    source_level: str
    question_type: str
    file: str
    row_number: int
    question_id: str
    lesson_id: str
    lex_id: str
    sense_id: str
    reason: str


def load_json(path: Path) -> Any:
    return json.loads(
        path.read_text(
            encoding="utf-8"
        )
    )


def normalize_lesson_id(value: Any) -> str:
    text = clean(value)

    if not text:
        return ""

    if text.lower().startswith("lesson"):
        suffix = text[6:]
        if suffix.isdigit():
            return f"lesson{int(suffix)}"
        return text

    if text.isdigit():
        return f"lesson{int(text)}"

    return text


def certification_audio_storage_path(
    *,
    dialect: str,
    source_level: str,
    kind: str,
    filename: str,
) -> str:
    """
    題庫音檔已存在 Firebase Storage：
      hakka_dictionary/audio/certification/{dialect}/{level}/{words|examples}/{filename}

    JSON 只保存 object path，不保存 download URL。
    App 端交給 HakkaDictionaryAudioPlayer 解析 downloadURL。
    """
    name = clean(filename)
    if not name:
        return ""

    return (
        "hakka_dictionary/audio/"
        f"certification/{dialect}/{source_level}/{kind}/{name}"
    )


def load_lesson_map(level_root: Path) -> Dict[str, str]:
    """
    lesson_map.json:
      {
        "分類名稱": 1,
        ...
      }

    回傳：
      category -> lessonN
    """
    path = (
        level_root
        / "lesson_map.json"
    )

    if not path.exists():
        raise FileNotFoundError(
            f"缺少 {path}"
        )

    raw = load_json(path)

    if not isinstance(raw, dict):
        raise ValueError(
            f"{path} 不是 object"
        )

    result = {}

    for category, lesson in raw.items():
        lesson_id = normalize_lesson_id(
            lesson
        )

        if lesson_id:
            result[
                clean(category)
            ] = lesson_id

    return result


def read_ods_entries(
    ods_path: Path,
    *,
    dialect: str,
    source_level: str,
) -> List[LocalEntry]:

    lex_df = pd.read_excel(
        ods_path,
        sheet_name="詞目",
        dtype=object,
        engine="odf",
    )

    sense_df = pd.read_excel(
        ods_path,
        sheet_name="義項",
        dtype=object,
        engine="odf",
    )

    ex_df = pd.read_excel(
        ods_path,
        sheet_name="例句",
        dtype=object,
        engine="odf",
    )

    # ==================================================
    # 詞目欄位
    # ==================================================
    lex_id_col = find_column(
        lex_df,
        ["詞目id", "詞目ID", "lex_id"],
    )

    lesson_id_col = find_column(
        lex_df,
        ["lesson_id", "lessonid", "關卡id"],
    )

    lex_hanji_col = find_column(
        lex_df,
        ["漢字", "lex_hanji"],
    )

    lex_hakka_col = find_column(
        lex_df,
        [
            "羅馬字",
            "客語標音",
            "lex_hakka",
            "lex_tailo",
        ],
    )

    lex_audio_col = find_column(
        lex_df,
        [
            "羅馬字音檔檔名",
            "音檔檔名",
            "lex_audio",
        ],
        required=False,
    )

    # ==================================================
    # 義項欄位
    # ==================================================
    sense_lex_col = find_column(
        sense_df,
        ["詞目id", "詞目ID", "lex_id"],
    )

    sense_id_col = find_column(
        sense_df,
        ["義項id", "義項ID", "sense_id"],
    )

    pos_col = find_column(
        sense_df,
        ["詞性", "pos"],
        required=False,
    )

    explanation_col = find_column(
        sense_df,
        [
            "解說",
            "釋義",
            "華語詞義",
            "meaning",
            "explanation",
        ],
        required=False,
    )

    # ==================================================
    # 例句欄位
    # ==================================================
    ex_lex_col = find_column(
        ex_df,
        ["詞目id", "詞目ID", "lex_id"],
    )

    ex_sense_col = find_column(
        ex_df,
        ["義項id", "義項ID", "sense_id"],
    )

    ex_order_col = find_column(
        ex_df,
        ["例句順序", "順序", "order"],
        required=False,
    )

    ex_hanji_col = find_column(
        ex_df,
        ["漢字", "ex_hanji"],
        required=False,
    )

    ex_hakka_col = find_column(
        ex_df,
        [
            "羅馬字",
            "客語標音",
            "ex_hakka",
            "ex_tailo",
        ],
        required=False,
    )

    ex_chinese_col = find_column(
        ex_df,
        [
            "華語",
            "翻譯",
            "ex_chinese",
            "ex_mandarin",
        ],
        required=False,
    )

    ex_audio_col = find_column(
        ex_df,
        ["音檔檔名", "ex_audio"],
        required=False,
    )

    # ==================================================
    # 詞目 map
    # ==================================================
    lex_map: Dict[
        str,
        Dict[str, str]
    ] = {}

    for _, row in lex_df.iterrows():

        lex_id = clean(
            row.get(
                lex_id_col
            )
        )

        if not lex_id:
            continue

        lesson_id = (
            normalize_lesson_id(
                row.get(
                    lesson_id_col
                )
            )
        )

        if not lesson_id:
            raise ValueError(
                f"{ods_path}: "
                f"lex_id={lex_id} "
                "缺 lesson_id"
            )

        lex_map[
            lex_id
        ] = {
            "lesson_id":
                lesson_id,
            "lex_hanji":
                clean(
                    row.get(
                        lex_hanji_col
                    )
                ),
            "lex_hakka":
                clean(
                    row.get(
                        lex_hakka_col
                    )
                ),
            "lex_audio":
                (
                    clean(
                        row.get(
                            lex_audio_col
                        )
                    )
                    if lex_audio_col
                    else ""
                ),
        }

    # ==================================================
    # 例句 map
    # ==================================================
    examples_map: Dict[
        Tuple[str, str],
        List[LocalExample]
    ] = defaultdict(list)

    for _, row in ex_df.iterrows():

        lex_id = clean(
            row.get(
                ex_lex_col
            )
        )

        sense_id = clean(
            row.get(
                ex_sense_col
            )
        )

        if not lex_id or not sense_id:
            continue

        order = 0

        if ex_order_col:
            raw_order = clean(
                row.get(
                    ex_order_col
                )
            )

            try:
                order = (
                    int(
                        float(
                            raw_order
                        )
                    )
                    if raw_order
                    else 0
                )
            except Exception:
                order = 0

        ex_audio_value = (
            clean(
                row.get(
                    ex_audio_col
                )
            )
            if ex_audio_col
            else ""
        )

        examples_map[
            (
                lex_id,
                sense_id,
            )
        ].append(
            LocalExample(
                ex_hanji=(
                    clean(
                        row.get(
                            ex_hanji_col
                        )
                    )
                    if ex_hanji_col
                    else ""
                ),
                ex_hakka=(
                    clean(
                        row.get(
                            ex_hakka_col
                        )
                    )
                    if ex_hakka_col
                    else ""
                ),
                ex_chinese=(
                    clean(
                        row.get(
                            ex_chinese_col
                        )
                    )
                    if ex_chinese_col
                    else ""
                ),
                ex_audio=
                    ex_audio_value,
                ex_audio_storage_path=
                    certification_audio_storage_path(
                        dialect=dialect,
                        source_level=source_level,
                        kind="examples",
                        filename=ex_audio_value,
                    ),
                order=order,
            )
        )

    # ==================================================
    # 組正式 entries
    # ==================================================
    entries: List[
        LocalEntry
    ] = []

    for _, row in sense_df.iterrows():

        lex_id = clean(
            row.get(
                sense_lex_col
            )
        )

        sense_id = clean(
            row.get(
                sense_id_col
            )
        )

        if not lex_id or not sense_id:
            continue

        lex = lex_map.get(
            lex_id
        )

        if lex is None:
            raise ValueError(
                f"{ods_path}: "
                f"{lex_id}/{sense_id} "
                "義項找不到詞目"
            )

        examples = sorted(
            examples_map.get(
                (
                    lex_id,
                    sense_id,
                ),
                [],
            ),
            key=lambda item:
                item.order,
        )

        entries.append(
            LocalEntry(
                lesson_id=
                    lex["lesson_id"],
                lex_id=
                    lex_id,
                sense_id=
                    sense_id,

                lex_hanji=
                    lex["lex_hanji"],
                lex_hakka=
                    lex["lex_hakka"],
                lex_audio=
                    lex["lex_audio"],
                lex_audio_storage_path=
                    certification_audio_storage_path(
                        dialect=dialect,
                        source_level=source_level,
                        kind="words",
                        filename=lex["lex_audio"],
                    ),

                pos=(
                    clean(
                        row.get(
                            pos_col
                        )
                    )
                    if pos_col
                    else ""
                ),

                explanation=(
                    clean(
                        row.get(
                            explanation_col
                        )
                    )
                    if explanation_col
                    else ""
                ),

                synonyms=None,
                antonyms=None,

                examples=[
                    {
                        "ex_hanji":
                            ex.ex_hanji,
                        "ex_hakka":
                            ex.ex_hakka,
                        "ex_chinese":
                            ex.ex_chinese,
                        "ex_audio":
                            ex.ex_audio,
                        "ex_audio_storage_path":
                            ex.ex_audio_storage_path,
                    }
                    for ex
                    in examples
                ],

                dialect=
                    dialect,
                source_level=
                    source_level,
            )
        )

    return entries


def detect_composite_duplicates(
    entries: List[LocalEntry],
) -> List[DuplicateCompositeKey]:

    grouped: Dict[
        Tuple[str, str, str],
        List[LocalEntry]
    ] = defaultdict(list)

    for entry in entries:
        grouped[
            entry.composite_key
        ].append(
            entry
        )

    problems = []

    for (
        lesson_id,
        lex_id,
        sense_id,
    ), items in sorted(
        grouped.items()
    ):
        if len(items) <= 1:
            continue

        details = " || ".join(
            (
                f"[{item.source_level}] "
                f"hanji={item.lex_hanji!r}, "
                f"hakka={item.lex_hakka!r}, "
                f"pos={item.pos!r}, "
                f"exp={item.explanation!r}"
            )
            for item
            in items
        )

        problems.append(
            DuplicateCompositeKey(
                dialect=
                    items[0].dialect,
                lesson_id=
                    lesson_id,
                lex_id=
                    lex_id,
                sense_id=
                    sense_id,
                count=
                    len(items),
                details=
                    details,
            )
        )

    return problems


def find_question_csvs(
    level_root: Path,
) -> List[
    Tuple[str, Path]
]:
    csv_root = (
        level_root
        / "csv"
    )

    if not csv_root.exists():
        return []

    result = []

    for qdir in sorted(
        csv_root.iterdir()
    ):
        if not qdir.is_dir():
            continue

        qtype = qdir.name

        if qtype not in QUESTION_DIRS:
            continue

        files = sorted(
            qdir.rglob(
                "*.csv"
            )
        )

        files = [
            path
            for path in files
            if not path
                .name
                .lower()
                .startswith(
                    SKIP_CSV_PREFIXES
                )
        ]

        normal = [
            path
            for path in files
            if not path
                .name
                .startswith("_")
        ]

        if normal:
            result.extend(
                (
                    qtype,
                    path,
                )
                for path
                in normal
            )
            continue

        all_files = [
            path
            for path in files
            if path
                .name
                .lower()
                .startswith(
                    ALL_FILE_PREFIX
                )
        ]

        result.extend(
            (
                qtype,
                path,
            )
            for path
            in all_files
        )

    return result


def first_nonempty(
    row: Dict[str, str],
    *keys: str,
) -> str:

    for key in keys:
        value = clean(
            row.get(key)
        )

        if value:
            return value

    return ""


def resolve_question_lesson_id(
    row: Dict[str, str],
    lesson_map: Dict[str, str],
) -> str:
    """
    CSV builder 階段不一定已寫 lesson_id，
    所以：
    1. 有 lesson_id 就直接用
    2. 否則用 small_category 查同 level lesson_map.json

    這不是用 lesson 數字推 level；
    是使用正式產製 map。
    """

    direct = normalize_lesson_id(
        first_nonempty(
            row,
            "lesson_id",
            "lessonId",
        )
    )

    if direct:
        return direct

    small = first_nonempty(
        row,
        "small_category",
        "category",
    )

    return lesson_map.get(
        small,
        "",
    )


def audit_question_refs_for_level(
    *,
    root: Path,
    dialect: str,
    source_level: str,
    valid_keys: set[
        Tuple[str, str, str]
    ],
) -> List[
    UnresolvedQuestionRef
]:

    level_root = (
        root
        / dialect
        / source_level
    )

    lesson_map = (
        load_lesson_map(
            level_root
        )
    )

    problems = []

    for (
        qtype,
        path,
    ) in find_question_csvs(
        level_root
    ):

        with path.open(
            "r",
            encoding="utf-8-sig",
            newline="",
        ) as handle:

            reader = csv.DictReader(
                handle
            )

            for (
                row_number,
                row,
            ) in enumerate(
                reader,
                start=2,
            ):

                row = {
                    clean(k):
                        clean(v)
                    for k, v
                    in row.items()
                    if k is not None
                }

                lex_id = (
                    first_nonempty(
                        row,
                        "target_lex_id",
                        "lex_id",
                    )
                )

                sense_id = (
                    first_nonempty(
                        row,
                        "target_sense_id",
                        "sense_id",
                    )
                )

                lesson_id = (
                    resolve_question_lesson_id(
                        row,
                        lesson_map,
                    )
                )

                question_id = (
                    first_nonempty(
                        row,
                        "question_id",
                        "qid",
                        "import_key",
                        "source_example_id",
                        "id",
                    )
                    or
                    f"row_{row_number}"
                )

                if not lex_id or not sense_id:

                    problems.append(
                        UnresolvedQuestionRef(
                            dialect=
                                dialect,
                            source_level=
                                source_level,
                            question_type=
                                qtype,
                            file=
                                str(
                                    path
                                    .relative_to(
                                        root
                                    )
                                ),
                            row_number=
                                row_number,
                            question_id=
                                question_id,
                            lesson_id=
                                lesson_id,
                            lex_id=
                                lex_id,
                            sense_id=
                                sense_id,
                            reason=
                                "MISSING_TARGET_ID",
                        )
                    )

                    continue

                if not lesson_id:

                    problems.append(
                        UnresolvedQuestionRef(
                            dialect=
                                dialect,
                            source_level=
                                source_level,
                            question_type=
                                qtype,
                            file=
                                str(
                                    path
                                    .relative_to(
                                        root
                                    )
                                ),
                            row_number=
                                row_number,
                            question_id=
                                question_id,
                            lesson_id=
                                "",
                            lex_id=
                                lex_id,
                            sense_id=
                                sense_id,
                            reason=
                                "CANNOT_RESOLVE_LESSON_ID",
                        )
                    )

                    continue

                key = (
                    lesson_id,
                    lex_id,
                    sense_id,
                )

                if key not in valid_keys:

                    problems.append(
                        UnresolvedQuestionRef(
                            dialect=
                                dialect,
                            source_level=
                                source_level,
                            question_type=
                                qtype,
                            file=
                                str(
                                    path
                                    .relative_to(
                                        root
                                    )
                                ),
                            row_number=
                                row_number,
                            question_id=
                                question_id,
                            lesson_id=
                                lesson_id,
                            lex_id=
                                lex_id,
                            sense_id=
                                sense_id,
                            reason=
                                "NOT_FOUND_IN_LOCAL_DICTIONARY",
                        )
                    )

    return problems


def write_csv(
    path: Path,
    rows: List[dict],
    fieldnames: List[str],
) -> None:

    path.parent.mkdir(
        parents=True,
        exist_ok=True,
    )

    with path.open(
        "w",
        encoding="utf-8-sig",
        newline="",
    ) as handle:

        writer = csv.DictWriter(
            handle,
            fieldnames=
                fieldnames,
        )

        writer.writeheader()
        writer.writerows(
            rows
        )


def build_dialect(
    *,
    root: Path,
    dialect: str,
) -> Dict[str, Any]:

    entries: List[
        LocalEntry
    ] = []

    unresolved: List[
        UnresolvedQuestionRef
    ] = []

    per_level = {}

    for source_level in LEVELS:

        ods_path = (
            root
            / dialect
            / source_level
            / "hakka_normalized.ods"
        )

        if not ods_path.exists():
            raise FileNotFoundError(
                f"缺少：{ods_path}"
            )

        level_entries = (
            read_ods_entries(
                ods_path,
                dialect=
                    dialect,
                source_level=
                    source_level,
            )
        )

        entries.extend(
            level_entries
        )

        valid_keys = {
            item.composite_key
            for item
            in level_entries
        }

        level_problems = (
            audit_question_refs_for_level(
                root=root,
                dialect=
                    dialect,
                source_level=
                    source_level,
                valid_keys=
                    valid_keys,
            )
        )

        unresolved.extend(
            level_problems
        )

        per_level[
            source_level
        ] = {
            "dictionary_entries":
                len(
                    level_entries
                ),
            "unique_composite_keys":
                len(
                    valid_keys
                ),
            "unresolved_question_refs":
                len(
                    level_problems
                ),
        }

    duplicates = (
        detect_composite_duplicates(
            entries
        )
    )

    entries.sort(
        key=lambda item: (
            item.lesson_id,
            item.lex_id,
            item.sense_id,
        )
    )

    unresolved.sort(
        key=lambda item: (
            item.source_level,
            item.question_type,
            item.file,
            item.row_number,
        )
    )

    return {
        "dialect":
            dialect,
        "entries":
            entries,
        "duplicates":
            duplicates,
        "unresolved":
            unresolved,
        "per_level":
            per_level,
    }


def main() -> int:

    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--root",
        default=
            DEFAULT_ROOT,
    )

    parser.add_argument(
        "--out",
        default="",
    )

    parser.add_argument(
        "--audit-only",
        action="store_true",
    )

    args = parser.parse_args()

    root = (
        Path(
            args.root
        )
        .expanduser()
        .resolve()
    )

    out_dir = (
        Path(
            args.out
        )
        .expanduser()
        .resolve()
        if args.out
        else
        root
        / "_local_dictionary"
    )

    out_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    all_duplicates = []
    all_unresolved = []
    results = {}

    print()
    print("=" * 90)
    print(
        "Hakka Local Dictionary V2"
    )
    print(
        "KEY = dialect + lesson_id + lex_id + sense_id"
    )
    print("=" * 90)

    for dialect in DIALECTS:

        result = build_dialect(
            root=root,
            dialect=dialect,
        )

        results[
            dialect
        ] = result

        all_duplicates.extend(
            result["duplicates"]
        )

        all_unresolved.extend(
            result["unresolved"]
        )

        print()
        print(
            f"[{dialect}]"
        )

        for (
            level,
            info,
        ) in result[
            "per_level"
        ].items():

            print(
                f"  {level:12s} "
                f"dict="
                f"{info['dictionary_entries']:5d}  "
                f"keys="
                f"{info['unique_composite_keys']:5d}  "
                f"unresolved="
                f"{info['unresolved_question_refs']:4d}"
            )

        print(
            "  total dictionary entries : "
            f"{len(result['entries'])}"
        )

        print(
            "  duplicate composite keys : "
            f"{len(result['duplicates'])}"
        )

        print(
            "  unresolved q refs        : "
            f"{len(result['unresolved'])}"
        )

    write_csv(
        out_dir
        / "duplicate_composite_keys.csv",
        [
            asdict(item)
            for item
            in all_duplicates
        ],
        list(
            DuplicateCompositeKey
            .__dataclass_fields__
            .keys()
        ),
    )

    write_csv(
        out_dir
        / "unresolved_question_refs.csv",
        [
            asdict(item)
            for item
            in all_unresolved
        ],
        list(
            UnresolvedQuestionRef
            .__dataclass_fields__
            .keys()
        ),
    )

    ready = (
        len(all_duplicates) == 0
        and
        len(all_unresolved) == 0
    )

    summary = {
        "key_rule":
            (
                "dialect + lesson_id + "
                "lex_id + sense_id"
            ),
        "dictionary_lookup":
            "fully_local",
        "quad_pack":
            "not_applicable",
        "theme_bank":
            "not_applicable",
        "dialects": {
            dialect: {
                "entries":
                    len(
                        result[
                            "entries"
                        ]
                    ),
                "duplicate_composite_keys":
                    len(
                        result[
                            "duplicates"
                        ]
                    ),
                "unresolved_question_refs":
                    len(
                        result[
                            "unresolved"
                        ]
                    ),
                "per_level":
                    result[
                        "per_level"
                    ],
            }
            for (
                dialect,
                result,
            )
            in results.items()
        },
        "overall": {
            "duplicate_composite_keys":
                len(
                    all_duplicates
                ),
            "unresolved_question_refs":
                len(
                    all_unresolved
                ),
            "json_ready":
                ready,
        },
    }

    (
        out_dir
        / "audit_summary.json"
    ).write_text(
        json.dumps(
            summary,
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print()
    print("-" * 90)

    if not ready:

        print(
            "❌ Audit 尚未通過"
        )

        print(
            "duplicate composite keys = "
            f"{len(all_duplicates)}"
        )

        print(
            "unresolved question refs = "
            f"{len(all_unresolved)}"
        )

        print()
        print(
            "請看："
        )
        print(
            out_dir
            / "duplicate_composite_keys.csv"
        )
        print(
            out_dir
            / "unresolved_question_refs.csv"
        )

        return 2

    print(
        "✅ Audit PASS"
    )

    if args.audit_only:

        print(
            "依 --audit-only "
            "不輸出正式 JSON"
        )

        return 0

    for dialect in DIALECTS:

        output_path = (
            out_dir
            / (
                "hakka_dictionary_"
                f"{dialect}.json"
            )
        )

        payload = [
            asdict(item)
            for item
            in results[
                dialect
            ]["entries"]
        ]

        output_path.write_text(
            json.dumps(
                payload,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        print(
            f"✅ {output_path}"
        )

        print(
            f"   entries="
            f"{len(payload)}"
        )

    print()
    print("=" * 90)
    print(
        "完成。"
    )
    print("=" * 90)

    return 0


if __name__ == "__main__":
    raise SystemExit(
        main()
    )
