const test=require('node:test'),assert=require('node:assert/strict');
const {create}=require('../player-radio.js');
const works=['a','b','c','d'].map(id=>({id,creator:'Fixture',base:id}));
const neighbors={'Fixture/a':[{k:'Fixture/b'},{k:'Fixture/c'},{k:'Fixture/d'},{k:'Fixture/remote'}],'Fixture/c':[{k:'Fixture/a'},{k:'Fixture/d'}]};
function setup(extra={}){return create({works:()=>[...works,{id:'remote:x',creator:'Fixture',base:'remote',remoteOnly:true}],neighbors:()=>neighbors,progress:()=>({b:{sec:20}}),random:()=>0,...extra});}
test('station prefers unheard playable neighbors and does not repeat its seed',()=>{const r=setup();assert.equal(r.start(works[0]),true);assert.equal(r.next().id,'c');assert.equal(r.next().id,'d');assert.equal(r.next(),null);assert.equal(r.snapshot(),null);});
test('layer exclusions leave B independent and remote items never join radio',()=>{const r=setup({excludeIds:()=>['c','d']});r.start(works[0]);assert.equal(r.next().id,'b');});
test('manual play-next precedes the station and preserves queue order',()=>{const r=setup();r.start(works[0]);r.queue(['d'],false);r.queue(['b'],true);assert.equal(r.next().id,'b');assert.equal(r.next().id,'d');});
test('unavailable seed does not replace an existing station or queue',()=>{const r=setup();r.start(works[0]);r.queue(['d'],false);assert.equal(r.start(works[3]),false);assert.equal(r.next().id,'d');});
