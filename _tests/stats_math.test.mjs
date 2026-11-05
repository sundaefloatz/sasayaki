// Headless check of stats.html's pure aggregation block (between the /*@stats-math-begin*/ … /*@stats-math-end*/
// markers). Run from the repo root:   node --test _tests/stats_math.test.mjs   (Node 24 wants file paths, not a directory)
// It slices the LIVE stats.html, so it always exercises the shipped code. Each test body switches process.env.TZ
// (Asia/Tokyo, America/Chicago) and asserts the switch actually took; if this Node build ignores runtime TZ changes
// the tests for the other zone SKIP loudly -- then run twice with $env:TZ set before launching node.
import {test} from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';

const html=fs.readFileSync(new URL('../stats.html',import.meta.url),'utf8');
const m=html.match(/\/\*@stats-math-begin\*\/([\s\S]*?)\/\*@stats-math-end\*\//);
assert.ok(m,'stats.html must carry the @stats-math markers');
// Evaluate in THIS realm, not vm.createContext: node:assert/strict compares prototypes, so vm-realm objects fail deepEqual.
const {aggregateBeats,localDayKey,normId}=new Function(m[1]+';return {aggregateBeats,localDayKey,normId};')();

const L=(y,mo,d,h=0,mi=0)=>new Date(y,mo-1,d,h,mi).getTime()/1000;   // LOCAL wall clock -> unix seconds (after TZ is set)
const beat=(ts,id='w1',delta=20)=>({id,sec:0,delta,ts});
const BYID={'w1':{creator:'Alpha'},'w2':{creator:'Beta'},'c/f.mp3':{creator:'Gamma'}};
const sum=(o,keys)=>keys.reduce((s,k)=>s+(o[k]||0),0);
const WANT_OFFSET={'Asia/Tokyo':-540,'America/Chicago':360};   // getTimezoneOffset() on a January date (no DST)
function useTZ(t,tz){process.env.TZ=tz;const off=new Date(2026,0,15).getTimezoneOffset();
  if(off!==WANT_OFFSET[tz]){t.skip(`process.env.TZ=${tz} did not take (offset ${off}); rerun with $env:TZ='${tz}' set before node`);return false;}
  return true;}

for(const tz of ['Asia/Tokyo','America/Chicago']){
  test(`${tz}: a late-evening beat keys to the LOCAL day, hour and weekday`,t=>{if(!useTZ(t,tz))return;
    const A=aggregateBeats([beat(L(2026,3,10,23,30))],L(2026,3,11,1,0),BYID,new Set());
    assert.equal(A.dayKeys.length,30);assert.equal(A.dayKeys[29],'2026-03-11');assert.equal(A.dayKeys[28],'2026-03-10');assert.equal(A.dayKeys[0],'2026-02-10');
    assert.equal(A.byDaySec['2026-03-10'],20);assert.equal(A.byHourWeekday['2-23'],20);   // 2026-03-10 is a Tuesday, 23:xx local
    assert.equal(A.daysActive.size,1);assert.equal(A.byCreatorSec.Alpha,20);assert.equal(A.creatorsTouched,1);
  });
  test(`${tz}: 30 distinct consecutive local keys across the spring-forward DST change`,t=>{if(!useTZ(t,tz))return;
    const A=aggregateBeats([],L(2026,3,20,12,0),BYID,new Set());   // 2026-02-19 .. 2026-03-20 spans 2026-03-08 (US DST start)
    assert.equal(new Set(A.dayKeys).size,30);assert.equal(A.dayKeys[29],'2026-03-20');
    for(let i=1;i<30;i++){const [y,mo,d]=A.dayKeys[i].split('-').map(Number);assert.equal(localDayKey(new Date(y,mo-1,d-1)),A.dayKeys[i-1]);}
  });
  test(`${tz}: total seconds are conserved (30-day window + older == all-time)`,t=>{if(!useTZ(t,tz))return;
    const now=L(2026,9,15,20,0);
    const beats=[beat(now-3600,'w1',20),beat(now-10*86400,'w2',35),beat(now-45*86400,'w1',50),beat(now-200*86400,'w2',5)];
    const A=aggregateBeats(beats,now,BYID,new Set());
    assert.equal(A.secAll,110);assert.equal(sum(A.byDaySec,A.dayKeys)+A.older,110);assert.equal(A.older,55);
    assert.equal(A.secWeek,20);assert.equal(A.secMonth,55);   // rolling windows, by decision
  });
  test(`${tz}: zero activity yields empty structures, never NaN`,t=>{if(!useTZ(t,tz))return;
    const A=aggregateBeats([],L(2026,9,15,20,0),BYID,new Set(['x']));
    assert.equal(A.secAll,0);assert.equal(A.older,0);assert.equal(A.maxDay,1);assert.equal(A.maxCell,1);
    assert.equal(Object.keys(A.byWork).length,0);assert.equal(A.daysActive.size,0);assert.equal(A.worksFinished,1);assert.equal(A.creatorsTouched,0);
  });
  test(`${tz}: one active day lands on exactly one day key and one heat cell`,t=>{if(!useTZ(t,tz))return;
    const now=L(2026,9,15,20,0);const A=aggregateBeats([beat(L(2026,9,13,14,5)),beat(L(2026,9,13,14,25))],now,BYID,new Set());
    assert.equal(A.daysActive.size,1);assert.equal(A.byDaySec['2026-09-13'],40);
    assert.equal(Object.keys(A.byHourWeekday).length,1);assert.equal(A.byHourWeekday['0-14'],40);   // 2026-09-13 is a Sunday
    assert.equal(A.byWork.w1.first,L(2026,9,13,14,5));assert.equal(A.byWork.w1.last,L(2026,9,13,14,25));assert.equal(A.byWork.w1.sec,40);
  });
  test(`${tz}: separator-mismatched ids still attribute to their creator; unmatched ones bucket under ''`,t=>{if(!useTZ(t,tz))return;
    const A=aggregateBeats([beat(L(2026,9,15,10,0),'c\\f.mp3',20),beat(L(2026,9,15,11,0),'zzz/unknown.mp3',7)],L(2026,9,15,20,0),BYID,new Set());
    assert.equal(A.byCreatorSec.Gamma,20);assert.equal(A.byCreatorSec[''],7);assert.equal(A.creatorsTouched,1);
    assert.equal(normId('a\\b\\c.mp3'),'a/b/c.mp3');assert.equal(normId(null),'');
  });
  test(`${tz}: the '\\' and '/' spellings of one work collapse to ONE history row and ONE work touched`,t=>{if(!useTZ(t,tz))return;
    const A=aggregateBeats([beat(L(2026,9,14,10,0),'c\\f.mp3',20),beat(L(2026,9,15,11,0),'c/f.mp3',30)],L(2026,9,15,20,0),BYID,new Set());
    assert.equal(Object.keys(A.byWork).length,1);assert.equal(A.byWork['c/f.mp3'].sec,50);assert.equal(A.byWork['c/f.mp3'].first,L(2026,9,14,10,0));
    assert.equal(A.byCreatorWorks.Gamma.size,1);assert.equal(A.byCreatorSec.Gamma,50);
  });
  test(`${tz}: a future-dated beat (clock skew) never inflates the rolling cards but is still conserved`,t=>{if(!useTZ(t,tz))return;
    const now=L(2026,9,15,20,0);const A=aggregateBeats([beat(now+2*86400,'w1',20),beat(now-60,'w1',10)],now,BYID,new Set());
    assert.equal(A.secWeek,10);assert.equal(A.secMonth,10);assert.equal(A.secAll,30);assert.equal(sum(A.byDaySec,A.dayKeys)+A.older,30);
  });
  test(`${tz}: malformed beats are ignored without poisoning the keys`,t=>{if(!useTZ(t,tz))return;
    const A=aggregateBeats([{id:'w1',delta:20,ts:'nope'},{id:'w1',delta:0,ts:L(2026,9,15,1,0)},beat(L(2026,9,15,1,0),'w1',10)],L(2026,9,15,20,0),BYID,new Set());
    assert.equal(A.secAll,10);assert.ok(!Object.keys(A.byDaySec).some(k=>/NaN/.test(k)));assert.equal(sum(A.byDaySec,A.dayKeys)+A.older,10);
  });
}
