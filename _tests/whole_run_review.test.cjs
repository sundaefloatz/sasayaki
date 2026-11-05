const test=require('node:test');
const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../ai-outputs.js'),'utf8');
const block=source.slice(source.indexOf('  /* PAIR_REVIEW_BEGIN'),source.indexOf('  function buttons()'));
const clickCode=source.slice(source.indexOf("  document.querySelectorAll('[data-pair]').forEach(button=>button.onclick=async()=>{"),source.indexOf("  $('acceptConfirm').onchange"));
const A='a'.repeat(32),B='b'.repeat(32);
const savedRun=(id,role='translation')=>({run_id:id,work_id:'Fixture/work.mp3',role,status:'completed',engine:{model_id:'fixture-'+id[0]},parameters:{}});
function fixture(role='translation',scope='cues'){
  const note={value:''},button={dataset:{pair:'prefer_a'}};
  const side=(name,id)=>({name,run:savedRun(id,role),outputState:'ready',selected:null,seq:0,sourceSeq:0,controller:null,sourceController:null,rows:[],next:null});
  const context=vm.createContext({state:{work:'Fixture/work.mp3',role,pairScope:scope,saving:false},
    sides:{A:side('A',A),B:side('B',B)},$:()=>note,cleanId:value=>String(value||'').replace(/\\/g,'/'),
    document:{querySelectorAll:()=>[button]},status:()=>{},saveReview:async payload=>payload});
  vm.runInContext(block,context);vm.runInContext(clickCode,context);
  return {context,note,button};
}
function plain(value){return JSON.parse(JSON.stringify(value));}
function deferred(){let resolve;const promise=new Promise(yes=>resolve=yes);return {promise,resolve};}

test('research and zero-cue sound scans can compare whole saved runs without fabricating cue identities',()=>{
  for(const role of ['research','sound_cues']){
    const f=fixture(role,'whole');f.note.value='  A explains its limitations.  ';
    const payload=plain(f.context.pairReviewPayload('prefer_a'));
    assert.deepEqual(payload,{kind:'comparison',run_id:A,other_run_id:B,verdict:'prefer_a',note:'A explains its limitations.'});
    assert.equal('cue_id' in payload,false);assert.equal('other_cue_id' in payload,false);
    f.context.state.pairScope='cues';assert.equal(f.context.pairReviewPayload('prefer_a'),null,'untimed output cannot silently become a whole-run vote');
  }
});

test('cue comparisons require both explicit selections and retain different original cue IDs',()=>{
  const f=fixture();assert.equal(f.context.pairReady(),false);
  f.context.sides.A.selected={cue_id:'original-7'};assert.equal(f.context.pairReady(),false);
  f.context.sides.B.selected={cue_id:'original-12'};
  assert.deepEqual(plain(f.context.pairReviewPayload('both_wrong')),{kind:'comparison',run_id:A,other_run_id:B,verdict:'both_wrong',cue_id:'original-7',other_cue_id:'original-12'});
  f.context.state.pairScope='whole';const payload=f.context.pairReviewPayload('no_preference');
  assert.equal('cue_id' in payload,false,'explicit whole scope ignores any leftover selections');
});

test('same run, wrong work/role, failed status, loading/error and active save all block pair judgments',()=>{
  const changes=[f=>f.context.sides.B.run.run_id=A,f=>f.context.sides.B.run.role='translation',
    f=>f.context.sides.B.run.work_id='Different/work.mp3',f=>f.context.sides.B.run.status='failed',
    f=>f.context.sides.B.outputState='loading',f=>f.context.sides.B.outputState='error',
    f=>f.context.sides.A.outputState='empty',f=>f.context.state.saving=true];
  for(const change of changes){const f=fixture('research','whole');change(f);assert.equal(f.context.pairReviewPayload('prefer_b'),null);}
});

test('whole saved sample scope identifies the exact source span and does not claim the full work',()=>{
  const f=fixture('translation','whole'),run=f.context.sides.A.run;
  run.parameters.selection={start_ordinal:101,cue_count:24,source_total_cues:500,full_source:false};
  assert.equal(f.context.savedScope(run),'saved sample only · cues 101–124 of 500');
  assert.equal(f.context.savedScope(f.context.sides.B.run),'entire saved run');
  assert.equal(f.context.runIdentity(run,A),'fixture-a · run '+A);
  assert.equal(f.context.runIdentity(null,A),'Model unavailable · run '+A);
});

test('pair rationale is optional and bounded at 2048 characters',()=>{
  const f=fixture('research','whole');
  assert.equal('note' in f.context.pairReviewPayload('both_acceptable'),false);
  f.note.value='x'.repeat(2048);assert.equal(f.context.pairReviewPayload('prefer_a').note.length,2048);
  f.note.value='x'.repeat(2049);assert.equal(f.context.pairReviewPayload('prefer_a'),null);
});

test('reading another page preserves whole-run rationale but clears a cue-pair rationale and blocks pending judgments',()=>{
  for(const scope of ['whole','cues']){
    const f=fixture('research',scope);f.note.value='Draft while reading';f.context.sides.A.selected={cue_id:'a-1'};
    f.context.stopSide(f.context.sides.A);
    assert.equal(f.note.value,scope==='whole'?'Draft while reading':'');
    assert.equal(f.context.sides.A.selected,null);assert.equal(f.context.pairReady(),false);
  }
});

test('successful old-pair save cannot clear a note typed for a changed run or scope',async()=>{
  for(const change of [f=>f.context.sides.B.run.run_id='c'.repeat(32),f=>f.context.state.pairScope='cues']){
    const f=fixture('research','whole'),gate=deferred();let sent;
    f.context.saveReview=payload=>{sent=plain(payload);return gate.promise;};f.note.value='Original reason';
    const saving=f.button.onclick();change(f);f.note.value='New reason';gate.resolve({kind:'comparison'});await saving;
    assert.equal(sent.note,'Original reason');assert.equal(sent.other_run_id,B);assert.equal(f.note.value,'New reason');
  }
});

test('successful unchanged judgment clears its own rationale; failure or a later edit keeps it',async()=>{
  const f=fixture('research','whole');f.note.value='Saved reason';await f.button.onclick();assert.equal(f.note.value,'');
  f.context.saveReview=async()=>null;f.note.value='Retry reason';await f.button.onclick();assert.equal(f.note.value,'Retry reason');
  const gate=deferred();f.context.saveReview=()=>gate.promise;
  const saving=f.button.onclick();f.note.value='Edited while saving';gate.resolve({kind:'comparison'});await saving;
  assert.equal(f.note.value,'Edited while saving');
});
