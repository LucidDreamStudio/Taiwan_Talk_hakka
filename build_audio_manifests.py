#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Build local Hakka audio manifests from uploaded-map metadata or local files.

If --base-url is omitted, local-only entries are emitted with filename but empty URL/GS.
Normally upload_hakka_audio.py is used instead, which writes complete manifests.
"""
from __future__ import annotations
import argparse, json
from pathlib import Path
from urllib.parse import quote
from hakka_common import ROOT, DIALECTS, LEVELS, normalize_source_no, safe_text


def scan(folder: Path, base_url: str = ""):
    result = {}
    for p in sorted(folder.glob("*.mp3")):
        stem = p.stem
        entry = {"filename": p.name, "gs": "", "url": ""}
        if base_url:
            entry["url"] = base_url.rstrip("/") + "/" + quote(p.name)
        result[stem] = entry
    return result


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--dialect',choices=sorted(DIALECTS),default='hailu')
    ap.add_argument('--level',choices=sorted(LEVELS),default='basic')
    ap.add_argument('--base-url',default='')
    args=ap.parse_args()
    base=ROOT/'audio'/args.dialect/args.level
    out=ROOT/'generated'/args.dialect/args.level
    out.mkdir(parents=True,exist_ok=True)
    manifests=[('words',base/'words',out/'words_audio_manifest.json'),('sentences',base/'sentences',out/'sentence_audio_manifest.json')]
    for _,folder,path in manifests:
        data=scan(folder,args.base_url)
        path.write_text(json.dumps(data,ensure_ascii=False,indent=2),encoding='utf-8')
        print(f'{path}: {len(data)}')
if __name__=='__main__': main()
