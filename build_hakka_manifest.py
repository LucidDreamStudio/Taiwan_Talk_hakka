#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
build_hakka_manifest.py

用途：
    由現有 Hakka Firestore 題庫建立 persistent manifest。

來源：
    hakka_lesson/{dialect}/lessons/{lesson_id}/{question_type}/{question_id}

輸出：
    hakka_lesson/{dialect}/manifests/{lesson_id}

規則：
    - dialect: sixian / hailu
    - lesson 預設 lesson1 ~ lesson37
    - 只收 published == True
    - 客語沒有 difficulty，不建立 by_difficulty
    - 不包含 speakMCQ
    - 預設 DRY-RUN；加 --commit 才真正寫 Firestore
"""

from __future__ import annotations

import argparse
import os
from typing import Dict, List

import firebase_admin
from firebase_admin import credentials
from firebase_admin import firestore


HAKKA_BANK_ROOT = "hakka_lesson"

SUPPORTED_DIALECTS = (
    "sixian",
    "hailu",
)

HAKKA_KINDS = (
    "wordtile",
    "mcq",
    "audio_fill_choice",
    "listen_choice",
    "quad_pack",
    "speak",
    "typein",
)


def init_firebase(credentials_path: str | None):
    if firebase_admin._apps:
        return

    if credentials_path:
        cred = credentials.Certificate(
            os.path.expanduser(credentials_path)
        )
        firebase_admin.initialize_app(cred)
    else:
        firebase_admin.initialize_app()


def normalize_dialects(value: str) -> List[str]:
    value = (value or "all").strip().lower()

    if value == "all":
        return list(SUPPORTED_DIALECTS)

    if value not in SUPPORTED_DIALECTS:
        raise ValueError(
            f"invalid dialect: {value}; "
            f"allowed: all, {', '.join(SUPPORTED_DIALECTS)}"
        )

    return [value]


def lesson_ids(start: int, end: int) -> List[str]:
    if start < 1:
        raise ValueError("--start must be >= 1")

    if end < start:
        raise ValueError("--end must be >= --start")

    return [
        f"lesson{i}"
        for i in range(start, end + 1)
    ]


def lesson_ref(
    db,
    dialect: str,
    lesson_id: str,
):
    return (
        db.collection(HAKKA_BANK_ROOT)
        .document(dialect)
        .collection("lessons")
        .document(lesson_id)
    )


def manifest_ref(
    db,
    dialect: str,
    lesson_id: str,
):
    return (
        db.collection(HAKKA_BANK_ROOT)
        .document(dialect)
        .collection("manifests")
        .document(lesson_id)
    )


def scan_published_qids(
    db,
    dialect: str,
    lesson_id: str,
    kind: str,
) -> List[str]:
    query = (
        lesson_ref(
            db,
            dialect,
            lesson_id,
        )
        .collection(kind)
        .where(
            "published",
            "==",
            True,
        )
    )

    qids = [
        str(snap.id)
        for snap in query.stream()
        if str(snap.id)
    ]

    return sorted(
        set(qids)
    )


def build_one_manifest(
    db,
    dialect: str,
    lesson_id: str,
) -> Dict:
    manifest: Dict = {}

    counts: Dict[str, int] = {}
    total = 0

    for kind in HAKKA_KINDS:
        qids = scan_published_qids(
            db,
            dialect,
            lesson_id,
            kind,
        )

        manifest[kind] = {
            "all": qids,
        }

        counts[kind] = len(qids)
        total += len(qids)

    manifest["_meta"] = {
        "schema_version": 1,
        "language": "hakka",
        "dialect": dialect,
        "lesson_id": lesson_id,
        "source_root": HAKKA_BANK_ROOT,
        "counts": counts,
        "total": total,
        "has_difficulty": False,
        "kinds": list(HAKKA_KINDS),
    }

    return manifest


def main():
    parser = argparse.ArgumentParser(
        description=(
            "Build Firestore manifests for Hakka lessons."
        )
    )

    parser.add_argument(
        "--credentials",
        default=None,
        help=(
            "Firebase service-account JSON path. "
            "If omitted, uses GOOGLE_APPLICATION_CREDENTIALS / ADC."
        ),
    )

    parser.add_argument(
        "--dialect",
        choices=[
            "all",
            "sixian",
            "hailu",
        ],
        default="all",
        help="Which Hakka dialect to build.",
    )

    parser.add_argument(
        "--start",
        type=int,
        default=1,
        help="First lesson number. Default: 1",
    )

    parser.add_argument(
        "--end",
        type=int,
        default=37,
        help="Last lesson number. Default: 37",
    )

    parser.add_argument(
        "--commit",
        action="store_true",
        help=(
            "Actually write manifests to Firestore. "
            "Without this flag, only dry-run."
        ),
    )

    parser.add_argument(
        "--write-empty",
        action="store_true",
        help=(
            "Also write manifests whose total question count is 0. "
            "Default: skip empty lessons."
        ),
    )

    args = parser.parse_args()

    init_firebase(
        args.credentials
    )

    db = firestore.client()

    dialects = normalize_dialects(
        args.dialect
    )

    lessons = lesson_ids(
        args.start,
        args.end,
    )

    print("=" * 72)
    print("Hakka Manifest Builder")
    print("=" * 72)
    print(
        f"dialects = {dialects}"
    )
    print(
        f"lessons  = lesson{args.start} ~ lesson{args.end}"
    )
    print(
        f"mode     = {'COMMIT' if args.commit else 'DRY-RUN'}"
    )
    print()

    built = 0
    skipped_empty = 0
    grand_total = 0

    for dialect in dialects:
        print(
            f"\n### dialect={dialect}"
        )

        for lesson_id in lessons:
            manifest = build_one_manifest(
                db,
                dialect,
                lesson_id,
            )

            meta = manifest["_meta"]
            total = int(
                meta["total"]
            )

            if (
                total <= 0
                and not args.write_empty
            ):
                skipped_empty += 1
                print(
                    f"⚪ {dialect}/{lesson_id}: "
                    "0 questions -> skip"
                )
                continue

            counts_text = ", ".join(
                f"{kind}={count}"
                for kind, count
                in meta["counts"].items()
                if count > 0
            )

            print(
                f"✅ {dialect}/{lesson_id}: "
                f"total={total}"
                + (
                    f" [{counts_text}]"
                    if counts_text
                    else ""
                )
            )

            if args.commit:
                manifest_ref(
                    db,
                    dialect,
                    lesson_id,
                ).set(
                    {
                        **manifest,
                        "updated_at":
                            firestore.SERVER_TIMESTAMP,
                    },
                    merge=False,
                )

            built += 1
            grand_total += total

    print()
    print("=" * 72)
    print(
        f"manifest docs = {built}"
    )
    print(
        f"question refs = {grand_total}"
    )
    print(
        f"empty skipped = {skipped_empty}"
    )

    if not args.commit:
        print()
        print(
            "DRY-RUN：沒有寫入 Firestore。"
        )
        print(
            "確認輸出後，加 --commit 才會真正建立 manifest。"
        )

    print("=" * 72)


if __name__ == "__main__":
    main()
