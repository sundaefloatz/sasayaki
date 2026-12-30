const {test}=require('node:test');
const assert=require('node:assert/strict');
const {snapshot,edit,insert}=require('../player-queue.js');
const {create}=require('../player-radio.js');
const works=['a','b','c','d'].map(id=>({id,base:id,creator:'Test'}));
const ids=rows=>rows.map(x=>x.id).join('');
const played=result=>ids(result.order?result.order.map(i=>result.queue[i]):result.queue);

test('queue edits preserve the playing occurrence and protect it from removal',()=>{
  const state=snapshot([...works,works[1]],4);
  assert.equal(edit(state,'remove',4),null);
  assert.equal(edit(state,'remove',1).index,3);
  assert.equal(edit(state,'up',0),null);
  const result=edit(state,'next',0);
  assert.equal(played(result),'bcdba');
  assert.equal(result.index,3);
  assert.equal(played(edit(snapshot(works,0),'move',1,3)),'acdb');
});
test('shuffle edits preserve order, including explicit Play next and remove',()=>{
  const state=snapshot(works,2,[2,3,0,1]);
  const moved=edit(state,'next',3);
  assert.equal(played(moved),'cbda');assert.equal(ids(moved.queue),'abcd');
  const removed=edit(state,'remove',2);
  assert.equal(played(removed),'cdb');assert.equal(removed.index,1);
  assert.equal(played(insert(state,[works[0]],true)),'cadb');
  assert.equal(played(insert(state,[works[3]],false)),'cabd');
  assert.equal(played(insert(state,[works[2]],true)),'ccdab');
});
test('changing radio selections leaves its anchor intact and resumes neighbors',()=>{
  const radio=create({works:()=>works,progress:()=>({}),neighbors:()=>({'Test/a':[{k:'Test/d'}],'Test/c':[{k:'Test/d'}]})});
  radio.start(works[0]);radio.queue(['b','c'],false);radio.replaceQueue(['missing','c']);
  assert.equal(radio.snapshot().anchorKey,'Test/a');
  assert.equal(radio.next().id,'c');assert.equal(radio.next().id,'d');
});
