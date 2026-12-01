#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Validate local Hakka MP3 folders against normalized question data."""
from __future__ import annotations
import argparse, json
from pathlib import Path
import pandas as pd
from hakka_common import ROOT, DIALECTS, LEVELS


def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--dialect',choices=sorted(DIALECTS),default='hailu')
    ap.add_argument('--level',choices=sorted(LEVELS),default='basic')
    ap.add_argument('--allow-extra',action='store_true',help='額外 MP3 不視為錯誤')
    args=ap.parse_args()

    gen=ROOT/'generated'/args.dialect/args.level
    ods=gen/'hakka_normalized.ods'
    if not ods.exists():
        raise FileNotFoundError(f'找不到 {ods}；先執行 prepare_hakka_dataset.py')
    lex=pd.read_excel(ods,sheet_name='詞目',engine='odf',dtype=str).fillna('')
    ex=pd.read_excel(ods,sheet_name='例句',engine='odf',dtype=str).fillna('')
    expected_words=set(x.strip() for x in lex['羅馬字音檔檔名'] if x.strip())
    expected_sent=set(x.strip() for x in ex['音檔檔名'] if x.strip())

    base=ROOT/'audio'/args.dialect/args.level
    actual_words=set(p.name for p in (base/'words').glob('*.mp3'))
    actual_sent=set(p.name for p in (base/'sentences').glob('*.mp3'))

    report={
      'dialect':args.dialect,'level':args.level,
      'expected_words':len(expected_words),'actual_words':len(actual_words),
      'missing_words':sorted(expected_words-actual_words),
      'extra_words':sorted(actual_words-expected_words),
      'expected_sentences':len(expected_sent),'actual_sentences':len(actual_sent),
      'missing_sentences':sorted(expected_sent-actual_sent),
      'extra_sentences':sorted(actual_sent-expected_sent),
    }
    out=gen/'audio_validation.json'
    out.write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding='utf-8')
    print(f"詞彙：expected={len(expected_words)} actual={len(actual_words)} missing={len(report['missing_words'])} extra={len(report['extra_words'])}")
    print(f"例句：expected={len(expected_sent)} actual={len(actual_sent)} missing={len(report['missing_sentences'])} extra={len(report['extra_sentences'])}")
    print(f'報告：{out}')
    if report['missing_words'] or report['missing_sentences']:
        print('ERROR: 有必要音檔缺失，停止。')
        raise SystemExit(2)
    if not args.allow_extra and (report['extra_words'] or report['extra_sentences']):
        print('ERROR: 有額外 MP3；確認後可加 --allow-extra。')
        raise SystemExit(3)
    print('OK: 音檔名稱與題庫完全對上。')

if __name__=='__main__': main()
