"""#AI_written synthetic tests; no model, media, network, or service access."""
import builtins, hashlib, json, os, sys, tempfile, types, unittest
from pathlib import Path
from unittest.mock import patch

import ai_candidate_receipts as receipts
import fw_transcribe as fw
import word_evidence as evidence

def word(start, end, text): return types.SimpleNamespace(start=start, end=end, word=text)
def segment(start=0.0, end=2.0, text="hello world"):
    return types.SimpleNamespace(start=start, end=end, text=text,
        words=[word(start, 1.0, "hello "), word(1.0, end, "world")])

class Model:
    def __init__(self, attempts): self.attempts=list(attempts); self.calls=[]
    def transcribe(self, path, **options):
        self.calls.append(options)
        return iter(self.attempts.pop(0)), types.SimpleNamespace(duration=2.0, language="en", language_probability=.9)

class WordEvidenceTests(unittest.TestCase):
    def test_default_return_and_options_unchanged(self):
        model=Model([[segment()]])
        result=fw.run_task(model,"invented.wav","transcribe","en",False)
        self.assertIsInstance(result,list); self.assertEqual(result,[{"start":0.0,"end":2.0,"text":"hello world"}])
        self.assertFalse(model.calls[0]["word_timestamps"])

    def test_explicit_capture_keeps_raw_words_and_return_shape(self):
        capture=evidence.Capture(); model=Model([[segment()]])
        result=fw.run_task(model,"invented.wav","transcribe","en",False,True,word_evidence=capture)
        self.assertIsInstance(result,list); self.assertEqual(capture.attempt,1)
        self.assertEqual(capture.records[0]["words"][0],{"ordinal":1,"start":0.0,"end":1.0,"text":"hello ","flags":[]})
        self.assertTrue(capture.records[0]["timestamp_evidence_valid"])

    def test_vad_empty_retry_does_not_mix_attempts(self):
        capture=evidence.Capture(); model=Model([[],[segment(text="second",)]])
        model.attempts[1][0].words=[word(0,2,"second")]
        fw.run_task(model,"invented.wav","transcribe","en",True,True,word_evidence=capture)
        self.assertEqual(len(model.calls),2); self.assertEqual(capture.attempt,2)
        self.assertEqual(len(capture.records),1); self.assertEqual(capture.records[0]["text"],"second")

    def test_evidence_contract_failure_never_retries_decoder(self):
        class RejectingCapture:
            def begin(self): return object()
            def observe(self,*_): raise evidence.EvidenceCaptureError("WORD_EVIDENCE_SIZE_LIMIT")
        model=Model([[segment()],[segment()]])
        with self.assertRaisesRegex(evidence.EvidenceCaptureError,"SIZE_LIMIT"):
            fw.run_task(model,"invented.wav","transcribe","en",True,True,word_evidence=RejectingCapture())
        self.assertEqual(len(model.calls),1)

    def test_invalid_span_is_retained_but_flagged(self):
        item=segment(); item.words[1].start=-1
        record=evidence.decoder_segment(item,1)
        self.assertFalse(record["timestamp_evidence_valid"]); self.assertIn("INVALID_WORD_SPAN",record["flags"])
        self.assertEqual(len(record["words"]),2); self.assertEqual(record["words"][1]["text"],"world")

    def test_malformed_parent_and_huge_numbers_are_flagged_not_crashes(self):
        item=segment(); item.start=None; item.words[0].start=10**10000
        record=evidence.decoder_segment(item,1)
        self.assertIn("INVALID_SEGMENT_SPAN",record["flags"])
        self.assertIn("INVALID_WORD_NUMBER",record["words"][0]["flags"])

    def test_numpy_real_scalar_is_accepted_when_available(self):
        try: import numpy
        except ImportError: self.skipTest("numpy unavailable")
        item=segment(); item.start=numpy.float64(0); item.words[0].start=numpy.float64(0)
        self.assertEqual(evidence.decoder_segment(item,1)["start"],0.0)

    def test_sidecar_hash_binding_provenance_and_no_overwrite(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        with tempfile.TemporaryDirectory() as directory:
            descriptor=evidence.publish(capture,directory,receipt_id="a"*32,audio_sha256="b"*64,
                model_id="invented-model",revision="invented-revision")
            path=Path(directory)/descriptor["filename"]; raw=path.read_bytes(); body=json.loads(raw)
            self.assertEqual(descriptor["sha256"],hashlib.sha256(raw).hexdigest())
            self.assertEqual(body["receipt_id"],"a"*32); self.assertEqual(body["audio_sha256"],"b"*64)
            with self.assertRaises(FileExistsError):
                evidence.publish(capture,directory,receipt_id="a"*32,audio_sha256="b"*64,
                    model_id="invented-model",revision="invented-revision")
            self.assertEqual(path.read_bytes(),raw)
            path.write_bytes(raw+b"x")
            with self.assertRaisesRegex(ValueError,"TAMPERED"):
                evidence.validate(path,descriptor,receipt_id="a"*32,audio_sha256="b"*64,
                    expected_engine={"model_id":"invented-model","revision":"invented-revision","runtime":"faster-whisper"})

    def test_invalid_identity_is_rejected_before_path_access(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        with patch("ai_candidate_receipts.checked_path") as checked:
            with self.assertRaisesRegex(ValueError,"RECEIPT_ID"):
                evidence.publish(capture,"invented",receipt_id="../escape",audio_sha256="b"*64,model_id="m",revision="r")
        checked.assert_not_called()

    def test_receipt_api_remains_compatible_and_accepts_bound_id(self):
        kwargs=dict(audio_sha256="b"*64,model_id="invented",device="cpu",compute_type="int8",
            details={"decode_completed":True,"decoded_duration":2},language="en")
        old=receipts.build_asr_receipt([{"start":0,"end":2,"text":"hello"}],**kwargs)
        bound=receipts.build_asr_receipt([{"start":0,"end":2,"text":"hello"}],receipt_id="c"*32,**kwargs)
        self.assertRegex(old["receipt_id"],r"^[a-f0-9]{32}$"); self.assertEqual(bound["receipt_id"],"c"*32)
        self.assertEqual(set(old),set(bound))
        with self.assertRaisesRegex(receipts.CandidateReceiptError,"INVALID_RECEIPT_ID"):
            receipts.build_asr_receipt([{"start":0,"end":2,"text":"hello"}],receipt_id="",**kwargs)
        with self.assertRaisesRegex(receipts.CandidateReceiptError,"INVALID_CUE_COUNT"):
            receipts.build_asr_receipt([],receipt_id="d"*32,**kwargs)

    def test_descriptor_is_bound_by_receipt_validation_and_digest(self):
        descriptor={"schema":1,"filename":"c"*32+".word-evidence.json","sha256":"d"*64,
                    "bytes":100,"segments":1,"words":2,"valid_timestamp_segments":1,"receipt_id":"c"*32}
        receipt=receipts.build_asr_receipt([{"start":0,"end":2,"text":"hello"}],audio_sha256="b"*64,
            model_id="invented",device="cpu",compute_type="int8",details={"decode_completed":True,
            "decoded_duration":2,"word_evidence":descriptor},language="en",receipt_id="c"*32)
        self.assertEqual(receipts.validate_receipt(receipt),receipt)
        before=receipts.digest(receipt); receipt["parameters"]["details"]["word_evidence"]["bytes"]+=1
        self.assertNotEqual(receipts.digest(receipt),before)

    def test_checked_path_rejection_precedes_any_write(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        with patch("ai_candidate_receipts.checked_path",side_effect=receipts.CandidateReceiptError("LINKED_PATH_DENIED")):
            with self.assertRaisesRegex(receipts.CandidateReceiptError,"LINKED_PATH_DENIED"):
                evidence.publish(capture,"invented",receipt_id="a"*32,audio_sha256="b"*64,model_id="m",revision="r")

    def test_limits_fail_closed_without_committing(self):
        capture=evidence.Capture(); attempt=capture.begin()
        attempt.records=[evidence.decoder_segment(segment(),i+1) for i in range(evidence.MAX_SEGMENTS)]
        with self.assertRaisesRegex(ValueError,"SEGMENT_LIMIT"): capture.observe(attempt,segment())
        self.assertIsNone(capture.records)

    def test_word_limit_checked_before_iteration_or_encoding(self):
        item=segment()
        with patch.object(evidence,"MAX_WORDS",1):
            capture=evidence.Capture(); attempt=capture.begin()
            with self.assertRaisesRegex(evidence.EvidenceCaptureError,"WORD_LIMIT"): capture.observe(attempt,item)
        self.assertEqual(attempt.records,[])

    def test_validator_rejects_bool_counts_engine_mismatch_and_duplicate_json(self):
        engine={"model_id":"m","revision":"r","runtime":"faster-whisper"}
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/("a"*32+".word-evidence.json")
            record=evidence.decoder_segment(segment(),1)
            body={"schema":1,"receipt_id":"a"*32,"audio_sha256":"b"*64,"engine":engine,
                  "successful_attempt":1,"segments":[record]}
            raw=evidence._encoded(body); path.write_bytes(raw)
            descriptor={"schema":1,"filename":path.name,"sha256":hashlib.sha256(raw).hexdigest(),"bytes":len(raw),
                        "segments":1,"words":2,"valid_timestamp_segments":1,"receipt_id":"a"*32}
            bad=dict(descriptor,bytes=True)
            with self.assertRaisesRegex(ValueError,"DESCRIPTOR"):
                evidence.validate(path,bad,receipt_id="a"*32,audio_sha256="b"*64,expected_engine=engine)
            with self.assertRaisesRegex(ValueError,"BINDING"):
                evidence.validate(path,descriptor,receipt_id="a"*32,audio_sha256="b"*64,
                    expected_engine={"model_id":"other","revision":"r","runtime":"faster-whisper"})
            duplicate=b'{"schema":1,"schema":1}' ; path.write_bytes(duplicate)
            dup=dict(descriptor,sha256=hashlib.sha256(duplicate).hexdigest(),bytes=len(duplicate),segments=0,words=0,valid_timestamp_segments=0)
            with self.assertRaisesRegex(ValueError,"DUPLICATE_KEY"):
                evidence.validate(path,dup,receipt_id="a"*32,audio_sha256="b"*64,expected_engine=engine)

    def test_validator_rejects_oversize_by_stat_before_read(self):
        engine={"model_id":"m","revision":"r","runtime":"faster-whisper"}
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/("a"*32+".word-evidence.json")
            with path.open("wb") as stream: stream.truncate(evidence.MAX_BYTES+1)
            descriptor={"schema":1,"filename":path.name,"sha256":"c"*64,"bytes":evidence.MAX_BYTES,
                        "segments":0,"words":0,"valid_timestamp_segments":0,"receipt_id":"a"*32}
            with self.assertRaisesRegex(ValueError,"TAMPERED"):
                evidence.validate(path,descriptor,receipt_id="a"*32,audio_sha256="b"*64,expected_engine=engine)

    def test_validator_shape_checks_before_aggregation(self):
        engine={"model_id":"m","revision":"r","runtime":"faster-whisper"}
        malformed=(5,{"kind":"decoder_segment","ordinal":1,"start":0.0,"end":1.0,"text":"x","words":None,
                     "timestamp_evidence_valid":False,"flags":[]},
                   {"kind":"decoder_segment","ordinal":True,"start":0.0,"end":1.0,"text":"x","words":[],
                     "timestamp_evidence_valid":False,"flags":[]})
        with tempfile.TemporaryDirectory() as directory:
            path=Path(directory)/("a"*32+".word-evidence.json")
            for record in malformed:
                body={"schema":1,"receipt_id":"a"*32,"audio_sha256":"b"*64,"engine":engine,
                      "successful_attempt":1,"segments":[record]}
                raw=evidence._encoded(body); path.write_bytes(raw)
                descriptor={"schema":1,"filename":path.name,"sha256":hashlib.sha256(raw).hexdigest(),"bytes":len(raw),
                            "segments":1,"words":0,"valid_timestamp_segments":0,"receipt_id":"a"*32}
                with self.subTest(record=record),self.assertRaisesRegex(ValueError,"DESCRIPTOR"):
                    evidence.validate(path,descriptor,receipt_id="a"*32,audio_sha256="b"*64,expected_engine=engine)

    def test_segment_byte_limit_fails_before_accumulating_large_record(self):
        item=segment(text="x"*20); item.words=[word(0,1,"x"*100) for _ in range(20)]
        capture=evidence.Capture(); attempt=capture.begin()
        with patch.object(evidence,"MAX_BYTES",1000):
            with self.assertRaisesRegex(evidence.EvidenceCaptureError,"SIZE_LIMIT"): capture.observe(attempt,item)
        self.assertEqual(attempt.records,[]); self.assertEqual(attempt.words,0)

    def test_spool_failure_removes_only_hash_verified_sidecar(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        api=types.SimpleNamespace(build_asr_receipt=lambda *_a,**k:{"receipt_id":k["receipt_id"]},
            spool_asr_receipt=lambda *_a,**_k: (_ for _ in ()).throw(RuntimeError("fixture")),checked_path=receipts.checked_path)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError,"fixture"):
                fw.finalize_candidate(api,[{"start":0,"end":1,"text":"x"}],{},audio_sha256="b"*64,
                    model_id="m",device="cpu",compute_type="int8",language="en",endpoint_id=None,
                    revision="r",receipt_id="a"*32,work_id="invented",outbox=directory,
                    evidence=capture,evidence_outbox=directory)
            self.assertFalse((Path(directory)/("a"*32+".word-evidence.json")).exists())

    def test_postpublish_final_build_failure_rolls_back(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        calls=[]
        def build(*_a,**k):
            calls.append(1)
            if len(calls)==2: raise RuntimeError("final-build")
            return {"receipt_id":k["receipt_id"]}
        api=types.SimpleNamespace(build_asr_receipt=build,spool_asr_receipt=lambda *_a,**_k:None,checked_path=receipts.checked_path)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError,"final-build"):
                fw.finalize_candidate(api,[{"start":0,"end":1,"text":"x"}],{},audio_sha256="b"*64,
                    model_id="m",device="cpu",compute_type="int8",language="en",endpoint_id=None,
                    revision="r",receipt_id="a"*32,work_id="invented",outbox=directory,
                    evidence=capture,evidence_outbox=directory)
            self.assertFalse((Path(directory)/("a"*32+".word-evidence.json")).exists())

    def test_postcommit_spool_failure_retains_sidecar_for_reconciliation(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        def spool(receipt,*,outbox,**_kwargs):
            (Path(outbox)/(receipt["receipt_id"]+".candidate.json")).write_text("invented")
            raise RuntimeError("post-commit-readback")
        api=types.SimpleNamespace(build_asr_receipt=lambda *_a,**k:{"receipt_id":k["receipt_id"]},
            spool_asr_receipt=spool,checked_path=receipts.checked_path)
        with tempfile.TemporaryDirectory() as directory:
            with self.assertRaisesRegex(RuntimeError,"CANDIDATE_SPOOL_RECONCILIATION_REQUIRED") as caught:
                fw.finalize_candidate(api,[{"start":0,"end":1,"text":"x"}],{},audio_sha256="b"*64,
                    model_id="m",device="cpu",compute_type="int8",language="en",endpoint_id=None,
                    revision="r",receipt_id="a"*32,work_id="invented",outbox=directory,
                    evidence=capture,evidence_outbox=directory)
            self.assertEqual(caught.exception.code,"CANDIDATE_SPOOL_RECONCILIATION_REQUIRED")
            self.assertTrue((Path(directory)/("a"*32+".word-evidence.json")).is_file())

    def test_publish_postlink_validation_failure_cleans_only_owned_bytes(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        with tempfile.TemporaryDirectory() as directory,patch.object(evidence,"validate",side_effect=ValueError("post-link")):
            with self.assertRaisesRegex(ValueError,"post-link"):
                evidence.publish(capture,directory,receipt_id="a"*32,audio_sha256="b"*64,model_id="m",revision="r")
            self.assertFalse((Path(directory)/("a"*32+".word-evidence.json")).exists())

    def test_publish_postlink_tamper_retains_file_and_requires_reconciliation(self):
        capture=evidence.Capture(); attempt=capture.begin(); capture.observe(attempt,segment()); capture.commit(attempt,1)
        def tamper(path,*_args,**_kwargs):
            Path(path).write_bytes(b"different")
            raise ValueError("post-link")
        with tempfile.TemporaryDirectory() as directory,patch.object(evidence,"validate",side_effect=tamper):
            with self.assertRaisesRegex(evidence.EvidenceReconciliationError,"RECONCILIATION_REQUIRED"):
                evidence.publish(capture,directory,receipt_id="a"*32,audio_sha256="b"*64,model_id="m",revision="r")
            self.assertEqual((Path(directory)/("a"*32+".word-evidence.json")).read_bytes(),b"different")

    def test_cli_default_does_not_import_word_evidence(self):
        class FakeWhisper:
            def __init__(self,*_a,**_k): self.model=types.SimpleNamespace(device="cpu",compute_type="int8")
            def transcribe(self,*_a,**_k): return iter([segment()]),types.SimpleNamespace(duration=2,language="en",language_probability=.9)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); source=root/"audio.wav"; target=root/"audio.srt"; config=root/"config.json"
            source.write_bytes(b"invented"); config.write_text(json.dumps({"model":"invented","device":"cpu","compute_type":"int8","language":"en","vad":False,"items":[{"input":str(source),"srt_transcribe":str(target)}]}))
            original_import=builtins.__import__
            def guarded(name,*args,**kwargs):
                if name=="word_evidence": raise AssertionError("default path imported word evidence")
                return original_import(name,*args,**kwargs)
            with patch.dict(sys.modules,{"faster_whisper":types.SimpleNamespace(WhisperModel=FakeWhisper)}),patch.object(sys,"argv",["fw_transcribe.py",str(config)]),patch("builtins.__import__",side_effect=guarded): fw.main()
            self.assertTrue(target.is_file()); self.assertIn("hello world",target.read_text())

    def test_cli_evidence_off_preserves_missing_candidate_outbox_creation(self):
        class FakeWhisper:
            def __init__(self,*_a,**_k): self.model=types.SimpleNamespace(device="cpu",compute_type="int8")
            def transcribe(self,*_a,**_k): return iter([segment()]),types.SimpleNamespace(duration=2,language="en",language_probability=.9)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); source=root/"audio.wav"; target=root/"audio.srt"; outbox=root/"new-outbox"; config=root/"config.json"
            source.write_bytes(b"invented"); config.write_text(json.dumps({"model":"invented","device":"cpu","compute_type":"int8",
                "language":"en","vad":False,"candidate_outbox":str(outbox),"catalog_root":str(root),
                "items":[{"input":str(source),"srt_transcribe":str(target)}]}))
            with patch.dict(sys.modules,{"faster_whisper":types.SimpleNamespace(WhisperModel=FakeWhisper)}),patch.object(sys,"argv",["fw_transcribe.py",str(config)]): fw.main()
            self.assertTrue(outbox.is_dir()); self.assertEqual(len(list(outbox.glob("*.candidate.json"))),1)

    def test_cli_catalog_mismatch_never_publishes_sidecar(self):
        class FakeWhisper:
            def __init__(self,*_a,**_k): self.model=types.SimpleNamespace(device="cpu",compute_type="int8")
            def transcribe(self,*_a,**_k): return iter([segment()]),types.SimpleNamespace(duration=2,language="en",language_probability=.9)
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); catalog=root/"catalog"; catalog.mkdir(); evidence_dir=root/"evidence"; evidence_dir.mkdir()
            source=root/"outside.wav"; source.write_bytes(b"invented"); target=root/"audio.srt"; config=root/"config.json"
            config.write_text(json.dumps({"model":"invented","device":"cpu","compute_type":"int8","language":"en","vad":False,
                "word_timestamps":True,"candidate_outbox":str(root/"candidates"),"catalog_root":str(catalog),
                "word_evidence_outbox":str(evidence_dir),"items":[{"input":str(source),"srt_transcribe":str(target)}]}))
            with patch.dict(sys.modules,{"faster_whisper":types.SimpleNamespace(WhisperModel=FakeWhisper)}),patch.object(sys,"argv",["fw_transcribe.py",str(config)]):
                self.assertEqual(fw.main(),1)
            self.assertEqual(list(evidence_dir.iterdir()),[])

if __name__ == "__main__": unittest.main()
