"""#AI_written: derive a review-only Japanese layout from validated word evidence."""
import argparse, hashlib, json, os
from pathlib import Path
from uuid import uuid4
import ai_candidate_receipts as receipts
import subtitle_quality as quality
import word_aligned_split as splitter
import word_evidence
import ai_outputs

class LayoutError(ValueError): pass
def require(value,code):
    if not value: raise LayoutError(code)
def encoded(value): return json.dumps(value,ensure_ascii=False,sort_keys=True,separators=(",",":"),allow_nan=False).encode()
def speech(value): return "".join(value.split())

def prepare(envelope_path,sidecar_path):
    envelope=receipts.validate_envelope(receipts.read_json(envelope_path))
    receipt=envelope["receipt"]; parent=envelope["payload"]
    require(receipt["language"]=="ja" and parent["language"]=="ja","JAPANESE_VERBATIM_ONLY")
    descriptor=receipt["parameters"]["details"].get("word_evidence")
    require(type(descriptor) is dict,"WORD_EVIDENCE_DESCRIPTOR_MISSING")
    sidecar=Path(sidecar_path)
    require(sidecar.name==descriptor.get("filename"),"WORD_EVIDENCE_PATH_BINDING")
    engine={key:receipt["engine"][key] for key in ("model_id","revision","runtime")}
    body=word_evidence.validate(sidecar,descriptor,receipt_id=receipt["receipt_id"],
        audio_sha256=receipt["audio_sha256"],expected_engine=engine)
    records=body["segments"]
    require(records and all(x["timestamp_evidence_valid"] for x in records),"TIMESTAMP_EVIDENCE_INCOMPLETE")
    parent_text="".join(cue["text"] for cue in receipt["cues"])
    raw_text="".join(record["text"] for record in records)
    require(speech(raw_text)==speech(parent_text),"FILTERED_TEXT_MISMATCH")
    cues=[]; previous_end=None
    for record in records:
        derived=splitter.split_segment(record)
        require(derived and all(x.get("source")=="word_timestamps" and x.get("flag") is None for x in derived),"UNSUPPORTED_WORD_LAYOUT")
        for item in derived:
            require(len(cues)<ai_outputs.MAX_CUES,"CUE_LIMIT")
            start_ms,end_ms=round(item["start"]*1000),round(item["end"]*1000)
            require(start_ms<end_ms and (previous_end is None or start_ms>=previous_end),"OVERLAPPING_LAYOUT")
            cues.append({"cue_id":f"word-{len(cues)+1}","start_ms":start_ms,"end_ms":end_ms,"text":item["text"]})
            previous_end=end_ms
    require(cues and speech("".join(x["text"] for x in cues))==speech(raw_text),"WORD_TEXT_NOT_PRESERVED")
    report=quality.analyze(cues,"ja",profile="ja-verbatim")
    parent_artifact=receipts.digest(parent["output"])
    splitter_sha=hashlib.sha256(Path(splitter.__file__).read_bytes()).hexdigest()
    quality_sha=hashlib.sha256(Path(quality.__file__).read_bytes()).hexdigest()
    capture_sha=hashlib.sha256(Path(word_evidence.__file__).read_bytes()).hexdigest()
    aggregate={"status":"checked","profile":report["profile"],"cue_count":len(cues),
        "flagged_count":len(report["flagged_cues"]),"flag_counts":report["flag_counts"],"meaning_verified":False}
    candidate={"run_id":uuid4().hex,"work_id":parent["work_id"],"role":"transcription",
        "engine":dict(parent["engine"]),"parameters":{"operation":"word_aligned_presentation",
        "new_asr_pass":False,"new_model_requests":0,"timing_source":"validated_decoder_word_timestamps",
        "parent_asr_run_id":parent["run_id"],"parent_artifact_sha256":parent_artifact,
        "parent_receipt_sha256":envelope["receipt_sha256"],"word_evidence_sha256":descriptor["sha256"],
        "splitter_sha256":splitter_sha,"quality_rules_sha256":quality_sha,"evidence_validator_sha256":capture_sha,
        "source_decoder_segments":len(records),"fallback_segments":0,"subtitle_quality":aggregate},
        "prompt_sha256":None,"inputs":[{"kind":"audio","sha256":receipt["audio_sha256"]},
        {"kind":"transcript","sha256":parent_artifact,"source_run_id":parent["run_id"]},
        {"kind":"metadata","sha256":envelope["receipt_sha256"]},{"kind":"metadata","sha256":descriptor["sha256"]},
        {"kind":"metadata","sha256":splitter_sha},{"kind":"metadata","sha256":quality_sha},
        {"kind":"metadata","sha256":capture_sha}],"evidence_kind":"acoustic_transcription",
        "language":"ja","status":"completed","output":{"cues":cues,"text":""}}
    candidate=ai_outputs.validate_candidate_payload(candidate)
    summary={"ok":True,"code":"WORD_LAYOUT_PREPARED","cue_count":len(cues),
        "decoder_segments":len(records),"fallback_segments":0,"language":"ja",
        "quality_profile":report["profile"],"quality_flag_counts":report["flag_counts"],
        "meaning_verified":False,"automatic_acceptances":0,"imported":False}
    return {"candidate":candidate,"summary":summary}

def write_new(path,value):
    raw=encoded(value)
    if len(raw)>ai_outputs.MAX_REQUEST_BYTES: raise LayoutError("OUTPUT_SIZE_LIMIT")
    destination=receipts.checked_path(path,missing=True,file=True)
    if destination.exists(): raise LayoutError("OUTPUT_EXISTS")
    destination.parent.mkdir(parents=True,exist_ok=True)
    receipts.checked_path(destination.parent)
    receipts.checked_path(destination,missing=True,file=True)
    temporary=destination.parent/("."+destination.name+"."+uuid4().hex+".tmp")
    try:
        with temporary.open("xb") as stream: stream.write(raw); stream.flush(); os.fsync(stream.fileno())
        os.link(temporary,destination)
    finally:
        try: temporary.unlink()
        except FileNotFoundError: pass
    return destination

def main():
    parser=argparse.ArgumentParser(); parser.add_argument("receipt_envelope",type=Path); parser.add_argument("word_evidence",type=Path); parser.add_argument("output",type=Path)
    args=parser.parse_args(); result=prepare(args.receipt_envelope,args.word_evidence); write_new(args.output,result); print(json.dumps(result["summary"],sort_keys=True))
if __name__=="__main__": main()
