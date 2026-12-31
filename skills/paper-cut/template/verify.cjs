// Verify all six axes at endpoints and intermediate poses, independent of the browser.
'use strict';
const assert=require('node:assert/strict'),fs=require('node:fs'),path=require('node:path');
global.window={};
for(const f of ['event.js','assets/layers.js','radar-paper.js','choreography.js']) require(path.join(__dirname,f));
const {PAPER_EVENT:D,DRGPaperArt:A,DRGPaperRadar:R,PaperChoreography:C}=window;
const stage=C.create(D,R.create(A.radar),A.radar), {axes,cx,cy}=A.radar;
const seen=new Set(); const last=new Map(); const proof=[];
const close=(x,y)=>assert.ok(Math.abs(x-y)<1e-7,`${x} != ${y}`);
const list=(obj)=>{if(obj?.src){assert.ok(fs.statSync(path.join(__dirname,obj.src)).size);return;} if(obj&&typeof obj==='object')Object.values(obj).forEach(list);};list(A);
for(const s of stage.cuts){
  assert.equal(s.frame,stage.cuts[s.i-1]?.endFrame??0);
  assert.equal(stage.find(s.endFrame-1).s,s);
  if(!C.isStats(s))continue;
  assert.ok(!seen.has(s.id)); seen.add(s.id);
  const p=stage.roster[s.id], prev=last.get(s.team);
  assert.equal(s.prev,prev?.id??null);
  assert.equal(s.variant,prev?(C.isStats(stage.cuts[s.i-1])?'direct':'return'):'first');
  if(p.hot)assert.equal(stage.cuts[s.i-1].kind,'top1photo');
  const samples=[1,.75,.5,.25,0];
  for(const z of samples){
    const q=stage.cue(s,z===1?s.stop:z===0?s.start:s.start+(s.stop-s.start)*z),g=q.profile,u=z*z*(3-2*z);
    assert.equal(q.readout,z===1?s.id:null);close(q.progress,u);
    for(let i=0;i<6;i++){
      const a=axes[i],from=prev?prev.vals[i]:a.average,v=from+(p.vals[i]-from)*u;
      const n=(v-a.min)/(a.outer-a.min);close(g.n[i],n);
      const t=(-90-i*60)*Math.PI/180;
      close(g.data[i][0],cx+Math.cos(t)*g.radius*n);close(g.data[i][1],cy+Math.sin(t)*g.radius*n);
      assert.equal(p.vals[i]>a.outer,p.ranks[i]<=3);
    }
  }
  proof.push({id:s.id,variant:s.variant,start:s.frame+Math.round(s.start*D.fps),end:s.frame+Math.round(s.stop*D.fps),hold:Math.min(s.endFrame-1,s.frame+51)});
  last.set(s.team,p);
}
assert.equal(seen.size,D.players.length);assert.equal(stage.cuts.at(-1).endFrame,D.frames);
fs.writeFileSync(path.join(__dirname,'qa-plan.json'),JSON.stringify({fps:D.fps,frames:D.frames,motion:proof},null,2)+'\n');
console.log(`${seen.size} profiles and all intermediate poses verified; ${D.frames} frames.`);
