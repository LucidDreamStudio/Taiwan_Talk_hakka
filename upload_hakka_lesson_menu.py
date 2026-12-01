#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Hakka 主題 / 階級清單上傳工具

Firestore：

/hakka_lesson/lesson_list/_levels/basic
/hakka_lesson/lesson_list/_levels/elementary
/hakka_lesson/lesson_list/_levels/intermediate

/hakka_lesson/lesson_list/lesson1/_meta
...
/hakka_lesson/lesson_list/lesson37/_meta

設計原則：
- 客語 lesson_id 持續累加，不因階級重置。
- 階級由 Firestore _levels 決定，不讓前端依 lesson 編號推算。
- opened 控制該階級目前是否對 App 開放。
- enabled 控制該資料是否仍啟用。
- lesson _meta 以 level_id 指向階級設定。

目前：
basic        基礎級   lesson1~6    opened=True
elementary   初級     lesson7~16   opened=True
intermediate 中級     lesson17~37  opened=True

未來新增更高階：
lesson38 往後繼續新增，並新增新的 _levels/{level_id} 文件即可。

使用：
  # 預覽
  python3 upload_hakka_lesson_menu.py

  # 正式寫入
  python3 upload_hakka_lesson_menu.py --write

  # 指定 Firebase service account
  python3 upload_hakka_lesson_menu.py \
      --service-account /path/to/service-account.json \
      --write
"""

import argparse
import os

import firebase_admin
from firebase_admin import credentials, firestore


DEFAULT_SERVICE_ACCOUNT = "taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json"


LEVELS = [
    {
        "level_id": "basic",
        "level_name": "基礎級",
        "level_order": 1,
        "rank_id": "bronze",
        "rank_name": "銅牌",
        "opened": True,
        "enabled": True,
    },
    {
        "level_id": "elementary",
        "level_name": "初級",
        "level_order": 2,
        "rank_id": "silver",
        "rank_name": "銀牌",
        "opened": True,
        "enabled": True,
    },
    {
        "level_id": "intermediate",
        "level_name": "中級",
        "level_order": 3,
        "rank_id": "gold",
        "rank_name": "金牌",
        "opened": True,
        "enabled": True,
    },
]


LESSON_TITLES = [
    # basic
    ("lesson1",  "basic", "我怎麼了？"),
    ("lesson2",  "basic", "動一動，出發！"),
    ("lesson3",  "basic", "形容自然觀察室"),
    ("lesson4",  "basic", "大家來作伴"),
    ("lesson5",  "basic", "屋下大小事"),
    ("lesson6",  "basic", "上課了，幾點？"),

    # elementary
    ("lesson7",  "elementary", "身體心情說一說"),
    ("lesson8",  "elementary", "動作表達挑戰站"),
    ("lesson9",  "elementary", "怎麼形容才對？"),
    ("lesson10", "elementary", "人際互動交流所"),
    ("lesson11", "elementary", "生活大小事"),
    ("lesson12", "elementary", "城市變化任務隊"),
    ("lesson13", "elementary", "自然文化觀察室"),
    ("lesson14", "elementary", "工作、金錢與數字"),
    ("lesson15", "elementary", "校園裡怎麼說"),
    ("lesson16", "elementary", "時間地點說清楚"),

    # intermediate
    ("lesson17", "intermediate", "人體健康診察室"),
    ("lesson18", "intermediate", "心裡在想什麼？"),
    ("lesson19", "intermediate", "手腳動起來"),
    ("lesson20", "intermediate", "進階動作任務站"),
    ("lesson21", "intermediate", "居家你我他"),
    ("lesson22", "intermediate", "生活裡的小眉角"),
    ("lesson23", "intermediate", "怎麼形容人？"),
    ("lesson24", "intermediate", "怎麼形容事？"),
    ("lesson25", "intermediate", "抽象概念推理所"),
    ("lesson26", "intermediate", "人際往來交流局"),
    ("lesson27", "intermediate", "社會行為觀察局"),
    ("lesson28", "intermediate", "時間、狀態與生命"),
    ("lesson29", "intermediate", "情境說得更精準"),
    ("lesson30", "intermediate", "上班賺錢去"),
    ("lesson31", "intermediate", "工作上的大小事"),
    ("lesson32", "intermediate", "學習有一套"),
    ("lesson33", "intermediate", "藝文生活趣"),
    ("lesson34", "intermediate", "自然變化觀察站"),
    ("lesson35", "intermediate", "規則與數字"),
    ("lesson36", "intermediate", "交通數量行動站"),
    ("lesson37", "intermediate", "節慶裡的數字"),
]


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--service-account",
        default=DEFAULT_SERVICE_ACCOUNT,
        help="Firebase service account JSON 路徑",
    )
    parser.add_argument(
        "--write",
        action="store_true",
        help="正式寫入 Firestore；沒加時為 dry-run",
    )
    return parser.parse_args()


def build_lessons():
    level_map = {
        x["level_id"]: x
        for x in LEVELS
    }

    lessons = []

    for order_index, (lesson_id, level_id, title) in enumerate(
        LESSON_TITLES,
        start=1,
    ):
        level = level_map[level_id]

        lessons.append(
            {
                "lesson_id": lesson_id,
                "order_index": order_index,
                "title": title,

                # 舊前端 / 舊 API 相容欄位
                "category_zh": level["level_name"],

                # 新客語階級欄位
                "level_id": level["level_id"],
                "level_name": level["level_name"],
                "level_order": level["level_order"],
                "rank_id": level["rank_id"],
                "rank_name": level["rank_name"],

                "enabled": True,
            }
        )

    return lessons


LESSONS = build_lessons()


def validate():
    assert len(LESSONS) == 37

    ids = [x["lesson_id"] for x in LESSONS]
    expected = [f"lesson{i}" for i in range(1, 38)]
    assert ids == expected, f"lesson_id 不連續：{ids}"

    level_ids = {x["level_id"] for x in LEVELS}
    for lesson in LESSONS:
        assert lesson["level_id"] in level_ids


def init_db(service_account_path):
    if firebase_admin._apps:
        return firestore.client()

    if service_account_path and os.path.exists(service_account_path):
        cred = credentials.Certificate(service_account_path)
        firebase_admin.initialize_app(cred)
    else:
        firebase_admin.initialize_app()

    return firestore.client()


def print_preview():
    print("\n=== Hakka Levels ===")

    for level in LEVELS:
        print(
            f'{level["level_order"]}. '
            f'{level["level_id"]} / {level["level_name"]} / '
            f'rank={level["rank_id"]} / opened={level["opened"]}'
        )

    print("\n=== Hakka Lessons ===")

    for lesson in LESSONS:
        print(
            f'{lesson["lesson_id"]:>8}  '
            f'{lesson["level_id"]:<12}  '
            f'{lesson["title"]}'
        )

    print("\nFirestore:")
    print("  /hakka_lesson/lesson_list/_levels/{level_id}")
    print("  /hakka_lesson/lesson_list/{lesson_id}/_meta")


def upload(db):
    root = (
        db.collection("hakka_lesson")
        .document("lesson_list")
    )

    batch = db.batch()

    # ---------------------------------------------
    # 1. 階級設定
    # ---------------------------------------------
    levels_col = root.collection("_levels")

    for level in LEVELS:
        ref = levels_col.document(level["level_id"])
        batch.set(
            ref,
            dict(level),
            merge=False,
        )

    # ---------------------------------------------
    # 2. Lesson metadata
    # ---------------------------------------------
    for lesson in LESSONS:
        ref = (
            root.collection(lesson["lesson_id"])
            .document("_meta")
        )

        batch.set(
            ref,
            dict(lesson),
            merge=False,
        )

    # 共 40 writes，遠低於 batch 限制。
    batch.commit()


def main():
    args = parse_args()

    validate()
    print_preview()

    if not args.write:
        print("\nDRY RUN：沒有寫入 Firebase。")
        print("正式寫入：")
        print("  python3 upload_hakka_lesson_menu.py --write")
        return

    print("\n連線 Firebase...")
    db = init_db(args.service_account)

    print("寫入階級 + lesson metadata...")
    upload(db)

    print("\n✅ 完成")
    print(f"   levels  : {len(LEVELS)}")
    print(f"   lessons : {len(LESSONS)}")
    print("   root    : /hakka_lesson/lesson_list")


if __name__ == "__main__":
    main()
