"""#AI_written: bounded immutable evidence for explicitly requested decoder words."""
from __future__ import annotations
import hashlib, json, math, numbers, os, re
from uuid import uuid4

SCHEMA=1; MAX_BYTES=8_000_000; MAX_SEGMENTS=10_000; MAX_WORDS=250_000
MAX_SEGMENT_TEXT=1_000_000; MAX_WORD_TEXT=4096
ID=re.compile(r"^[a-f0-9]{32}$"); HASH=re.compile(r"^[a-f0-9]{64}$")

class EvidenceCaptureError(ValueError):
    word_evidence_fatal=True
    def __init__(self,code): self.code=code; super().__init__(code)

class EvidenceReconciliationError(RuntimeError):
    word_evidence_fatal=True
    def __init__(self,code="WORD_EVIDENCE_RECONCILIATION_REQUIRED"): self.code=code; super().__init__(code)

def _encoded(value): return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode("utf-8")

def _number(value):
    if not isinstance(value,numbers.Real) or isinstance(value,(bool,complex)): return None
    try: value=float(value)
    except (TypeError,ValueError,OverflowError): return None
    return value if math.isfinite(value) else None

def _word(value,ordinal,parent_start,parent_end,previous):
    text=getattr(value,"word",None); start=_number(getattr(value,"start",None)); end=_number(getattr(value,"end",None)); flags=[]
    if not isinstance(text,str) or not text.strip(): flags.append("INVALID_WORD_TEXT")
    if start is None or end is None: flags.append("INVALID_WORD_NUMBER")
    elif (parent_start is None or parent_end is None or start<parent_start or end>parent_end
          or end<start or (previous is not None and start<previous)): flags.append("INVALID_WORD_SPAN")
    next_previous=max(previous,end) if end is not None and previous is not None else (end if end is not None else previous)
    return {"ordinal":ordinal,"start":start,"end":end,"text":text if isinstance(text,str) else "","flags":flags},next_previous

def decoder_segment(segment,ordinal,max_words=MAX_WORDS,max_bytes=MAX_BYTES):
    text=getattr(segment,"text",None); start=_number(getattr(segment,"start",None)); end=_number(getattr(segment,"end",None)); flags=[]
    if isinstance(text,str) and len(text)>MAX_SEGMENT_TEXT: raise EvidenceCaptureError("WORD_EVIDENCE_TEXT_LIMIT")
    byte_budget=512+(len(text.encode("utf-8")) if isinstance(text,str) else 0)
    if byte_budget>max_bytes: raise EvidenceCaptureError("WORD_EVIDENCE_SIZE_LIMIT")
    if not isinstance(text,str): flags.append("INVALID_SEGMENT_TEXT")
    if start is None or end is None or start<0 or end<=start: flags.append("INVALID_SEGMENT_SPAN")
    source_words=getattr(segment,"words",None); output=[]; previous=start
    if not isinstance(source_words,(list,tuple)) or not source_words: flags.append("WORDS_UNAVAILABLE")
    else:
        if len(source_words)>max_words: raise EvidenceCaptureError("WORD_EVIDENCE_WORD_LIMIT")
        for index,value in enumerate(source_words,1):
            raw_text=getattr(value,"word",None)
            if isinstance(raw_text,str) and len(raw_text)>MAX_WORD_TEXT: raise EvidenceCaptureError("WORD_EVIDENCE_TEXT_LIMIT")
            item,previous=_word(value,index,start,end,previous)
            byte_budget+=len(_encoded(item))+1
            if byte_budget>max_bytes: raise EvidenceCaptureError("WORD_EVIDENCE_SIZE_LIMIT")
            output.append(item); flags.extend(item["flags"])
        valid_text="".join(w["text"] for w in output)
        if isinstance(text,str) and "".join(text.split())!="".join(valid_text.split()): flags.append("WORD_TEXT_COVERAGE_MISMATCH")
    flags=sorted(set(flags))
    return {"kind":"decoder_segment","ordinal":ordinal,"start":start,"end":end,
            "text":text if isinstance(text,str) else "","words":output,"timestamp_evidence_valid":not flags,"flags":flags}

class _Attempt:
    def __init__(self): self.records=[]; self.words=0; self.bytes=2

class Capture:
    def __init__(self): self.records=None; self.attempt=None
    def begin(self): return _Attempt()
    def observe(self,attempt,segment):
        if not isinstance(attempt,_Attempt): raise EvidenceCaptureError("WORD_EVIDENCE_ATTEMPT_INVALID")
        if len(attempt.records)>=MAX_SEGMENTS: raise EvidenceCaptureError("WORD_EVIDENCE_SEGMENT_LIMIT")
        remaining=MAX_BYTES-attempt.bytes-(1 if attempt.records else 0)
        record=decoder_segment(segment,len(attempt.records)+1,MAX_WORDS-attempt.words,remaining); raw=_encoded(record); words=len(record["words"]); added=len(raw)+(1 if attempt.records else 0)
        if attempt.words+words>MAX_WORDS: raise EvidenceCaptureError("WORD_EVIDENCE_WORD_LIMIT")
        if attempt.bytes+added>MAX_BYTES: raise EvidenceCaptureError("WORD_EVIDENCE_SIZE_LIMIT")
        attempt.records.append(record); attempt.words+=words; attempt.bytes+=added
    def commit(self,attempt,successful_attempt):
        if not isinstance(attempt,_Attempt): raise EvidenceCaptureError("WORD_EVIDENCE_ATTEMPT_INVALID")
        self.records=list(attempt.records); self.attempt=successful_attempt

def _fields(receipt_id,audio_sha256,model_id,revision,runtime):
    if not isinstance(receipt_id,str) or not ID.fullmatch(receipt_id): raise ValueError("WORD_EVIDENCE_RECEIPT_ID")
    if not isinstance(audio_sha256,str) or not HASH.fullmatch(audio_sha256): raise ValueError("WORD_EVIDENCE_AUDIO_HASH")
    for value in (model_id,revision,runtime):
        if not isinstance(value,str) or not 0<len(value)<=256: raise ValueError("WORD_EVIDENCE_ENGINE")

def preflight(outbox,*,model_id,revision,runtime="faster-whisper"):
    from ai_candidate_receipts import checked_path
    for value in (model_id,revision,runtime):
        if not isinstance(value,str) or not 0<len(value)<=256: raise ValueError("WORD_EVIDENCE_ENGINE")
    return checked_path(outbox)

def publish(capture,outbox,*,receipt_id,audio_sha256,model_id,revision,runtime="faster-whisper"):
    from ai_candidate_receipts import checked_path
    _fields(receipt_id,audio_sha256,model_id,revision,runtime); root=checked_path(outbox)
    if capture.records is None: raise ValueError("WORD_EVIDENCE_DECODE_UNCOMMITTED")
    envelope={"schema":SCHEMA,"receipt_id":receipt_id,"audio_sha256":audio_sha256,
              "engine":{"model_id":model_id,"revision":revision,"runtime":runtime},
              "successful_attempt":capture.attempt,"segments":capture.records}
    raw=_encoded(envelope)
    if len(raw)>MAX_BYTES: raise ValueError("WORD_EVIDENCE_SIZE_LIMIT")
    destination=root/f"{receipt_id}.word-evidence.json"; temporary=root/f".{receipt_id}.{uuid4().hex}.tmp"
    created=False
    try:
        with temporary.open("xb") as stream: stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.link(temporary,destination)
        created=True
    finally:
        try: temporary.unlink()
        except FileNotFoundError: pass
    descriptor={"schema":SCHEMA,"filename":destination.name,"sha256":hashlib.sha256(raw).hexdigest(),"bytes":len(raw),
                "segments":len(capture.records),"words":sum(len(x["words"]) for x in capture.records),
                "valid_timestamp_segments":sum(bool(x["timestamp_evidence_valid"]) for x in capture.records),"receipt_id":receipt_id}
    try:
        validate(destination,descriptor,receipt_id=receipt_id,audio_sha256=audio_sha256,expected_engine=envelope["engine"])
    except BaseException:
        if created:
            try:
                source=checked_path(destination,file=True)
                if source.stat().st_size!=len(raw): raise ValueError("WORD_EVIDENCE_OWNERSHIP_UNCERTAIN")
                with source.open("rb") as stream: current=stream.read(MAX_BYTES+1)
                if current!=raw or hashlib.sha256(current).hexdigest()!=descriptor["sha256"]: raise ValueError("WORD_EVIDENCE_OWNERSHIP_UNCERTAIN")
                source.unlink()
            except BaseException as cleanup_error:
                raise EvidenceReconciliationError() from cleanup_error
        raise
    return descriptor

def _pairs(pairs):
    result={}
    for key,value in pairs:
        if key in result: raise ValueError("WORD_EVIDENCE_DUPLICATE_KEY")
        result[key]=value
    return result

def _count(value,maximum): return type(value) is int and 0<=value<=maximum

def _valid_record(record,ordinal):
    keys={"kind","ordinal","start","end","text","words","timestamp_evidence_valid","flags"}
    if (type(record) is not dict or set(record)!=keys or record["kind"]!="decoder_segment"
        or type(record["ordinal"]) is not int or record["ordinal"]!=ordinal): return False
    if type(record["text"]) is not str or len(record["text"])>MAX_SEGMENT_TEXT or type(record["timestamp_evidence_valid"]) is not bool: return False
    if type(record["flags"]) is not list or any(type(x) is not str for x in record["flags"]): return False
    if record["start"] is not None and _number(record["start"]) is None or record["end"] is not None and _number(record["end"]) is None: return False
    if type(record["words"]) is not list or len(record["words"])>MAX_WORDS: return False
    for index,word in enumerate(record["words"],1):
        if (type(word) is not dict or set(word)!={"ordinal","start","end","text","flags"}
            or type(word["ordinal"]) is not int or word["ordinal"]!=index
            or type(word["text"]) is not str or len(word["text"])>MAX_WORD_TEXT or type(word["flags"]) is not list
            or any(type(x) is not str for x in word["flags"])): return False
        if word["start"] is not None and _number(word["start"]) is None or word["end"] is not None and _number(word["end"]) is None: return False
    return True

def validate(path,descriptor,*,receipt_id,audio_sha256,expected_engine):
    from ai_candidate_receipts import checked_path
    _fields(receipt_id,audio_sha256,"x","x","x")
    keys={"schema","filename","sha256","bytes","segments","words","valid_timestamp_segments","receipt_id"}
    if type(descriptor) is not dict or set(descriptor)!=keys: raise ValueError("WORD_EVIDENCE_DESCRIPTOR")
    if (type(descriptor["schema"]) is not int or descriptor["schema"]!=SCHEMA or not _count(descriptor["bytes"],MAX_BYTES)
        or not _count(descriptor["segments"],MAX_SEGMENTS) or not _count(descriptor["words"],MAX_WORDS)
        or not _count(descriptor["valid_timestamp_segments"],MAX_SEGMENTS)): raise ValueError("WORD_EVIDENCE_DESCRIPTOR")
    descriptor_hash=descriptor.get("sha256")
    if descriptor["receipt_id"]!=receipt_id or descriptor["filename"]!=f"{receipt_id}.word-evidence.json" or not isinstance(descriptor_hash,str) or not HASH.fullmatch(descriptor_hash): raise ValueError("WORD_EVIDENCE_BINDING")
    if type(expected_engine) is not dict or set(expected_engine)!={"model_id","revision","runtime"}: raise ValueError("WORD_EVIDENCE_ENGINE")
    _fields(receipt_id,audio_sha256,expected_engine["model_id"],expected_engine["revision"],expected_engine["runtime"])
    source=checked_path(path,file=True)
    if source.stat().st_size>MAX_BYTES: raise ValueError("WORD_EVIDENCE_TAMPERED")
    with source.open("rb") as stream: raw=stream.read(MAX_BYTES+1)
    if len(raw)!=descriptor["bytes"] or len(raw)>MAX_BYTES or hashlib.sha256(raw).hexdigest()!=descriptor["sha256"]: raise ValueError("WORD_EVIDENCE_TAMPERED")
    try: body=json.loads(raw,object_pairs_hook=_pairs,parse_constant=lambda _x: (_ for _ in ()).throw(ValueError("WORD_EVIDENCE_NONFINITE")))
    except (json.JSONDecodeError,UnicodeDecodeError): raise ValueError("WORD_EVIDENCE_JSON") from None
    if type(body) is not dict or set(body)!={"schema","receipt_id","audio_sha256","engine","successful_attempt","segments"}: raise ValueError("WORD_EVIDENCE_BODY")
    records=body["segments"]
    if type(body["schema"]) is not int or body["schema"]!=SCHEMA or body["receipt_id"]!=receipt_id or body["audio_sha256"]!=audio_sha256 or body["engine"]!=expected_engine: raise ValueError("WORD_EVIDENCE_BINDING")
    if not _count(body["successful_attempt"],100) or body["successful_attempt"]==0: raise ValueError("WORD_EVIDENCE_BODY")
    if not isinstance(records,list) or len(records)!=descriptor["segments"]: raise ValueError("WORD_EVIDENCE_DESCRIPTOR")
    if (any(not _valid_record(x,i) for i,x in enumerate(records,1))
        or sum(len(x["words"]) for x in records)!=descriptor["words"]
        or sum(bool(x["timestamp_evidence_valid"]) for x in records)!=descriptor["valid_timestamp_segments"]): raise ValueError("WORD_EVIDENCE_DESCRIPTOR")
    return body

def rollback_exact(outbox,descriptor,*,receipt_id,audio_sha256,expected_engine):
    from ai_candidate_receipts import checked_path
    root=checked_path(outbox); path=root/f"{receipt_id}.word-evidence.json"
    validate(path,descriptor,receipt_id=receipt_id,audio_sha256=audio_sha256,expected_engine=expected_engine)
    path.unlink()
