#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Upload Hakka MP3 files to Firebase Storage and write URL manifests.

Storage layout:
  audio/hakka/{dialect}/{level}/words/<filename>.mp3
  audio/hakka/{dialect}/{level}/sentences/<filename>.mp3
"""
from __future__ import annotations

import argparse
import json
import os
import uuid
from pathlib import Path
from urllib.parse import quote

try:
    import firebase_admin
    from firebase_admin import credentials, storage
except ImportError:  # allow --help / --dry-run before dependencies are installed
    firebase_admin = None
    credentials = None
    storage = None

from hakka_common import ROOT, DIALECTS, LEVELS

DEFAULT_BUCKET = "taiwan-talk.firebasestorage.app"
DEFAULT_SERVICE_ACCOUNT = "taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json"


def ensure_app(service_account: str, bucket: str):
    if firebase_admin is None:
        raise RuntimeError("尚未安裝 firebase-admin；請先執行 python3 -m pip install -r requirements.txt")
    if not firebase_admin._apps:
        firebase_admin.initialize_app(credentials.Certificate(service_account), {"storageBucket": bucket})
    return storage.bucket()


def download_url(bucket_name: str, object_name: str, token: str) -> str:
    return (
        f"https://firebasestorage.googleapis.com/v0/b/{bucket_name}/o/"
        f"{quote(object_name, safe='')}?alt=media&token={token}"
    )


def upload_folder(bucket, local_folder: Path, remote_prefix: str, *, force: bool, dry_run: bool):
    manifest = {}
    files = sorted(local_folder.glob("*.mp3"))
    for i, path in enumerate(files, 1):
        object_name = f"{remote_prefix}/{path.name}"
        blob = bucket.blob(object_name)
        token = ""
        exists = False
        if not dry_run:
            exists = blob.exists()
            if exists:
                blob.reload()
                token = (blob.metadata or {}).get("firebaseStorageDownloadTokens", "")
            if force or not exists:
                token = token or str(uuid.uuid4())
                blob.metadata = {**(blob.metadata or {}), "firebaseStorageDownloadTokens": token}
                blob.upload_from_filename(str(path), content_type="audio/mpeg")
                blob.patch()
            elif not token:
                token = str(uuid.uuid4())
                blob.metadata = {**(blob.metadata or {}), "firebaseStorageDownloadTokens": token}
                blob.patch()
        else:
            token = "DRY_RUN"

        entry = {
            "gs": f"gs://{bucket.name}/{object_name}",
            "url": "" if dry_run else download_url(bucket.name, object_name, token),
            "filename": path.name,
        }
        manifest[path.stem] = entry
        print(f"[{i}/{len(files)}] {'DRY' if dry_run else 'OK '} {path.name}")
    return manifest


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dialect", choices=sorted(DIALECTS), default="hailu")
    ap.add_argument("--level", choices=sorted(LEVELS), default="basic")
    ap.add_argument("--service-account", default=os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", DEFAULT_SERVICE_ACCOUNT))
    ap.add_argument("--bucket", default=DEFAULT_BUCKET)
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    base = ROOT / "audio" / args.dialect / args.level
    words = base / "words"
    sentences = base / "sentences"
    if not words.exists() or not sentences.exists():
        raise FileNotFoundError(f"音檔資料夾不存在：{base}")

    if args.dry_run:
        class DummyBucket:
            name = args.bucket
            def blob(self, name):
                raise RuntimeError("dry-run should not touch blob")
        # use a tiny proxy because upload_folder does not touch blob in dry run after construction;
        # give it a blob method returning a dummy object.
        class DummyBlob: pass
        class DummyBucket2:
            name=args.bucket
            def blob(self,name): return DummyBlob()
        bucket=DummyBucket2()
    else:
        service = Path(args.service_account).expanduser()
        if not service.exists():
            raise FileNotFoundError(
                f"找不到 service account：{service}\n"
                "把原客語腳本使用的 JSON 複製到本資料夾，或設定 GOOGLE_APPLICATION_CREDENTIALS。"
            )
        bucket = ensure_app(str(service), args.bucket)

    remote_base = f"audio/hakka/{args.dialect}/{args.level}"
    word_manifest = upload_folder(bucket, words, f"{remote_base}/words", force=args.force, dry_run=args.dry_run)
    sentence_manifest = upload_folder(bucket, sentences, f"{remote_base}/sentences", force=args.force, dry_run=args.dry_run)

    out = ROOT / "generated" / args.dialect / args.level
    out.mkdir(parents=True, exist_ok=True)
    (out / "words_audio_manifest.json").write_text(json.dumps(word_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (out / "sentence_audio_manifest.json").write_text(json.dumps(sentence_manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"words manifest: {len(word_manifest)}")
    print(f"sentences manifest: {len(sentence_manifest)}")

if __name__ == "__main__":
    main()
