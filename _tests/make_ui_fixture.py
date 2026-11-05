"""Disposable audible fixture, never derived from personal media or listening history."""
import json
import math
import struct
import sys
import wave
from pathlib import Path

target=Path(sys.argv[1]).resolve()
root=target/'media';data=target/'data';wiki=target/'wiki'
for directory in (root,data,wiki):directory.mkdir(parents=True,exist_ok=True)
index={}
for number,title in enumerate(('Quiet main 日本語 — a long title to check the player layout','Second layer — independent controls')):
    path=root/'Fixture Creator'/f'{title}.wav';path.parent.mkdir(parents=True,exist_ok=True)
    with wave.open(str(path),'wb') as audio:
        audio.setnchannels(2);audio.setsampwidth(2);audio.setframerate(8000)
        cycle=b''.join(struct.pack('<hh',int(160*math.sin(2*math.pi*(200+number*40)*i/8000)),int(120*math.sin(2*math.pi*(200+number*40)*i/8000))) for i in range(8000))
        for _ in range(180):audio.writeframes(cycle)
    index[path.relative_to(root).as_posix()]={'creator':'Fixture Creator','durationSec':180,'channels':2,'tags':['test'],'_sig':f'{path.stat().st_size}:{int(path.stat().st_mtime)}'}
(wiki/'audio_index.json').write_text(json.dumps(index,ensure_ascii=False),encoding='utf-8')
(data/'progress.json').write_text('{}',encoding='utf-8')
(data/'reviews.json').write_text('{}',encoding='utf-8')
print(json.dumps({'root':str(root),'data':str(data),'wiki':str(wiki),'ids':list(index)},ensure_ascii=False))
