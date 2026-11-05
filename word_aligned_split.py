#AI_written
"""Derive presentation cues only from decoder word timestamps."""
import argparse, hashlib, json, math
from pathlib import Path

PUNCT=set('。！？!?、，,；;：:…')
def units(s): return sum(0 if c.isspace() else 1 for c in s)
def number(x):
    if type(x) in (int,float):
        try:value=float(x)
        except (OverflowError,ValueError):return None
        return value if math.isfinite(value) else None
    if type(x) is dict and set(x)=={'scalar_type','value'} and type(x['scalar_type']) is str and type(x['value']) in (str,int,float):
        try: value=float(x['value'])
        except (OverflowError,ValueError,TypeError): return None
        return value if math.isfinite(value) else None
    return None
def milliseconds(x):
    try:scaled=x*1000
    except (OverflowError,TypeError):return None
    if not math.isfinite(scaled):return None
    return round(scaled)

def normalize(segment):
    if type(segment) is not dict or type(segment.get('text')) is not str or len(segment['text'])>1_000_000:return 'INVALID_SEGMENT',None
    start,end=number(segment.get('start')),number(segment.get('end'))
    start_ms,end_ms=milliseconds(start),milliseconds(end)
    if start is None or end is None or start_ms is None or end_ms is None or start<0 or end<=start or start_ms>=end_ms:return 'INVALID_SEGMENT_SPAN',None
    words=segment.get('words');
    if type(words) is not list or not words:return 'WORDS_UNAVAILABLE',None
    if len(words)>10_000:return 'WORD_LIMIT',None
    previous=start;normalized=[]
    for w in words:
        if type(w) is not dict or type(w.get('text')) is not str or not w['text'].strip() or len(w['text'])>4096:return 'INVALID_WORD',None
        ws,we=number(w.get('start')),number(w.get('end'))
        if ws is None or we is None:return 'INVALID_WORD_SPAN',None
        if ws<start or we>end or we<ws:return 'WORD_OUTSIDE_SEGMENT',None
        if ws<previous:return 'NONMONOTONIC_WORDS',None
        previous=max(previous,we);normalized.append({'start':ws,'end':we,'text':w['text']})
    if ''.join(segment['text'].split())!=''.join(''.join(w['text'] for w in normalized).split()):return 'WORD_TEXT_COVERAGE_MISMATCH',None
    return None,{'start':start,'end':end,'text':segment['text'],'words':normalized}

def choose_end(words,start):
    candidates=[]; total=0; begin=words[start]['start']
    for i in range(start,len(words)):
        total+=units(words[i]['text']);duration=words[i]['end']-begin
        if total>32 or duration>7:
            break
        begin_ms,end_ms=milliseconds(begin),milliseconds(words[i]['end'])
        if begin_ms is not None and end_ms is not None and begin_ms<end_ms and line_text(words[start:i+1]) is not None:
            score=(1 if words[i]['text'].rstrip()[-1:] in PUNCT else 0, -(abs(total-32)), i)
            candidates.append((score,i+1))
    return max(candidates)[1] if candidates else None

def line_text(words):
    whole=''.join(x['text'] for x in words)
    if units(whole)<=16: return whole
    total=0;candidates=[]
    for i,w in enumerate(words[:-1],1):
        total+=units(w['text'])
        remaining=units(''.join(x['text'] for x in words[i:]))
        if total<=16 and remaining<=16:
            candidates.append(((1 if w['text'].rstrip()[-1:] in PUNCT else 0,-abs(total-remaining)),i))
    if not candidates:return None
    cut=max(candidates)[1]
    return ''.join(x['text'] for x in words[:cut])+'\n'+''.join(x['text'] for x in words[cut:])

def split_segment(segment):
    reason,normalized=normalize(segment)
    if reason:
        source=segment if type(segment) is dict else {}
        return [{'start':number(source.get('start')),'end':number(source.get('end')),'text':source.get('text','') if type(source.get('text','')) is str else '','source':'original_segment','flag':reason}]
    words=normalized['words'];out=[];i=0
    while i<len(words):
        end=choose_end(words,i)
        if end is None:return [{'start':normalized['start'],'end':normalized['end'],'text':normalized['text'],'source':'original_segment','flag':'UNSPLITTABLE_WORD_SPAN'}]
        group=words[i:end]
        # Attach zero-duration punctuation to its preceding cue rather than inventing time.
        while end<len(words) and words[end]['start']==words[end]['end'] and words[end]['text'].strip() in PUNCT:
            trial=group+[words[end]];formatted=line_text(trial)
            if formatted is None or units(''.join(w['text'] for w in trial))>32 or max(w['end'] for w in trial)-trial[0]['start']>7:break
            group=trial;end+=1
        text=line_text(group)
        cue_end=max(w['end'] for w in group)
        cue_start_ms,cue_end_ms=milliseconds(group[0]['start']),milliseconds(cue_end)
        if text is None or cue_start_ms is None or cue_end_ms is None or cue_start_ms>=cue_end_ms or cue_end-group[0]['start']>7:return [{'start':normalized['start'],'end':normalized['end'],'text':normalized['text'],'source':'original_segment','flag':'INDIVISIBLE_LONG_WORD'}]
        out.append({'start':group[0]['start'],'end':max(w['end'] for w in group),'text':text,'source':'word_timestamps','flag':None,'word_count':len(group)})
        i=end
    return out

def convert(source,destination):
    if not source.is_file() or not 0<source.stat().st_size<=8_000_000:raise ValueError('INPUT_SIZE')
    stats={'segments':0,'cues':0,'fallback_segments':0,'flags':{}}
    with source.open(encoding='utf-8') as inp,destination.open('x',encoding='utf-8',newline='\n') as out:
        for line in inp:
            record=json.loads(line)
            if record.get('kind')!='decoder_segment': continue
            if stats['segments']>=10_000:raise ValueError('SEGMENT_LIMIT')
            cues=split_segment(record);stats['segments']+=1;stats['cues']+=len(cues)
            if cues[0]['source']=='original_segment':
                stats['fallback_segments']+=1;flag=cues[0]['flag'];stats['flags'][flag]=stats['flags'].get(flag,0)+1
            out.write(json.dumps({'kind':'presentation_candidate','ordinal':record.get('ordinal'),'source_sha256':hashlib.sha256(line.encode()).hexdigest(),'cues':cues},ensure_ascii=False,separators=(',',':'))+'\n')
    return stats

if __name__=='__main__':
    p=argparse.ArgumentParser();p.add_argument('source',type=Path);p.add_argument('destination',type=Path);a=p.parse_args();print(json.dumps(convert(a.source,a.destination),sort_keys=True))
