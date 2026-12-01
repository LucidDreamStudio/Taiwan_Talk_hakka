#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Official Hakka certification XLSX -> Hakka-compatible normalized ODS.

Keeps every example as an independent row.  A source number such as 1-4-1 and
1-4-2 shares lex_id 1-4, but has example_order 1 / 2 and separate audio names.
"""
from __future__ import annotations

import argparse
import json
import os
import re
from pathlib import Path
from typing import Dict, List, Tuple

import pandas as pd

from hakka_common import (
    ROOT, ACTIVE_PROFILE_FILE, DIALECTS, LEVELS,
    safe_text, lex_source_no, example_order, audio_filename,
    level_zh, dialect_name,
)
from hakka_module_plan import module_for_lex, modules_for_level, lesson_map as planned_lesson_map, module_metadata

REQUIRED_COLUMNS = [
    "編號", "客家語", "客語標音", "華語詞義", "例句",
    "翻譯", "詞性1", "分類",
]


def find_input(dialect: str, level: str) -> Path:
    # Formal level key is elementary.  Accept the older local folder name
    # 'beginner' as an input alias so existing user folders do not need moving.
    folders = [ROOT / "excel" / dialect / level]
    if level == "elementary":
        folders.append(ROOT / "excel" / dialect / "beginner")
    for folder in folders:
        files = sorted(folder.glob("*.xlsx"))
        if len(files) == 1:
            return files[0]
        if len(files) > 1:
            raise FileNotFoundError(
                f"{folder} 必須剛好有 1 個 xlsx；目前 {len(files)} 個：{[p.name for p in files]}"
            )
    raise FileNotFoundError(
        "找不到 xlsx；已檢查：" + ", ".join(str(x) for x in folders)
    )



def derive_lex_romanization_from_example(hanji: str, ex_hanji: str, ex_roman: str) -> str:
    """Conservative fallback for a missing lex romanization.

    Only derives when the punctuation-stripped Hanji character count exactly matches
    the number of whitespace-separated Hakka syllables and the target occurs once.
    Otherwise returns an empty string so the pipeline stops instead of guessing.
    """
    hanji = safe_text(hanji)
    ex_hanji = safe_text(ex_hanji)
    ex_roman = safe_text(ex_roman)
    if not hanji or not ex_hanji or not ex_roman:
        return ""
    clean_chars = [ch for ch in ex_hanji if not ch.isspace() and not re.match(r"[，。！？、；：,.!?;:]", ch)]
    tokens = [re.sub(r"[，。！？、；：,.!?;:]+$", "", t) for t in ex_roman.split()]
    tokens = [t for t in tokens if t]
    target_chars = [ch for ch in hanji if not ch.isspace() and not re.match(r"[，。！？、；：,.!?;:]", ch)]
    if len(clean_chars) != len(tokens) or not target_chars:
        return ""
    text = "".join(clean_chars)
    target = "".join(target_chars)
    if text.count(target) != 1:
        return ""
    start = text.index(target)
    end = start + len(target_chars)
    return " ".join(tokens[start:end])

def pos_text(row: pd.Series) -> str:
    values = []
    for col in ("詞性1", "詞性2"):
        v = safe_text(row.get(col, ""))
        if v and v not in values:
            values.append(v)
    return "、".join(values)


def find_status_col(df: pd.DataFrame) -> str:
    # Basic/elementary files use 處理狀態; the reviewed intermediate files use
    # 原標音產生狀態.  Both use 完成 to mark usable text/romanization rows.
    for name in ("處理狀態", "原標音產生狀態"):
        if name in df.columns:
            return name
    raise ValueError(f"找不到處理狀態欄位；需要『處理狀態』或『原標音產生狀態』；目前欄位：{list(df.columns)}")


def source_audio_basename(row: pd.Series, column: str) -> str:
    value = safe_text(row.get(column, ""))
    if not value:
        return ""
    # Excel may store '詞彙_待聽核/xxx.mp3' or '詞彙/xxx.mp3'.
    return Path(value.replace("\\", "/")).name


def find_example_roman_col(df: pd.DataFrame, dialect: str) -> str:
    preferred = []
    if dialect == "hailu":
        preferred += ["海陸腔拼音_機器產生", "海陸拼音_機器產生"]
    elif dialect == "sixian":
        preferred += ["四縣腔拼音_機器產生", "四縣拼音_機器產生"]
    preferred += ["例句客語標音", "例句拼音", "客語例句拼音"]
    for name in preferred:
        if name in df.columns:
            return name
    candidates = [str(c) for c in df.columns if "拼音" in str(c) and ("機器產生" in str(c) or "例句" in str(c))]
    if len(candidates) == 1:
        return candidates[0]
    raise ValueError(f"找不到唯一的例句客語拼音欄位；候選={candidates}；欄位={list(df.columns)}")


def build_frames(df: pd.DataFrame, dialect: str, level: str) -> Tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, Dict]:
    for col in REQUIRED_COLUMNS:
        if col not in df.columns:
            raise ValueError(f"題庫缺少欄位 {col!r}；目前欄位：{list(df.columns)}")
    example_roman_col = find_example_roman_col(df, dialect)
    status_col = find_status_col(df)

    # 詞目沿用客語邏輯：即使沒有例句，只要是有效詞彙仍保留在詞目/義項，
    # 讓 ListenChoice、單字 ThemeBank 等題型可使用。只有「此腔無此詞條」排除。
    work = df.copy()
    work["_source_no"] = work["編號"].map(safe_text)
    work = work[work["_source_no"] != ""].copy()
    work = work[work["客家語"].map(safe_text) != "此腔無此詞條"].copy()
    work["_lex_source_no"] = work["_source_no"].map(lex_source_no)
    work["_example_order"] = work["_source_no"].map(example_order)

    complete = work[work[status_col].map(safe_text) == "完成"].copy()
    if complete.empty:
        raise ValueError(f"沒有『{status_col}=完成』的資料")

    # Hard checks: a source ID must represent exactly one source row.
    dup_source = work[work["_source_no"].duplicated(keep=False)]
    if not dup_source.empty:
        raise ValueError(f"資料有重複編號：{dup_source['_source_no'].tolist()[:20]}")

    lex_rows: List[dict] = []
    sense_rows: List[dict] = []
    ex_rows: List[dict] = []
    conflicts: List[str] = []

    grouped = work.groupby("_lex_source_no", sort=False, dropna=False)
    for lex_id, group in grouped:
        first = group.iloc[0]
        fields = {
            "漢字": "客家語",
            "羅馬字": "客語標音",
            "華語詞義": "華語詞義",
            "分類": "分類",
        }
        for label, col in fields.items():
            vals = [safe_text(x) for x in group[col].tolist() if safe_text(x)]
            if len(set(vals)) > 1:
                conflicts.append(f"{lex_id} 的 {label} 不一致：{sorted(set(vals))}")
        if conflicts:
            continue

        hanji = safe_text(first["客家語"])
        roman = safe_text(first["客語標音"])
        if not roman:
            roman = derive_lex_romanization_from_example(
                hanji, safe_text(first["例句"]), safe_text(first[example_roman_col])
            )
            if roman:
                print(f"WARN {lex_id}: 客語標音空白，從例句保守推得 {roman!r}")
        meaning = safe_text(first["華語詞義"])
        source_category = safe_text(first["分類"])
        module = module_for_lex(level, lex_id, source_category)
        category = module.category_key
        if not all([lex_id, hanji, roman, source_category, category]):
            conflicts.append(f"{lex_id} 詞目必要欄位缺失")
            continue

        sense_id = f"{lex_id}-1"
        lex_rows.append({
            "詞目id": lex_id,
            "詞目類型": "",
            "漢字": hanji,
            "羅馬字": roman,
            "分類": category,
            "原分類": source_category,
            "module_id": module.module_id,
            "module_name": module.name,
            "medal": module.medal,
            "lesson_id": f"lesson{module.lesson_order}",
            "羅馬字音檔檔名": source_audio_basename(first, "詞彙音檔") or audio_filename(dialect, level, lex_id, "word"),
            "難度": 1,
            "來源編號": lex_id,
        })
        sense_rows.append({
            "詞目id": lex_id,
            "義項id": sense_id,
            "詞性": pos_text(first),
            "解說": meaning,
        })

        example_group = group[group[status_col].map(safe_text) == "完成"].copy()
        for _, row in example_group.sort_values("_example_order").iterrows():
            source_no = safe_text(row["_source_no"])
            ex_hanji = safe_text(row["例句"])
            ex_roman = safe_text(row[example_roman_col])
            mandarin = safe_text(row["翻譯"])
            if not all([ex_hanji, ex_roman, mandarin]):
                conflicts.append(f"{source_no} 完成狀態但例句/拼音/翻譯有空值")
                continue
            ex_rows.append({
                "詞目id": lex_id,
                "義項id": sense_id,
                "例句順序": int(row["_example_order"]),
                "漢字": ex_hanji,
                "羅馬字": ex_roman,
                "華語": mandarin,
                "音檔檔名": source_audio_basename(row, "例句音檔") or audio_filename(dialect, level, source_no, "sentence"),
                "來源例句id": source_no,
            })

    if conflicts:
        raise ValueError("資料一致性檢查失敗：\n- " + "\n- ".join(conflicts[:50]))

    lex_df = pd.DataFrame(lex_rows)
    sense_df = pd.DataFrame(sense_rows)
    ex_df = pd.DataFrame(ex_rows)

    modules = modules_for_level(level)
    categories = [m.category_key for m in modules]
    lesson_map = planned_lesson_map(level)

    # Hard validation against the approved 2026-09-23 module plan. Counts are
    # unique lex items, matching the planning workbook. This catches any rule
    # gap/overlap before eight question builders fan the data out.
    actual_counts = lex_df["分類"].value_counts().to_dict()
    count_errors = []
    for m in modules:
        actual = int(actual_counts.get(m.category_key, 0))
        expected = m.expected_hailu if dialect == "hailu" else m.expected_sixian
        if expected is not None and actual != expected:
            count_errors.append(
                f"{m.module_id} {m.name}: expected={expected}, actual={actual}"
            )
    unexpected = sorted(set(actual_counts) - set(categories))
    if unexpected:
        count_errors.append(f"unexpected modules: {unexpected}")
    if count_errors:
        print("WARN 關卡規劃題數與目前來源檔有差異（不丟題，依規則保留）：")
        for message in count_errors:
            print(f"  - {message}")

    profile = {
        "schema_version": 2,
        "module_plan_version": "2026-09-23",
        "dialect": dialect,
        "dialect_name": dialect_name(dialect),
        "level": level,
        "level_name": level_zh(level),
        "example_romanization_column": example_roman_col,
        "source_rows": int(len(df)),
        "eligible_source_rows": int(len(work)),
        "complete_rows": int(len(complete)),
        "lex_count": int(len(lex_df)),
        "sense_count": int(len(sense_df)),
        "example_count": int(len(ex_df)),
        "categories": categories,
        "category_map": {level_zh(level): categories},
        "lesson_map": lesson_map,
        "modules": module_metadata(level),
        "module_lex_counts": {m.category_key: int(actual_counts.get(m.category_key, 0)) for m in modules},
        "module_count_warnings": count_errors,
    }
    return lex_df, sense_df, ex_df, profile


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dialect", choices=sorted(DIALECTS), default="hailu")
    ap.add_argument("--level", choices=sorted(LEVELS), default="basic")
    ap.add_argument("--input", default="")
    args = ap.parse_args()

    source = Path(args.input).expanduser().resolve() if args.input else find_input(args.dialect, args.level)
    out_dir = ROOT / "generated" / args.dialect / args.level
    out_dir.mkdir(parents=True, exist_ok=True)
    out_ods = out_dir / "hakka_normalized.ods"
    profile_path = out_dir / "profile.json"
    lesson_map_path = out_dir / "lesson_map.json"
    module_plan_path = out_dir / "module_plan.json"

    raw = pd.read_excel(source, sheet_name="題庫", dtype=object, engine="openpyxl")
    lex_df, sense_df, ex_df, profile = build_frames(raw, args.dialect, args.level)

    with pd.ExcelWriter(out_ods, engine="odf") as writer:
        lex_df.to_excel(writer, sheet_name="詞目", index=False)
        sense_df.to_excel(writer, sheet_name="義項", index=False)
        ex_df.to_excel(writer, sheet_name="例句", index=False)

    profile_path.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
    lesson_map_path.write_text(json.dumps(profile["lesson_map"], ensure_ascii=False, indent=2), encoding="utf-8")
    module_plan_path.write_text(json.dumps(profile["modules"], ensure_ascii=False, indent=2), encoding="utf-8")
    ACTIVE_PROFILE_FILE.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")

    print(f"OK source: {source}")
    print(f"OK ODS: {out_ods}")
    print(f"OK profile: {profile_path}")
    print(f"OK lesson map: {lesson_map_path}")
    print(f"OK module plan: {module_plan_path}")
    print(f"詞目 {len(lex_df)} / 義項 {len(sense_df)} / 例句 {len(ex_df)}")
    for c, lesson in profile["lesson_map"].items():
        print(f"  {c} -> lesson{lesson}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
