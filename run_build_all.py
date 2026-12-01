#!/usr/bin/env python3
# -*- coding: utf-8 -*-
from __future__ import annotations
import argparse, os, shutil, subprocess, sys
from pathlib import Path
from hakka_common import ROOT, DIALECTS, LEVELS


def run(cmd, *, env=None, cwd=None):
    print('\n$', ' '.join(map(str,cmd)))
    subprocess.run([str(x) for x in cmd], check=True, env=env, cwd=cwd)


def main():
    ap=argparse.ArgumentParser(description='Prepare + build all Hakka question CSVs')
    ap.add_argument('--dialect',choices=sorted(DIALECTS),default='hailu')
    ap.add_argument('--level',choices=sorted(LEVELS),default='basic')
    args=ap.parse_args()

    # WordTile keeps the production dependency used by the Hakka script.
    try:
        import jieba  # noqa
    except Exception:
        raise SystemExit('缺少 jieba。先執行：python -m pip install -r requirements.txt')

    run([sys.executable, ROOT/'prepare_hakka_dataset.py','--dialect',args.dialect,'--level',args.level])
    gen=ROOT/'generated'/args.dialect/args.level
    ods=gen/'hakka_normalized.ods'
    profile=gen/'profile.json'
    csvroot=gen/'csv'
    if csvroot.exists(): shutil.rmtree(csvroot)
    csvroot.mkdir(parents=True)

    env=os.environ.copy()
    env['HAKKA_PROFILE_PATH']=str(profile)
    env['HAKKA_DIALECT']=args.dialect
    env['HAKKA_LEVEL']=args.level

    # AFC has no --out flag, so run it from csvroot where it creates ./afc.
    run([sys.executable, ROOT/'build_afc_csvs.py','--input',ods],env=env,cwd=csvroot)
    jobs=[
      ('build_listen_choice_csvs.py',['--input',ods,'--out',csvroot/'listen']),
      ('build_mcq_csvs.py',['--input',ods,'--out',csvroot/'mcq']),
      ('build_quads.py',['--input',ods,'--out',csvroot/'quads']),
      ('build_speaking_csvs.py',['--input',ods,'--out',csvroot/'speak']),
      ('build_theme_bank_csvs.py',['--input-ods',ods,'--out-root',csvroot/'theme_bank']),
      ('build_typein_csvs.py',['--input',ods,'--out',csvroot/'typein']),
      ('build_wordtile_csvs.py',['--input',ods,'--out',csvroot/'wordtile']),
    ]
    for script, extra in jobs:
        run([sys.executable,ROOT/script,*extra],env=env,cwd=ROOT)
    print(f'\nOK all CSV: {csvroot}')

if __name__=='__main__': main()
