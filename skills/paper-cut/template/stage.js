/* Standalone 02 paper-cut stage; identity and all scores come from the project manifest. */
(() => {
  'use strict';
  const D=window.PAPER_EVENT, A=window.DRGPaperArt, edge=window.DRGPaperEdge;
  const FPS=D.fps, END=D.frames/FPS, C=window.PaperChoreography;
  const c=document.getElementById('paper-stage').getContext('2d',{alpha:false});
  const radar=window.DRGPaperRadar.create(A.radar);
  const {cuts,roster,cue,find}=C.create(D,radar,A.radar);
  const assets=new Map();
  const clamp=x=>Math.max(0,Math.min(x,1));
  const out=u=>1-(1-clamp(u))**3;
  const smooth=u=>{u=clamp(u);return u*u*(3-2*u);};
  const step=(t,f=12)=>Math.floor(t*f+1e-5)/f;
  const LEFT=[576,569], RIGHT=[1496,550], CREST=[567,558], TITLE=[1440,544];
  const PORTRAIT_EDGE=1082, DEG=Math.PI/180;
  function layer(l,{x=0,y=0,s=1,sy=1,r=0,a=1,p=LEFT}={}){
    if(a<=0)return;
    const image=assets.get(l.src);
    if(!image?.complete||!image.naturalWidth)return;
    if(x===0&&y===0&&s===1&&sy===1&&r===0&&a===1){c.drawImage(image,l.x,l.y);return;}
    c.save();c.globalAlpha*=clamp(a);
    c.translate(p[0]+x,p[1]+y);if(r)c.rotate(r*DEG);if(s!==1||sy!==1)c.scale(s,s*sy);
    c.drawImage(image,l.x-p[0],l.y-p[1]);c.restore();
  }
  function place(l,t,at,d,{x=0,y=0,s=1,r=0,p=LEFT,arc=0,flex=0,fade=.12,grid=12}={}){
    if(t<at)return;
    if(t>=at+d){layer(l);return;}
    const q=step(t-at,grid),v=out(q/d),rem=1-v;
    const squash=flex*Math.sin(Math.PI*clamp((q/d-.48)/.52))*rem;
    layer(l,{x:x*rem,y:y*rem-arc*Math.sin(Math.PI*v),s:1+(s-1)*rem,sy:1-squash,
      r:r*rem,a:fade?out((q+.027)/fade):1,p});
  }
  function hold(l,t,at,d=.16){
    if(t<at)return;
    if(t>=at+d){layer(l);return;}
    const u=out((t-at)/d);
    layer(l,{y:8*(1-u),a:u});
  }
  function scraps(t,at,x,y,hue,index=0,n=7){
    if(t<at||t>at+.67)return;
    const e=step(t-at,15)/.67;
    for(let k=0;k<n;k++){
      const sign=k%2?1:-1, speed=95+(k*39+index*41)%174;
      const xx=x+sign*(37+((k*31)%85)+speed*e), yy=y-((k*23)%65)-112*e+138*e*e;
      const size=5+((k*11+index)%9);
      c.save();c.translate(xx,yy);c.rotate((index*44+k*71+e*sign*115)*DEG);
      c.globalAlpha=.67*Math.sin(Math.PI*clamp(e/.11+.10)/2)*(1-smooth((e-.35)/.65));
      c.fillStyle=hue[k%hue.length];
      c.beginPath();c.moveTo(-size,0);c.lineTo(-size*.1,-size*.54);c.lineTo(size*.91,-size*.13);
      c.lineTo(size*.68,size*.49);c.lineTo(-size*.67,size*.37);c.closePath();c.fill();c.restore();
    }
  }
  function desk(){layer(A.shared.desk);}
  function intro(t,s){
    const B=A.intro, team=A.teams[s.team];
    place(B.green,t,0,.62,{x:-85,y:47,r:-8,s:.92,p:CREST,fade:0});
    place(B.blue,t,0,.70,{x:52,y:-35,r:6,s:.94,p:CREST,fade:0});
    place(B.disk,t,0,.62,{x:-9,y:24,r:-5,s:.87,p:CREST,fade:0});
    place(team.mark,t,0,.73,{x:-37,y:-51,r:-8,s:1.06,p:CREST,arc:16,flex:.068,fade:0});
    place(team.title,t,.17,.59,{x:356,y:-34,r:8,s:.94,p:TITLE,arc:28,flex:.085});
    place(team.status,t,.55,.52,{x:95,y:71,r:-9,s:1.12,p:[1573,800],arc:47,flex:.11});
    hold(B.stars,t,.49,.24);
    scraps(t,.37,564,364,['#89a943','#4c66a0','#e0d7bf'],s.i,9);
  }
  function hero(t,s){
    const B=A.hero[s.id];
    place(B.under,t,0,.74,{x:145,y:64,r:5,s:.97,p:[1330,555],fade:0});
    place(B.blue,t,.03,.68,{x:198,y:-30,r:-6,s:1.06,p:[1330,555],arc:22});
    const q=smooth((t-.79)/Math.max(.1,(s.endFrame-s.frame)/FPS-.79));
    if(t<.79)place(B.photo,t,.065,.725,{x:206,y:-49,r:6,s:1.035,p:[1288,575],arc:36,flex:.058});
    else{
      const breath=Math.sin(Math.PI*q);
      layer(B.photo,{x:-14*breath,y:-5*breath,s:1+.018*breath,r:-.42*breath,p:[1288,575]});
    }
    place(B.name,t,.20,.64,{x:-223,y:15,r:-6,s:.97,p:[368,545],arc:42,flex:.08});
    scraps(t,.28,612,322,['#bc9753','#eee2bd','#405a85'],s.i,7);
  }
  function statsPortrait(t,s){
    const P=A.players[s.id], R=A.shared;
    const {hot,teamRank}=roster[s.id], key=hot?'gold':'team', dir=teamRank%2?1:-1;
    place(R[key+'Under'],t,0,.68,{x:159,y:18*dir,r:-6*dir,s:.95,p:RIGHT,fade:0});
    place(R[key+'Over'],t,.025,.65,{x:172,y:64,r:6*dir,s:.95,p:RIGHT});
    place(R[key+'Disk'],t,.11,.62,{x:116,y:-30*dir,r:8*dir,s:.84,p:RIGHT,arc:22});
    place(P.portrait,t,.09,.69,{x:191,y:-93*dir,r:8*dir,s:1.055,p:RIGHT,arc:25,flex:.057});
    place(P.name,t,.34,.49,{x:67,y:67,r:-6*dir,s:1.028,p:[1415,892],arc:29,flex:.085});
    place(A.teams[s.team].stamp,t,.30,.44,{x:28,y:-38,r:-5,s:.99,p:[1235,130],arc:18});
    if(hot)place(R.topFlag,t,.49,.45,{x:64,y:-124,r:10,s:1.15,p:[1750,215],arc:44,flex:.12});
  }
  function printReadout(id,t,at){
    const order=[0,5,4,3,2,1];
    A.players[id].stats.forEach((image,i)=>hold(image,t,at+.023*order[i],.12));
  }
  function fibers(ink){
    if(ink<1)layer(A.shared.teamFiber);
    if(ink>0)layer(A.shared.goldFiber,{a:ink});
  }
  function statsRadar(t,s){
    const R=A.shared, q=cue(s,t);
    layer(R.plaque);
    // First page shows a solid paper contour at the six whole-event averages.
    // It then leaves the fixed dashed average reference and reaches the real scores.
    // Within a team the very same paper contour picks up the last shown player.
    radar.draw(c,q.profile,fibers,{lift:Math.sin(Math.PI*q.progress)*.52});
    if(q.oldValues>0)A.players[q.fromName].stats.forEach(image=>layer(image,{a:q.oldValues}));
    if(q.readout)printReadout(q.readout,t,s.stop);
    layer(R.legend);
  }
  function scene(s,t){
    desk();
    if(s.kind==='teamintro')intro(t,s);
    else if(s.kind==='top1photo')hero(t,s);
    else{statsPortrait(t,s);statsRadar(t,s);}
  }
  function paint(t){
    const {s,local}=find(t*FPS+1e-5), last=cuts[s.i-1];
    const end=last?(last.endFrame-last.frame)/FPS:0;
    const hot=s.kind.startsWith('top1');
    c.setTransform(1,0,0,1,0,0);c.globalAlpha=1;
    if(last?.team===s.team&&C.isStats(last)&&C.isStats(s)){
      desk();statsPortrait(local,s);
      if(local<s.turn)edge.paint(c,local/s.turn,s.i,hot,()=>statsPortrait(end,last),PORTRAIT_EDGE,desk);
      statsRadar(local,s);
    }else{
      scene(s,local);
      if(last&&local<s.turn)edge.paint(c,local/s.turn,s.i,hot,()=>scene(last,end));
    }
    layer(A.shared.header);
  }
  function gather(obj,into){
    if(obj?.src){into.add(obj.src);return;}
    if(obj&&typeof obj==='object')Object.values(obj).forEach(x=>gather(x,into));
  }
  const all=new Set();gather(A,all);
  let ready=false;
  const state={t:0};
  const tl=gsap.timeline({paused:true});
  tl.to(state,{t:END,duration:END,ease:'none',onUpdate:()=>{if(ready)paint(state.t);}},0);
  for(const s of cuts)tl.addLabel(`${s.team}-${s.kind}-${roster[s.id]?.name??'page'}`,s.frame/FPS);
  // The timeline exists synchronously, independent of asynchronous image I/O.
  window.PaperCutStage={timeline:tl,get ready(){return ready;},cuts,cue};
  // Predecode the image layers here; timeline registration does not wait on asset I/O.
  const tasks=[...all].map(src=>{
    const im=new Image();assets.set(src,im);im.src=src;return im.decode();
  });
  Promise.all(tasks).then(()=>{ready=true;paint(state.t);}).catch(err=>console.error(err));
})();
