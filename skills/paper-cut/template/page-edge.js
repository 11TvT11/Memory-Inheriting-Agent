/* Torn-paper-rip registry primitive, adapted to a canvas path at 1920×1080.
   Retains its seeded fibre table and resist → release ease. Only the exposed
   page moves; the contents underneath keep the composition's global clock. */
(() => {
  'use strict';
  const W=1920,H=1080,N=180, PAD=127;
  const clamp=(x)=>Math.max(0,Math.min(x,1));
  function edgeField(seed) {
    let state=seed>>>0;
    const rand=()=>{state=(Math.imul(1664525,state)+1013904223)>>>0;return state/4294967296;};
    function noise(n) {
      const k=Array.from({length:n+1},()=>rand()*2-1);
      return (v)=>{const x=v*n,i=Math.min(n-1,Math.floor(x)),u=x-i;return k[i]+(k[i+1]-k[i])*u*u*(3-2*u);};
    }
    const wander=noise(6), core=noise(14);
    return Array.from({length:N+1},(_,i)=>{
      const v=i/N;
      return [H*v, 88*(v-.5)+wander(v)*29+(rand()*2-1)*2.4, 9+core(v)*2.3+(rand()*2-1)*1.7];
    });
  }
  const ease=(p)=>p<.30?.20*(p/.30)**2:.20+.80*(1-(1-(p-.30)/.70)**3);
  const fields=Array.from({length:8},(_,i)=>edgeField(0x7a9e11cf+i*117071));
  function path(ctx,rows,front,back) {
    ctx.beginPath();ctx.moveTo(front(rows[0]),0);
    for(const r of rows)ctx.lineTo(front(r),r[0]);
    if(back)for(let i=rows.length-1;i>=0;i--)ctx.lineTo(back(rows[i]),rows[i][0]);
    else{ctx.lineTo(-70,H+1);ctx.lineTo(-70,-1);}
    ctx.closePath();
  }
  function paint(ctx, t, index, hot, drawOld, left=0, drawStock=null) {
    const p=clamp(t);
    if(p>=1)return;
    ctx.save();
    if(left>0){ctx.beginPath();ctx.rect(left,0,W-left,H);ctx.clip();}
    if(p<=0){drawStock?.();drawOld();ctx.restore();return;}
    const e=ease(p), lift=Math.sin(Math.PI*e);
    const x=W+PAD-e*(W-left+2*PAD);
    const table=fields[index%fields.length];
    const bend=(y)=>{const v=y/H;return 25*lift*Math.sin(v*Math.PI)*Math.cos(2.1*v+index*.47);};
    const front=(r)=>x+r[1]+bend(r[0]);
    const core=(r)=>front(r)+r[2]+lift*(9+17*(1-r[0]/H)**2);
    // Shadow and underside are continuous to the page edge, never stroke leaders.
    ctx.save();
    for(let i=5;i>0;i--){
      path(ctx,table,core,r=>core(r)+i*(6+6*lift));
      ctx.fillStyle=`rgba(63,47,28,${(.021+.015*lift)*(6-i)})`;ctx.fill();
    }
    path(ctx,table,front,core);
    const grade=ctx.createLinearGradient(x-52,0,x+62,0);
    grade.addColorStop(0,hot?'#ad8d50':'#a5aa8e');
    grade.addColorStop(.46,'#dbc9a6');grade.addColorStop(.65,'#f6edda');grade.addColorStop(1,'#eee1c6');
    ctx.fillStyle=grade;ctx.fill();
    path(ctx,table,front);ctx.clip();
    // Clear the incoming portrait below the opaque outgoing stock before lifting
    // the collage. Its cut-out alpha must not expose two faces on the same sheet.
    drawStock?.();
    ctx.translate(-(left>0?18:34)*e,-10*lift);
    drawOld();
    ctx.restore();
    if(lift>.12){
      ctx.save();ctx.strokeStyle=`rgba(252,246,230,${.19+.29*lift})`;ctx.lineWidth=1.5;
      ctx.beginPath();table.forEach((r,j)=>j?ctx.lineTo(core(r)-1,r[0]):ctx.moveTo(core(r)-1,r[0]));ctx.stroke();ctx.restore();
    }
    ctx.restore();
  }
  window.DRGPaperEdge={paint};
})();
