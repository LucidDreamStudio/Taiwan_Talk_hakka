#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations
import argparse, os, subprocess, sys
from pathlib import Path
from hakka_common import ROOT, DIALECTS, LEVELS


def run(cmd, env):
    print('\n$', ' '.join(map(str,cmd)))
    subprocess.run([str(x) for x in cmd], check=True, env=env, cwd=ROOT)


def main():
    ap=argparse.ArgumentParser(description='Upload all Hakka question types to Firestore')
    ap.add_argument('--dialect',choices=sorted(DIALECTS),default='hailu')
    ap.add_argument('--level',choices=sorted(LEVELS),default='basic')
    ap.add_argument('--service-account',default=os.environ.get('GOOGLE_APPLICATION_CREDENTIALS','taiwan-talk-firebase-adminsdk-fbsvc-d98423a0c5.json'))
    ap.add_argument('--write',action='store_true',help='不加此參數時一律 dry-run')
    args=ap.parse_args()

    gen=ROOT/'generated'/args.dialect/args.level
    csvroot=gen/'csv'; profile=gen/'profile.json'; lesson=gen/'lesson_map.json'
    words=gen/'words_audio_manifest.json'; sent=gen/'sentence_audio_manifest.json'
    required=[csvroot,profile,lesson,words,sent]
    missing=[str(p) for p in required if not p.exists()]
    if missing: raise SystemExit('缺少必要檔案：\n'+'\n'.join(missing))

    sa=Path(args.service_account).expanduser()
    if not sa.is_absolute(): sa=ROOT/sa
    if args.write and not sa.exists():
        raise SystemExit(f'找不到 service account：{sa}')

    env=os.environ.copy(); env['HAKKA_PROFILE_PATH']=str(profile); env['HAKKA_DIALECT']=args.dialect; env['HAKKA_LEVEL']=args.level
    common=['--service-account',sa,'--lesson-map',lesson,'--bank-root','hakka_lesson',
            '--language-key','hakka','--language-code','hak-TW','--language-name','客語',
            '--admin-index-collection',f'question_admin_index_v1_hakka_{args.dialect}',
            '--lesson-index-collection',f'question_admin_lesson_index_v1_hakka_{args.dialect}',
            '--catalog-collection',f'question_admin_catalog_v1_hakka_{args.dialect}']
    dry=[] if args.write else ['--dry-run']
    jobs=[
      ('upload_afc_by_cat.py',['--src-root',csvroot/'afc','--sentence-audio-manifest',sent,'--word-audio-manifest',words]),
      ('upload_listen_choice_by_cat.py',['--src-root',csvroot/'listen','--word-audio-manifest',words]),
      ('upload_mcq_by_cat.py',['--src-root',csvroot/'mcq','--audio-manifest',sent]),
      ('upload_quad_pack_by_cat.py',['--src-root',csvroot/'quads','--word-audio-manifest',words]),
      ('upload_speak_by_cat.py',['--src-root',csvroot/'speak','--sentence-audio-manifest',sent,'--word-audio-manifest',words]),
      ('upload_typein_by_cat.py',['--src-root',csvroot/'typein','--sentence-audio-manifest',sent,'--word-audio-manifest',words]),
      ('upload_wordtile_by_cat.py',['--src-root',csvroot/'wordtile','--audio-manifest',sent]),
    ]
    for script, extra in jobs:
        run([sys.executable,ROOT/script,*extra,*common,*dry],env)

    # ThemeBank uploader predates the shared admin-index arguments.
    run([sys.executable,ROOT/'upload_theme_bank.py','--service-account',sa,'--src-root',csvroot/'theme_bank',
         '--sentence-audio-manifest',sent,'--word-audio-manifest',words,*dry],env)
    print('\nOK upload finished.' if args.write else '\nOK dry-run finished. No Firestore writes were made.')

if __name__=='__main__': main()
