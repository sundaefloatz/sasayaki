"""#AI_written invented-data tests only."""
import json,tempfile,types,unittest,sys
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import ai_candidate_receipts as receipts
import prepare_word_layout_candidate as layout
import word_evidence
from unittest.mock import patch

def word(a,b,text): return types.SimpleNamespace(start=a,end=b,word=text)
def segment(a=0,b=2,text="こんにちは世界",words=None):
    return types.SimpleNamespace(start=a,end=b,text=text,words=words or [word(a,1,"こんにちは"),word(1,b,"世界")])

class Tests(unittest.TestCase):
    def fixture(self,root,segments=None,cue_text="こんにちは世界",side_engine="model"):
        receipt_id="a"*32; audio="b"*64; ev=root/"evidence"; ev.mkdir()
        capture=word_evidence.Capture(); attempt=capture.begin()
        for item in segments or [segment()]: capture.observe(attempt,item)
        capture.commit(attempt,1)
        descriptor=word_evidence.publish(capture,ev,receipt_id=receipt_id,audio_sha256=audio,model_id=side_engine,revision="rev")
        details={"decode_completed":True,"decoded_duration":2,"word_evidence":descriptor}
        receipt=receipts.build_asr_receipt([{"start":0,"end":2,"text":cue_text}],audio_sha256=audio,
            model_id="model",device="cpu",compute_type="int8",details=details,language="ja",model_revision="rev",receipt_id=receipt_id)
        outbox=root/"receipts"; path=receipts.spool_asr_receipt(receipt,work_id="invented/audio.wav",outbox=outbox)
        return path,ev/descriptor["filename"]

    def test_accepts_exact_japanese_and_preserves_parent_binding(self):
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d)); result=layout.prepare(envelope,sidecar)
            candidate=result["candidate"]
            self.assertEqual(candidate["parameters"]["parent_asr_run_id"],"a"*32); self.assertEqual(candidate["work_id"],"invented/audio.wav")
            self.assertEqual(__import__('ai_outputs').validate_candidate_payload(candidate),candidate)
            self.assertEqual(candidate["parameters"]["operation"],"word_aligned_presentation")
            self.assertEqual("".join(x["text"].replace("\n","") for x in candidate["output"]["cues"]),"こんにちは世界")

    def test_filtered_parent_text_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d),cue_text="こんにちは")
            with self.assertRaisesRegex(layout.LayoutError,"FILTERED_TEXT_MISMATCH"): layout.prepare(envelope,sidecar)

    def test_tamper_and_engine_mismatch_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d)); sidecar.write_bytes(sidecar.read_bytes()+b"x")
            with self.assertRaisesRegex(ValueError,"TAMPERED"): layout.prepare(envelope,sidecar)
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d),side_engine="other")
            with self.assertRaisesRegex(ValueError,"BINDING"): layout.prepare(envelope,sidecar)

    def test_invalid_span_and_unsupported_layout_rejected(self):
        bad=segment(); bad.words[1].start=-1
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d),segments=[bad])
            with self.assertRaisesRegex(layout.LayoutError,"TIMESTAMP_EVIDENCE_INCOMPLETE"): layout.prepare(envelope,sidecar)
        huge="あ"*40
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d),segments=[segment(text=huge,words=[word(0,2,huge)])],cue_text=huge)
            with self.assertRaisesRegex(layout.LayoutError,"UNSUPPORTED_WORD_LAYOUT"): layout.prepare(envelope,sidecar)

    def test_overlap_rejected(self):
        one=segment(0,2,"甲",[word(0,2,"甲")]); two=segment(1,3,"乙",[word(1,3,"乙")])
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d),segments=[one,two],cue_text="甲乙")
            with self.assertRaisesRegex(layout.LayoutError,"OVERLAPPING_LAYOUT"): layout.prepare(envelope,sidecar)

    def test_explicit_output_never_overwrites(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d); envelope,sidecar=self.fixture(root); out=root/"result.json"
            layout.write_new(out,layout.prepare(envelope,sidecar)); original=out.read_bytes()
            with self.assertRaisesRegex(layout.LayoutError,"OUTPUT_EXISTS"): layout.write_new(out,{})
            self.assertEqual(out.read_bytes(),original)

    def test_parent_envelope_binding_tamper_rejected(self):
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d)); body=json.loads(envelope.read_text())
            body["payload"]["work_id"]="invented/changed.wav"; envelope.write_text(json.dumps(body))
            with self.assertRaisesRegex(receipts.CandidateReceiptError,"BINDING_MISMATCH"):
                layout.prepare(envelope,sidecar)

    def test_output_path_and_size_guards_precede_writes(self):
        with self.assertRaises(receipts.CandidateReceiptError): layout.write_new(Path("relative.json"),{"x":1})
        with patch.object(layout.ai_outputs,"MAX_REQUEST_BYTES",4):
            with self.assertRaisesRegex(layout.LayoutError,"OUTPUT_SIZE_LIMIT"): layout.write_new(Path.cwd()/"never-created.json",{"long":"value"})
        with patch.object(receipts,"checked_path",side_effect=receipts.CandidateReceiptError("LINKED_PATH_DENIED")):
            with self.assertRaisesRegex(receipts.CandidateReceiptError,"LINKED_PATH_DENIED"):
                layout.write_new(Path.cwd()/"never-created.json",{"x":1})

    def test_cue_limit_checked_during_derivation(self):
        with tempfile.TemporaryDirectory() as d:
            envelope,sidecar=self.fixture(Path(d))
            with patch.object(layout.ai_outputs,"MAX_CUES",0),self.assertRaisesRegex(layout.LayoutError,"CUE_LIMIT"):
                layout.prepare(envelope,sidecar)

if __name__=="__main__": unittest.main()
