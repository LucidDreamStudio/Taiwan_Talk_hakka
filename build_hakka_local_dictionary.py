#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
build_hakka_local_dictionary.py

完全地端：
1. 讀 generated/{dialect}/{level}/hakka_normalized.ods
2. 檢查跨 level 的 (lex_id, sense_id) collision
3. 驗證各題型 CSV 的 target lex/sense 是否能在同 level 的 ODS 找到
4. collision / unresolved 都沒問題時，產：
   - hakka_dictionary_sixian.json
   - hakka_dictionary_hailu.json

不連 Firebase、不打 API。

預期目錄：
generated/
  sixian/
    basic/hakka_normalized.ods
    elementary/hakka_normalized.ods
    intermediate/hakka_normalized.ods
  hailu/
    ...

輸出預設：
generated/_local_dictionary/
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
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

# ResultBar 會查字典的題型。
# Quad Pack 本來沒有單一 target，故不納入。
# theme_bank 是彙總/索引，不納入。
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

    # pandas NaN / NA
    try:
        if pd.isna(value):
            return ""
    except Exception:
        pass

    text = str(value).strip()

    # 避免 Excel 把純數字 ID 讀成 1.0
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
    normalized = {
        str(col).strip().lower(): col
        for col in df.columns
    }

    for candidate in candidates:
        key = candidate.strip().lower()
        if key in normalized:
            return normalized[key]

    # 寬鬆：移除空白 / 底線 / 大小寫
    def squash(s: str) -> str:
        return (
            str(s)
            .strip()
            .lower()
            .replace("_", "")
            .replace(" ", "")
        )

    squashed = {
        squash(col): col
        for col in df.columns
    }

    for candidate in candidates:
        key = squash(candidate)
        if key in squashed:
            return squashed[key]

    if required:
        raise ValueError(
            "找不到欄位 "
            f"{list(candidates)}；"
            f"實際欄位={list(df.columns)}"
        )

    return None


@dataclass
class LocalExample:
    ex_hanji: str
    ex_hakka: str
    ex_chinese: str
    ex_audio: str
    order: int = 0


@dataclass
class LocalEntry:
    lex_id: str
    sense_id: str
    lex_hanji: str
    lex_hakka: str
    lex_audio: str
    pos: str
    explanation: str
    synonyms: Optional[List[str]]
    antonyms: Optional[List[str]]
    examples: List[Dict[str, Any]]

    # debug / audit metadata；Swift Decodable 可忽略額外欄位
    dialect: str
    levels: List[str]


@dataclass
class SourceEntry:
    dialect: str
    level: str
    lex_id: str
    sense_id: str
    lex_hanji: str
    lex_hakka: str
    lex_audio: str
    pos: str
    explanation: str
    examples: List[LocalExample]

    @property
    def key(self) -> Tuple[str, str]:
        return self.lex_id, self.sense_id

    def lexical_signature(self) -> Tuple[str, str, str, str]:
        """
        判斷跨 level 同 key 是否真的是同一詞義。
        音檔檔名不放進 signature，因為不同 level 的音檔命名可能不同。
        """
        return (
            self.lex_hanji,
            self.lex_hakka,
            self.pos,
            self.explanation,
        )


@dataclass
class CollisionRow:
    dialect: str
    lex_id: str
    sense_id: str
    levels: str
    status: str
    details: str


@dataclass
class UnresolvedQuestionRef:
    dialect: str
    level: str
    question_type: str
    file: str
    row_number: int
    question_id: str
    lex_id: str
    sense_id: str
    reason: str


def read_ods_entries(
    ods_path: Path,
    *,
    dialect: str,
    level: str,
) -> List[SourceEntry]:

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

    # -------------------------
    # 詞目欄位
    # -------------------------
    lex_id_col = find_column(
        lex_df,
        ["詞目id", "詞目ID", "lex_id"],
    )
    lex_hanji_col = find_column(
        lex_df,
        ["漢字", "lex_hanji"],
    )
    lex_hakka_col = find_column(
        lex_df,
        ["羅馬字", "客語標音", "lex_hakka", "lex_tailo"],
    )
    lex_audio_col = find_column(
        lex_df,
        ["羅馬字音檔檔名", "音檔檔名", "lex_audio"],
        required=False,
    )

    # -------------------------
    # 義項欄位
    # -------------------------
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
        ["解說", "釋義", "華語詞義", "meaning", "explanation"],
        required=False,
    )

    # -------------------------
    # 例句欄位
    # -------------------------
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
        ["羅馬字", "客語標音", "ex_hakka", "ex_tailo"],
        required=False,
    )
    ex_chinese_col = find_column(
        ex_df,
        ["華語", "翻譯", "ex_chinese", "ex_mandarin"],
        required=False,
    )
    ex_audio_col = find_column(
        ex_df,
        ["音檔檔名", "ex_audio"],
        required=False,
    )

    # 詞目 map
    lex_map: Dict[str, Dict[str, str]] = {}

    for _, row in lex_df.iterrows():
        lex_id = clean(row.get(lex_id_col))
        if not lex_id:
            continue

        lex_map[lex_id] = {
            "lex_hanji": clean(row.get(lex_hanji_col)),
            "lex_hakka": clean(row.get(lex_hakka_col)),
            "lex_audio": (
                clean(row.get(lex_audio_col))
                if lex_audio_col
                else ""
            ),
        }

    # 例句 group by (lex, sense)
    examples_map: Dict[
        Tuple[str, str],
        List[LocalExample]
    ] = defaultdict(list)

    for _, row in ex_df.iterrows():
        lex_id = clean(row.get(ex_lex_col))
        sense_id = clean(row.get(ex_sense_col))

        if not lex_id or not sense_id:
            continue

        order = 0
        if ex_order_col:
            raw_order = clean(row.get(ex_order_col))
            try:
                order = int(float(raw_order)) if raw_order else 0
            except Exception:
                order = 0

        examples_map[(lex_id, sense_id)].append(
            LocalExample(
                ex_hanji=(
                    clean(row.get(ex_hanji_col))
                    if ex_hanji_col
                    else ""
                ),
                ex_hakka=(
                    clean(row.get(ex_hakka_col))
                    if ex_hakka_col
                    else ""
                ),
                ex_chinese=(
                    clean(row.get(ex_chinese_col))
                    if ex_chinese_col
                    else ""
                ),
                ex_audio=(
                    clean(row.get(ex_audio_col))
                    if ex_audio_col
                    else ""
                ),
                order=order,
            )
        )

    entries: List[SourceEntry] = []

    for _, row in sense_df.iterrows():
        lex_id = clean(row.get(sense_lex_col))
        sense_id = clean(row.get(sense_id_col))

        if not lex_id or not sense_id:
            continue

        lex = lex_map.get(lex_id)
        if lex is None:
            raise ValueError(
                f"{ods_path}: 義項 {lex_id}/{sense_id} "
                "找不到對應詞目"
            )

        examples = sorted(
            examples_map.get(
                (lex_id, sense_id),
                [],
            ),
            key=lambda item: item.order,
        )

        entries.append(
            SourceEntry(
                dialect=dialect,
                level=level,
                lex_id=lex_id,
                sense_id=sense_id,
                lex_hanji=lex["lex_hanji"],
                lex_hakka=lex["lex_hakka"],
                lex_audio=lex["lex_audio"],
                pos=(
                    clean(row.get(pos_col))
                    if pos_col
                    else ""
                ),
                explanation=(
                    clean(row.get(explanation_col))
                    if explanation_col
                    else ""
                ),
                examples=examples,
            )
        )

    return entries


def merge_same_entry(
    entries: List[SourceEntry],
) -> LocalEntry:
    """
    僅在 lexical_signature 完全一致時才允許跨 level merge。
    例句做去重合併。
    """
    first = entries[0]

    seen_examples = set()
    merged_examples: List[Dict[str, Any]] = []

    for entry in entries:
        for ex in entry.examples:
            key = (
                ex.ex_hanji,
                ex.ex_hakka,
                ex.ex_chinese,
                ex.ex_audio,
            )
            if key in seen_examples:
                continue

            seen_examples.add(key)

            merged_examples.append({
                "ex_hanji":
                    ex.ex_hanji,
                "ex_hakka":
                    ex.ex_hakka,
                "ex_chinese":
                    ex.ex_chinese,
                "ex_audio":
                    ex.ex_audio,
            })

    # 音檔：優先第一個非空
    lex_audio = next(
        (
            item.lex_audio
            for item in entries
            if item.lex_audio
        ),
        "",
    )

    return LocalEntry(
        lex_id=first.lex_id,
        sense_id=first.sense_id,
        lex_hanji=first.lex_hanji,
        lex_hakka=first.lex_hakka,
        lex_audio=lex_audio,
        pos=first.pos,
        explanation=first.explanation,
        synonyms=None,
        antonyms=None,
        examples=merged_examples,
        dialect=first.dialect,
        levels=sorted({
            item.level
            for item in entries
        }),
    )


def audit_collisions(
    entries: List[SourceEntry],
) -> Tuple[
    List[CollisionRow],
    List[LocalEntry],
    int,
]:
    grouped: Dict[
        Tuple[str, str],
        List[SourceEntry]
    ] = defaultdict(list)

    for entry in entries:
        grouped[entry.key].append(entry)

    collision_rows: List[CollisionRow] = []
    merged: List[LocalEntry] = []
    hard_conflicts = 0

    for (lex_id, sense_id), items in sorted(
        grouped.items()
    ):
        signatures = {
            item.lexical_signature()
            for item in items
        }

        levels = sorted({
            item.level
            for item in items
        })

        if len(items) == 1:
            merged.append(
                merge_same_entry(items)
            )
            continue

        if len(signatures) == 1:
            collision_rows.append(
                CollisionRow(
                    dialect=items[0].dialect,
                    lex_id=lex_id,
                    sense_id=sense_id,
                    levels="|".join(levels),
                    status="SAFE_DUPLICATE",
                    details=(
                        "同 key 跨 level 重複，"
                        "詞形/客語/詞性/解說一致；"
                        "JSON 將合併例句"
                    ),
                )
            )

            merged.append(
                merge_same_entry(items)
            )

        else:
            hard_conflicts += 1

            details = []

            for item in items:
                details.append(
                    (
                        f"[{item.level}] "
                        f"hanji={item.lex_hanji!r}, "
                        f"hakka={item.lex_hakka!r}, "
                        f"pos={item.pos!r}, "
                        f"exp={item.explanation!r}"
                    )
                )

            collision_rows.append(
                CollisionRow(
                    dialect=items[0].dialect,
                    lex_id=lex_id,
                    sense_id=sense_id,
                    levels="|".join(levels),
                    status="HARD_CONFLICT",
                    details=" || ".join(details),
                )
            )

    return (
        collision_rows,
        merged,
        hard_conflicts,
    )


def choose_question_csvs(
    level_root: Path,
) -> List[Tuple[str, Path]]:
    """
    回傳 (question_type, file)
    並避免一般分類 CSV + _all_*.csv 重複計數。
    """
    csv_root = level_root / "csv"

    if not csv_root.exists():
        return []

    selected: List[Tuple[str, Path]] = []

    for qdir in sorted(csv_root.iterdir()):
        if not qdir.is_dir():
            continue

        qtype = qdir.name

        if qtype not in QUESTION_DIRS:
            continue

        files = sorted(
            qdir.rglob("*.csv")
        )

        files = [
            path
            for path in files
            if not path.name.lower().startswith(
                SKIP_CSV_PREFIXES
            )
        ]

        normal = [
            path
            for path in files
            if not path.name.startswith("_")
        ]

        if normal:
            selected.extend(
                (qtype, path)
                for path in normal
            )
            continue

        all_files = [
            path
            for path in files
            if path.name.lower().startswith(
                ALL_FILE_PREFIX
            )
        ]

        selected.extend(
            (qtype, path)
            for path in all_files
        )

    return selected


def first_nonempty(
    row: Dict[str, str],
    *keys: str,
) -> str:
    for key in keys:
        value = clean(row.get(key))
        if value:
            return value
    return ""


def audit_question_refs_for_level(
    *,
    root: Path,
    dialect: str,
    level: str,
    valid_keys: set[Tuple[str, str]],
) -> List[UnresolvedQuestionRef]:

    level_root = (
        root
        / dialect
        / level
    )

    problems: List[
        UnresolvedQuestionRef
    ] = []

    for (
        qtype,
        path,
    ) in choose_question_csvs(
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

            for row_number, row in enumerate(
                reader,
                start=2,
            ):
                row = {
                    clean(k): clean(v)
                    for k, v in row.items()
                    if k is not None
                }

                lex_id = first_nonempty(
                    row,
                    "target_lex_id",
                    "lex_id",
                )

                sense_id = first_nonempty(
                    row,
                    "target_sense_id",
                    "sense_id",
                )

                question_id = first_nonempty(
                    row,
                    "question_id",
                    "qid",
                    "import_key",
                    "source_example_id",
                    "id",
                ) or f"row_{row_number}"

                if not lex_id or not sense_id:
                    problems.append(
                        UnresolvedQuestionRef(
                            dialect=dialect,
                            level=level,
                            question_type=qtype,
                            file=str(
                                path.relative_to(root)
                            ),
                            row_number=row_number,
                            question_id=question_id,
                            lex_id=lex_id,
                            sense_id=sense_id,
                            reason=(
                                "MISSING_TARGET_ID"
                            ),
                        )
                    )
                    continue

                if (
                    lex_id,
                    sense_id,
                ) not in valid_keys:
                    problems.append(
                        UnresolvedQuestionRef(
                            dialect=dialect,
                            level=level,
                            question_type=qtype,
                            file=str(
                                path.relative_to(root)
                            ),
                            row_number=row_number,
                            question_id=question_id,
                            lex_id=lex_id,
                            sense_id=sense_id,
                            reason=(
                                "NOT_FOUND_IN_"
                                "SAME_LEVEL_ODS"
                            ),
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
            fieldnames=fieldnames,
        )
        writer.writeheader()
        writer.writerows(rows)


def build_for_dialect(
    *,
    root: Path,
    out_dir: Path,
    dialect: str,
) -> Dict[str, Any]:

    all_entries: List[
        SourceEntry
    ] = []

    unresolved: List[
        UnresolvedQuestionRef
    ] = []

    per_level_counts = {}

    for level in LEVELS:
        ods_path = (
            root
            / dialect
            / level
            / "hakka_normalized.ods"
        )

        if not ods_path.exists():
            raise FileNotFoundError(
                f"缺少：{ods_path}"
            )

        entries = read_ods_entries(
            ods_path,
            dialect=dialect,
            level=level,
        )

        all_entries.extend(
            entries
        )

        valid_keys = {
            entry.key
            for entry in entries
        }

        unresolved.extend(
            audit_question_refs_for_level(
                root=root,
                dialect=dialect,
                level=level,
                valid_keys=valid_keys,
            )
        )

        per_level_counts[level] = {
            "dictionary_entries":
                len(entries),
            "unique_keys":
                len(valid_keys),
        }

    (
        collisions,
        merged,
        hard_conflicts,
    ) = audit_collisions(
        all_entries
    )

    # 穩定排序，讓 Git diff 好看
    merged.sort(
        key=lambda item: (
            item.lex_id,
            item.sense_id,
        )
    )

    unresolved.sort(
        key=lambda item: (
            item.level,
            item.question_type,
            item.file,
            item.row_number,
        )
    )

    collisions.sort(
        key=lambda item: (
            item.status,
            item.lex_id,
            item.sense_id,
        )
    )

    return {
        "dialect":
            dialect,
        "source_entries":
            len(all_entries),
        "merged_entries":
            len(merged),
        "hard_conflicts":
            hard_conflicts,
        "safe_duplicates":
            sum(
                1
                for item in collisions
                if item.status
                == "SAFE_DUPLICATE"
            ),
        "unresolved_question_refs":
            len(unresolved),
        "per_level":
            per_level_counts,
        "collisions":
            collisions,
        "unresolved":
            unresolved,
        "entries":
            merged,
    }


def main() -> int:
    parser = argparse.ArgumentParser()

    parser.add_argument(
        "--root",
        default=DEFAULT_ROOT,
        help="generated 根目錄",
    )

    parser.add_argument(
        "--out",
        default="",
        help=(
            "輸出資料夾；預設 "
            "<root>/_local_dictionary"
        ),
    )

    parser.add_argument(
        "--xcode-resource-dir",
        default="",
        help=(
            "可選。若提供，成功後把兩份 JSON "
            "複製到此資料夾。"
        ),
    )

    parser.add_argument(
        "--audit-only",
        action="store_true",
        help="只 audit，不產 JSON",
    )

    args = parser.parse_args()

    root = Path(
        args.root
    ).expanduser().resolve()

    out_dir = (
        Path(args.out)
        .expanduser()
        .resolve()
        if args.out
        else root
        / "_local_dictionary"
    )

    out_dir.mkdir(
        parents=True,
        exist_ok=True,
    )

    results = {}

    total_hard_conflicts = 0
    total_unresolved = 0

    all_collision_rows = []
    all_unresolved_rows = []

    print()
    print("=" * 88)
    print(
        "Hakka Local Dictionary "
        "Audit + Builder"
    )
    print("=" * 88)

    for dialect in DIALECTS:
        result = build_for_dialect(
            root=root,
            out_dir=out_dir,
            dialect=dialect,
        )

        results[dialect] = result

        total_hard_conflicts += (
            result["hard_conflicts"]
        )

        total_unresolved += (
            result[
                "unresolved_question_refs"
            ]
        )

        all_collision_rows.extend(
            asdict(item)
            for item in result["collisions"]
        )

        all_unresolved_rows.extend(
            asdict(item)
            for item in result["unresolved"]
        )

        print()
        print(
            f"[{dialect}]"
        )

        for level, counts in (
            result["per_level"].items()
        ):
            print(
                f"  {level:12s} "
                f"dictionary="
                f"{counts['dictionary_entries']:5d} "
                f"unique="
                f"{counts['unique_keys']:5d}"
            )

        print(
            f"  merged entries      : "
            f"{result['merged_entries']}"
        )
        print(
            f"  safe duplicates     : "
            f"{result['safe_duplicates']}"
        )
        print(
            f"  HARD conflicts      : "
            f"{result['hard_conflicts']}"
        )
        print(
            f"  unresolved q refs   : "
            f"{result['unresolved_question_refs']}"
        )

    # ---------------------------------------
    # Audit outputs
    # ---------------------------------------
    write_csv(
        out_dir
        / "collision_report.csv",
        all_collision_rows,
        list(
            CollisionRow
            .__dataclass_fields__
            .keys()
        ),
    )

    write_csv(
        out_dir
        / "unresolved_question_refs.csv",
        all_unresolved_rows,
        list(
            UnresolvedQuestionRef
            .__dataclass_fields__
            .keys()
        ),
    )

    summary = {
        dialect: {
            "source_entries":
                result["source_entries"],
            "merged_entries":
                result["merged_entries"],
            "safe_duplicates":
                result["safe_duplicates"],
            "hard_conflicts":
                result["hard_conflicts"],
            "unresolved_question_refs":
                result[
                    "unresolved_question_refs"
                ],
            "per_level":
                result["per_level"],
        }
        for dialect, result
        in results.items()
    }

    summary["overall"] = {
        "hard_conflicts":
            total_hard_conflicts,
        "unresolved_question_refs":
            total_unresolved,
        "json_ready":
            (
                total_hard_conflicts == 0
                and total_unresolved == 0
            ),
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
    print("-" * 88)
    print(
        f"HARD conflicts    : "
        f"{total_hard_conflicts}"
    )
    print(
        f"Unresolved refs   : "
        f"{total_unresolved}"
    )

    if (
        total_hard_conflicts > 0
        or total_unresolved > 0
    ):
        print()
        print(
            "❌ 尚不可產正式 JSON。"
        )
        print(
            "先看："
        )
        print(
            "  "
            + str(
                out_dir
                / "collision_report.csv"
            )
        )
        print(
            "  "
            + str(
                out_dir
                / "unresolved_question_refs.csv"
            )
        )
        return 2

    if args.audit_only:
        print()
        print(
            "✅ Audit PASS；"
            "依 --audit-only 不產 JSON。"
        )
        return 0

    # ---------------------------------------
    # 正式 JSON
    # ---------------------------------------
    generated_paths = []

    for dialect in DIALECTS:
        result = results[dialect]

        output_path = (
            out_dir
            / (
                "hakka_dictionary_"
                f"{dialect}.json"
            )
        )

        payload = [
            asdict(entry)
            for entry in result["entries"]
        ]

        output_path.write_text(
            json.dumps(
                payload,
                ensure_ascii=False,
                indent=2,
            ),
            encoding="utf-8",
        )

        generated_paths.append(
            output_path
        )

        print()
        print(
            f"✅ JSON: {output_path}"
        )
        print(
            f"   entries="
            f"{len(payload)}"
        )

    # ---------------------------------------
    # Optional Xcode copy
    # ---------------------------------------
    if args.xcode_resource_dir:
        xcode_dir = Path(
            args.xcode_resource_dir
        ).expanduser().resolve()

        xcode_dir.mkdir(
            parents=True,
            exist_ok=True,
        )

        for source in generated_paths:
            target = (
                xcode_dir
                / source.name
            )

            shutil.copy2(
                source,
                target,
            )

            print(
                f"📦 copied -> {target}"
            )

    print()
    print("=" * 88)
    print(
        "✅ 全部完成：collision=0, "
        "unresolved=0"
    )
    print("=" * 88)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
