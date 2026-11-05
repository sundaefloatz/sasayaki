#!/usr/bin/env python3
"""migrate_index.py -- after reorganize_works.py moved works into per-work subfolders, re-key
_wiki/audio_index.json from 'creator\\file.ext' to 'creator\\workbase\\file.ext' (no re-analysis).
Drops entries whose file is truly gone. DLsite + already-nested keys are left as-is."""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import paths
from reorganize_works import work_base

ROOT = paths.ROOT
SEP = os.sep

p = os.path.join(paths.WIKI, "audio_index.json")
idx = json.load(open(p, encoding="utf-8"))
new, moved, same, gone = {}, 0, 0, 0
for key, v in idx.items():
    parts = key.replace("/", "\\").split("\\")
    if len(parts) == 2 and parts[0].lower() != "dlsite":
        creator, fname = parts
        nk = creator + "\\" + work_base(fname) + "\\" + fname
        if os.path.exists(os.path.join(ROOT, nk)):
            new[nk] = v; moved += 1
        elif os.path.exists(os.path.join(ROOT, key)):
            new[key] = v; same += 1
        else:
            gone += 1
    else:
        if os.path.exists(os.path.join(ROOT, key.replace("/", "\\"))):
            new[key] = v; same += 1
        else:
            gone += 1
json.dump(new, open(p, "w", encoding="utf-8"), ensure_ascii=False)
print(f"migrated audio_index: {moved} re-keyed to subfolders, {same} unchanged, {gone} dropped (file gone) -> {len(new)} total")
