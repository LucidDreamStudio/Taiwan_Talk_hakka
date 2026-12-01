#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Hakka module/lesson plan from 客語模組關卡規劃_0923.xlsx.

The official source categories remain the source-of-truth for lex/audio IDs, but
question builders receive the APP module name as 分類 so every question type is
built inside the final lesson boundary (important for Quad and split categories).
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass(frozen=True)
class Rule:
    category: int
    start: Optional[int] = None
    end: Optional[int] = None

    def matches(self, category: int, item: int) -> bool:
        if category != self.category:
            return False
        if self.start is not None and item < self.start:
            return False
        if self.end is not None and item > self.end:
            return False
        return True


@dataclass(frozen=True)
class Module:
    level: str
    medal: str
    local_order: int
    lesson_order: int
    module_id: str
    name: str
    rules: Tuple[Rule, ...]
    expected_sixian: Optional[int] = None
    expected_hailu: Optional[int] = None

    @property
    def category_key(self) -> str:
        # Keep the builder/uploader category readable in Firestore/UI.
        return self.name


def R(cat: int, start: Optional[int] = None, end: Optional[int] = None) -> Rule:
    return Rule(cat, start, end)


MODULES: Tuple[Module, ...] = (
    # Bronze / 基礎級 -> lesson1..6
    Module("basic", "銅牌", 1, 1, "銅牌-01", "我怎麼了？", (R(1), R(2), R(15), R(17)), 80, 80),
    Module("basic", "銅牌", 2, 2, "銅牌-02", "動一動，出發！", (R(3), R(4), R(11)), 76, 76),
    Module("basic", "銅牌", 3, 3, "銅牌-03", "形容自然觀察室", (R(5), R(9)), 84, 84),
    Module("basic", "銅牌", 4, 4, "銅牌-04", "大家來作伴", (R(6), R(8), R(12), R(14)), 72, 72),
    Module("basic", "銅牌", 5, 5, "銅牌-05", "屋下大小事", (R(7), R(16)), 96, 96),
    Module("basic", "銅牌", 6, 6, "銅牌-06", "上課了，幾點？", (R(13), R(18)), 75, 75),

    # Silver / 初級 -> lesson7..16
    Module("elementary", "銀牌", 1, 7, "銀牌-01", "身體心情說一說", (R(1), R(2), R(15)), 82, 82),
    Module("elementary", "銀牌", 2, 8, "銀牌-02", "動作表達挑戰站", (R(3),), 84, 84),
    Module("elementary", "銀牌", 3, 9, "銀牌-03", "怎麼形容才對？", (R(5),), 93, 93),
    Module("elementary", "銀牌", 4, 10, "銀牌-04", "人際互動交流所", (R(6),), 81, 81),
    Module("elementary", "銀牌", 5, 11, "銀牌-05", "生活大小事", (R(7),), 83, 83),
    Module("elementary", "銀牌", 6, 12, "銀牌-06", "城市變化任務隊", (R(4), R(10), R(11), R(17)), 92, 92),
    Module("elementary", "銀牌", 7, 13, "銀牌-07", "自然文化觀察室", (R(8), R(9), R(14)), 72, 72),
    Module("elementary", "銀牌", 8, 14, "銀牌-08", "工作、金錢與數字", (R(12), R(16)), 85, 85),
    Module("elementary", "銀牌", 9, 15, "銀牌-09", "校園裡怎麼說", (R(13),), 67, 67),
    Module("elementary", "銀牌", 10, 16, "銀牌-10", "時間地點說清楚", (R(18),), 101, 101),

    # Gold / 中級 -> lesson17..37
    Module("intermediate", "金牌", 1, 17, "金牌-01", "人體健康診察室", (R(1),), 83, 82),
    Module("intermediate", "金牌", 2, 18, "金牌-02", "心裡在想什麼？", (R(2),), 90, 90),
    Module("intermediate", "金牌", 3, 19, "金牌-03", "手腳動起來", (R(4, 1, 80),), 80, 80),
    Module("intermediate", "金牌", 4, 20, "金牌-04", "進階動作任務站", (R(4, 81, 160),), 80, 80),
    Module("intermediate", "金牌", 5, 21, "金牌-05", "居家你我他", (R(8, 1, 64), R(3)), 72, 71),
    Module("intermediate", "金牌", 6, 22, "金牌-06", "生活裡的小眉角", (R(8, 65, 128), R(13)), 98, 96),
    Module("intermediate", "金牌", 7, 23, "金牌-07", "怎麼形容人？", (R(9, 1, 82),), 82, 82),
    Module("intermediate", "金牌", 8, 24, "金牌-08", "怎麼形容事？", (R(9, 83, 164),), 82, 82),
    Module("intermediate", "金牌", 9, 25, "金牌-09", "抽象概念推理所", (R(9, 165, 246),), 81, 82),
    Module("intermediate", "金牌", 10, 26, "金牌-10", "人際往來交流局", (R(11, 1, 84),), 84, 84),
    Module("intermediate", "金牌", 11, 27, "金牌-11", "社會行為觀察局", (R(11, 85, 168),), 84, 84),
    Module("intermediate", "金牌", 12, 28, "金牌-12", "時間、狀態與生命", (R(12, 1, 65), R(5, 1, 18)), 83, 83),
    Module("intermediate", "金牌", 13, 29, "金牌-13", "情境說得更精準", (R(12, 66, 130), R(5, 19, 37)), 84, 84),
    Module("intermediate", "金牌", 14, 30, "金牌-14", "上班賺錢去", (R(17, 1, 76),), 76, 76),
    Module("intermediate", "金牌", 15, 31, "金牌-15", "工作上的大小事", (R(17, 77, 151),), 75, 75),
    Module("intermediate", "金牌", 16, 32, "金牌-16", "學習有一套", (R(18, 1, 76),), 76, 76),
    Module("intermediate", "金牌", 17, 33, "金牌-17", "藝文生活趣", (R(18, 77, 151),), 75, 75),
    Module("intermediate", "金牌", 18, 34, "金牌-18", "自然變化觀察站", (R(6), R(7)), 80, 81),
    Module("intermediate", "金牌", 19, 35, "金牌-19", "規則與數字", (R(10), R(16, 1, 25)), 80, 80),
    Module("intermediate", "金牌", 20, 36, "金牌-20", "交通數量行動站", (R(14), R(16, 26, 50)), 77, 77),
    Module("intermediate", "金牌", 21, 37, "金牌-21", "節慶裡的數字", (R(15), R(16, 51, 72)), 79, 79),
)


def parse_lex_id(lex_id: str) -> Tuple[int, int]:
    parts = str(lex_id).strip().split("-")
    if len(parts) < 2 or not parts[0].isdigit() or not parts[1].isdigit():
        raise ValueError(f"無法解析詞目 ID：{lex_id!r}")
    return int(parts[0]), int(parts[1])


def modules_for_level(level: str) -> List[Module]:
    return [m for m in MODULES if m.level == level]


def source_category_number(source_category: str) -> int:
    import re
    m = re.match(r"\s*(\d+)", str(source_category or "").strip())
    if not m:
        raise ValueError(f"無法解析原分類編號：{source_category!r}")
    return int(m.group(1))


def module_for_lex(level: str, lex_id: str, source_category: str) -> Module:
    # The planning workbook groups by 原主題資料夾.  shared_item_id/lex_id is
    # only used for the numeric split ranges.  Do NOT infer the source theme
    # from lex_id's first segment: the official Hailu intermediate source has
    # at least one legitimate cross-number item (8-109 stored in 6自然與景觀).
    _id_category, item = parse_lex_id(lex_id)
    category = source_category_number(source_category)
    matches = [m for m in modules_for_level(level) if any(r.matches(category, item) for r in m.rules)]
    if len(matches) != 1:
        names = [m.module_id for m in matches]
        raise ValueError(
            f"{level} {lex_id} / {source_category}: module 規則命中 {len(matches)} 個：{names}"
        )
    return matches[0]


def lesson_map(level: str) -> Dict[str, int]:
    return {m.category_key: m.lesson_order for m in modules_for_level(level)}


def module_metadata(level: str) -> List[dict]:
    rows = []
    for m in modules_for_level(level):
        rows.append({
            "medal": m.medal,
            "local_order": m.local_order,
            "lesson_order": m.lesson_order,
            "lesson_id": f"lesson{m.lesson_order}",
            "module_id": m.module_id,
            "name": m.name,
            "category_key": m.category_key,
            "expected_sixian": m.expected_sixian,
            "expected_hailu": m.expected_hailu,
            "rules": [
                {"category": r.category, "start": r.start, "end": r.end}
                for r in m.rules
            ],
        })
    return rows
