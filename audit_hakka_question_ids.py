#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
audit_hakka_question_ids.py

完全地端的客語題庫 lex_id / sense_id audit。

掃描：
    generated/{dialect}/{level}/csv/{question_type}/...

不連 Firebase、不打 API。

目前只做「盤點」：
1. 每題是否有主目標單字 ID
2. 每題是否有主目標釋義 ID
3. 欄位來源可能是：
   - target_lex_id / target_sense_id
   - 或 lex_id / sense_id
4. 輸出依 腔調 / 級別 / 題型 的覆蓋率
5. 輸出所有缺漏明細
6. 額外列出 target_* 與原始欄位值不一致的情況

這版先不套用業務規則：
- 不判定某題型是否一定必須有 sense_id
- 不判定 lex_id / sense_id 是否真的存在於字典主檔
- 不判定 sense_id 是否屬於該 lex_id
- 不判定 token_lex_ids 規則
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Tuple


DEFAULT_ROOT = (
    "/Users/yuxuanwen/development/Taiwan_talk/"
    "taiwantalk_hakka_script/generated"
)

SUPPORTED_DIALECTS = {"sixian", "hailu"}

SKIP_PREFIXES = (
    "_filtered",
    "_invalid",
    "_rejected",
    "_error",
    "_errors",
    "_audit",
)

ALL_FILE_PREFIX = "_all_"


def clean(value) -> str:
    if value is None:
        return ""
    return str(value).strip()


def first_nonempty(
    row: Dict[str, str],
    *keys: str,
) -> Tuple[str, Optional[str]]:
    for key in keys:
        value = clean(row.get(key))
        if value:
            return value, key
    return "", None


@dataclass
class Finding:
    file: str
    row_number: int
    dialect: str
    level: str
    question_type: str
    category: str
    question_id: str

    lex_id: str
    lex_field: str
    sense_id: str
    sense_field: str

    has_lex_id: bool
    has_sense_id: bool
    status: str
    issues: str


@dataclass
class FileResult:
    file: str
    dialect: str
    level: str
    question_type: str
    category: str
    rows: int = 0
    both: int = 0
    lex_only: int = 0
    sense_only: int = 0
    neither: int = 0
    conflicts: int = 0


def infer_context(
    root: Path,
    path: Path,
) -> Tuple[str, str, str, str]:
    rel = path.relative_to(root)
    parts = rel.parts

    dialect = parts[0] if len(parts) >= 1 else ""
    level = parts[1] if len(parts) >= 2 else ""

    qtype = ""
    if "csv" in parts:
        idx = parts.index("csv")
        if idx + 1 < len(parts):
            qtype = parts[idx + 1]

    category = path.stem

    return dialect, level, qtype, category


def choose_csv_files(root: Path) -> List[Path]:
    """
    避免同一題型同時有：
      - 分類 CSV
      - _all_xxx_questions.csv
    而造成重複統計。

    規則：
    - 有一般 CSV -> 掃一般 CSV
    - 沒一般 CSV -> 才掃 _all_*.csv
    - _filtered/_invalid/... 永遠略過
    """

    all_csvs = sorted(
        root.rglob("*.csv")
    )

    buckets: Dict[Path, List[Path]] = defaultdict(list)

    for path in all_csvs:
        name = path.name.lower()

        if name.startswith(SKIP_PREFIXES):
            continue

        try:
            rel = path.relative_to(root)
        except ValueError:
            continue

        parts = rel.parts

        if len(parts) < 5:
            continue

        if parts[0] not in SUPPORTED_DIALECTS:
            continue

        if "csv" not in parts:
            continue

        csv_idx = parts.index("csv")

        if csv_idx + 1 >= len(parts):
            continue

        qtype_dir = root.joinpath(
            *parts[: csv_idx + 2]
        )

        buckets[qtype_dir].append(
            path
        )

    selected: List[Path] = []

    for _, files in sorted(
        buckets.items(),
        key=lambda item: str(item[0]),
    ):
        normal = [
            path
            for path in files
            if not path.name.startswith("_")
        ]

        if normal:
            selected.extend(normal)
            continue

        all_files = [
            path
            for path in files
            if path.name.lower().startswith(
                ALL_FILE_PREFIX
            )
        ]

        selected.extend(all_files)

    return sorted(
        set(selected)
    )


def question_id_from_row(
    row: Dict[str, str],
    row_number: int,
) -> str:
    value, _ = first_nonempty(
        row,
        "question_id",
        "qid",
        "import_key",
        "source_example_id",
        "id",
    )

    return value or f"row_{row_number}"


def audit_row(
    *,
    row: Dict[str, str],
    path: Path,
    root: Path,
    row_number: int,
) -> Finding:
    dialect, level, qtype, category = (
        infer_context(
            root,
            path,
        )
    )

    target_lex = clean(
        row.get("target_lex_id")
    )
    raw_lex = clean(
        row.get("lex_id")
    )

    target_sense = clean(
        row.get("target_sense_id")
    )
    raw_sense = clean(
        row.get("sense_id")
    )

    lex_id, lex_field = first_nonempty(
        row,
        "target_lex_id",
        "lex_id",
    )

    sense_id, sense_field = first_nonempty(
        row,
        "target_sense_id",
        "sense_id",
    )

    issues: List[str] = []

    if (
        target_lex
        and raw_lex
        and target_lex != raw_lex
    ):
        issues.append(
            "LEX_CONFLICT"
            f"(target_lex_id={target_lex},"
            f"lex_id={raw_lex})"
        )

    if (
        target_sense
        and raw_sense
        and target_sense != raw_sense
    ):
        issues.append(
            "SENSE_CONFLICT"
            f"(target_sense_id={target_sense},"
            f"sense_id={raw_sense})"
        )

    has_lex = bool(lex_id)
    has_sense = bool(sense_id)

    if has_lex and has_sense:
        status = "BOTH"

    elif has_lex:
        status = "LEX_ONLY"
        issues.append(
            "MISSING_SENSE_ID"
        )

    elif has_sense:
        status = "SENSE_ONLY"
        issues.append(
            "MISSING_LEX_ID"
        )

    else:
        status = "NEITHER"
        issues.append(
            "MISSING_LEX_ID"
        )
        issues.append(
            "MISSING_SENSE_ID"
        )

    return Finding(
        file=str(
            path.relative_to(root)
        ),
        row_number=row_number,
        dialect=dialect,
        level=level,
        question_type=qtype,
        category=category,
        question_id=
            question_id_from_row(
                row,
                row_number,
            ),
        lex_id=lex_id,
        lex_field=lex_field or "",
        sense_id=sense_id,
        sense_field=sense_field or "",
        has_lex_id=has_lex,
        has_sense_id=has_sense,
        status=status,
        issues=";".join(issues),
    )


def read_csv(
    path: Path,
) -> Iterable[
    Tuple[int, Dict[str, str]]
]:
    with path.open(
        "r",
        encoding="utf-8-sig",
        newline="",
    ) as handle:
        reader = csv.DictReader(
            handle
        )

        if reader.fieldnames is None:
            return

        for row_number, row in enumerate(
            reader,
            start=2,
        ):
            yield (
                row_number,
                {
                    clean(key): clean(value)
                    for key, value
                    in row.items()
                    if key is not None
                },
            )


def pct(
    value: int,
    total: int,
) -> str:
    if total <= 0:
        return "0.00%"

    return (
        f"{value / total * 100:.2f}%"
    )


def audit(root: Path):
    files = choose_csv_files(root)

    if not files:
        raise SystemExit(
            "找不到可 audit 的 CSV："
            f"{root}"
        )

    findings: List[Finding] = []
    file_results: List[FileResult] = []

    for path in files:
        (
            dialect,
            level,
            qtype,
            category,
        ) = infer_context(
            root,
            path,
        )

        result = FileResult(
            file=str(
                path.relative_to(root)
            ),
            dialect=dialect,
            level=level,
            question_type=qtype,
            category=category,
        )

        try:
            for (
                row_number,
                row,
            ) in read_csv(path):

                finding = audit_row(
                    row=row,
                    path=path,
                    root=root,
                    row_number=row_number,
                )

                findings.append(
                    finding
                )

                result.rows += 1

                if finding.status == "BOTH":
                    result.both += 1

                elif finding.status == "LEX_ONLY":
                    result.lex_only += 1

                elif finding.status == "SENSE_ONLY":
                    result.sense_only += 1

                else:
                    result.neither += 1

                if "CONFLICT" in finding.issues:
                    result.conflicts += 1

        except UnicodeDecodeError as error:
            print(
                "⚠️ 無法解碼，略過："
                f"{path}\n"
                f"   {error}",
                file=sys.stderr,
            )
            continue

        file_results.append(
            result
        )

    return (
        findings,
        file_results,
    )


def write_csv(
    path: Path,
    rows: List[dict],
    fieldnames: List[str],
):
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


def build_group_summary(
    findings: List[Finding],
):
    groups = defaultdict(
        Counter
    )

    for finding in findings:
        key = (
            finding.dialect,
            finding.level,
            finding.question_type,
        )

        groups[key]["total"] += 1
        groups[key][finding.status] += 1

        if "CONFLICT" in finding.issues:
            groups[key]["conflict"] += 1

    rows = []

    for (
        dialect,
        level,
        qtype,
    ), counter in sorted(
        groups.items()
    ):
        total = counter["total"]
        both = counter["BOTH"]

        lex_present = (
            counter["BOTH"]
            + counter["LEX_ONLY"]
        )

        sense_present = (
            counter["BOTH"]
            + counter["SENSE_ONLY"]
        )

        rows.append({
            "dialect":
                dialect,
            "level":
                level,
            "question_type":
                qtype,
            "total":
                total,
            "both_present":
                both,
            "both_coverage":
                pct(
                    both,
                    total,
                ),
            "lex_present":
                lex_present,
            "lex_coverage":
                pct(
                    lex_present,
                    total,
                ),
            "sense_present":
                sense_present,
            "sense_coverage":
                pct(
                    sense_present,
                    total,
                ),
            "lex_only":
                counter["LEX_ONLY"],
            "sense_only":
                counter["SENSE_ONLY"],
            "neither":
                counter["NEITHER"],
            "conflict":
                counter["conflict"],
        })

    return rows


def print_summary(
    findings: List[Finding],
    file_results: List[FileResult],
):
    total = len(findings)

    counts = Counter(
        finding.status
        for finding in findings
    )

    conflicts = sum(
        1
        for finding in findings
        if "CONFLICT"
        in finding.issues
    )

    lex_present = (
        counts["BOTH"]
        + counts["LEX_ONLY"]
    )

    sense_present = (
        counts["BOTH"]
        + counts["SENSE_ONLY"]
    )

    print()
    print("=" * 80)
    print("Hakka Question ID Audit")
    print("=" * 80)

    print(
        f"files              : "
        f"{len(file_results):,}"
    )

    print(
        f"question rows      : "
        f"{total:,}"
    )

    print(
        f"lex_id present     : "
        f"{lex_present:,} "
        f"({pct(lex_present, total)})"
    )

    print(
        f"sense_id present   : "
        f"{sense_present:,} "
        f"({pct(sense_present, total)})"
    )

    print(
        f"both present       : "
        f"{counts['BOTH']:,} "
        f"({pct(counts['BOTH'], total)})"
    )

    print(
        f"lex only           : "
        f"{counts['LEX_ONLY']:,}"
    )

    print(
        f"sense only         : "
        f"{counts['SENSE_ONLY']:,}"
    )

    print(
        f"neither            : "
        f"{counts['NEITHER']:,}"
    )

    print(
        f"field conflicts    : "
        f"{conflicts:,}"
    )

    print("=" * 80)
    print()
    print(
        "依 腔調 / 級別 / 題型："
    )
    print()

    for row in build_group_summary(
        findings
    ):
        missing = (
            row["lex_only"]
            + row["sense_only"]
            + row["neither"]
        )

        print(
            f"{row['dialect']:6s} "
            f"{row['level']:12s} "
            f"{row['question_type']:16s} "
            f"total={row['total']:5d}  "
            f"both={row['both_coverage']:>7s}  "
            f"lex={row['lex_coverage']:>7s}  "
            f"sense={row['sense_coverage']:>7s}  "
            f"missing={missing:4d}"
        )


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Local-only Hakka question "
            "target lex/sense ID audit."
        )
    )

    parser.add_argument(
        "--root",
        default=DEFAULT_ROOT,
        help=(
            "generated 根目錄。預設："
            + DEFAULT_ROOT
        ),
    )

    parser.add_argument(
        "--out",
        default=None,
        help=(
            "輸出資料夾。預設："
            "<root>/_audit_question_ids"
        ),
    )

    parser.add_argument(
        "--only-dialect",
        choices=[
            "sixian",
            "hailu",
        ],
        default=None,
    )

    parser.add_argument(
        "--only-level",
        default=None,
    )

    parser.add_argument(
        "--only-type",
        default=None,
    )

    args = parser.parse_args()

    root = Path(
        args.root
    ).expanduser().resolve()

    if not root.exists():
        raise SystemExit(
            "generated root 不存在："
            f"{root}"
        )

    out_dir = (
        Path(
            args.out
        ).expanduser().resolve()
        if args.out
        else root
            / "_audit_question_ids"
    )

    (
        findings,
        file_results,
    ) = audit(root)

    if args.only_dialect:
        findings = [
            finding
            for finding in findings
            if finding.dialect
            == args.only_dialect
        ]

        file_results = [
            result
            for result in file_results
            if result.dialect
            == args.only_dialect
        ]

    if args.only_level:
        findings = [
            finding
            for finding in findings
            if finding.level
            == args.only_level
        ]

        file_results = [
            result
            for result in file_results
            if result.level
            == args.only_level
        ]

    if args.only_type:
        findings = [
            finding
            for finding in findings
            if finding.question_type
            == args.only_type
        ]

        file_results = [
            result
            for result in file_results
            if result.question_type
            == args.only_type
        ]

    print_summary(
        findings,
        file_results,
    )

    summary_rows = (
        build_group_summary(
            findings
        )
    )

    write_csv(
        out_dir
        / "summary_by_group.csv",
        summary_rows,
        [
            "dialect",
            "level",
            "question_type",
            "total",
            "both_present",
            "both_coverage",
            "lex_present",
            "lex_coverage",
            "sense_present",
            "sense_coverage",
            "lex_only",
            "sense_only",
            "neither",
            "conflict",
        ],
    )

    all_rows = [
        asdict(finding)
        for finding in findings
    ]

    finding_fields = list(
        Finding
        .__dataclass_fields__
        .keys()
    )

    write_csv(
        out_dir
        / "all_rows.csv",
        all_rows,
        finding_fields,
    )

    problem_rows = [
        asdict(finding)
        for finding in findings
        if (
            finding.status != "BOTH"
            or bool(finding.issues)
        )
    ]

    write_csv(
        out_dir
        / "problems.csv",
        problem_rows,
        finding_fields,
    )

    file_rows = [
        asdict(result)
        for result in file_results
    ]

    write_csv(
        out_dir
        / "summary_by_file.csv",
        file_rows,
        list(
            FileResult
            .__dataclass_fields__
            .keys()
        ),
    )

    (
        out_dir
        / "summary.json"
    ).write_text(
        json.dumps(
            {
                "root":
                    str(root),
                "total_rows":
                    len(findings),
                "problem_rows":
                    len(problem_rows),
                "groups":
                    summary_rows,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    print()
    print("輸出：")
    print(
        "  "
        + str(
            out_dir
            / "summary_by_group.csv"
        )
    )
    print(
        "  "
        + str(
            out_dir
            / "summary_by_file.csv"
        )
    )
    print(
        "  "
        + str(
            out_dir
            / "problems.csv"
        )
    )
    print(
        "  "
        + str(
            out_dir
            / "all_rows.csv"
        )
    )
    print(
        "  "
        + str(
            out_dir
            / "summary.json"
        )
    )


if __name__ == "__main__":
    main()
