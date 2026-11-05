const test=require('node:test');
const assert=require('node:assert/strict');
const {collect}=require('../search-suggestions.js');
const rows=Array.from({length:13250},(_,i)=>({creator:'Creator '+i,title:'Title '+i,tags:['shared','quiet']}));
test('suggestions are bounded while a match beyond the former first-1500 cutoff remains discoverable',()=>{
  assert.equal(collect(rows,'Title').length,20);
  assert.deepEqual(collect(rows,'Title 13249'),['Title 13249']);
  assert.deepEqual(collect(rows,'Creator 13249'),['Creator 13249']);
});
test('empty and semantic queries do not allocate a hidden catalog-sized option list',()=>{
  assert.deepEqual(collect(rows,''),[]);
  assert.deepEqual(collect(rows,'~ quiet'),[]);
  assert.deepEqual(collect(rows,'@ moment'),[]);
});
test('translated tags, language-specific titles, uniqueness and case-insensitive matching survive',()=>{
  const input=[{creator:'山',ja:'夜の朗読',tags:['quiet','quiet']},{creator:'山',ja:'夜の朗読',tags:['quiet']}];
  assert.deepEqual(collect(input,'朗読',{titleOf:w=>w.ja}),['夜の朗読']);
  assert.deepEqual(collect(input,'CALM',{tagOf:()=> 'Calm'}),['Calm']);
  assert.deepEqual(collect(input,'山'),['山']);
});
