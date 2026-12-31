/* Immutable, seek-safe shot plan: motion never relies on the frame before it. */
(() => {
  'use strict';
  const isStats=s=>s?.kind==='player'||s?.kind==='top1radar';
  const smooth=x=>{const u=Math.max(0,Math.min(x,1));return u*u*(3-2*u);};
  function create(event,radar,spec){
    const {fps,frames}=event;
    const roster=Object.fromEntries(event.players.map(p=>[p.id,p]));
    const profiles=Object.fromEntries(event.players.map(p=>[p.id,radar.profile(p.vals,p.hot)]));
    const mean=spec.axes.map(a=>a.average);
    const average={regular:radar.profile(mean,false),hot:radar.profile(mean,true)};
    const previousData=new Map();
    const cuts=event.cuts.map((s,i)=>{
      const isData=isStats(s), last=event.cuts[i-1];
      const prev=isData?previousData.get(s.team)??null:null;
      const variant=!isData?null:!prev?'first':isStats(last)&&last.team===s.team?'direct':'return';
      const morph=variant==='first'?[18,18]:variant==='direct'?[3,16]:variant==='return'?[15,17]:null;
      const start=morph?morph[0]/fps:null;
      const stop=morph?(morph[0]+morph[1])/fps:null;
      const turn=s.kind==='top1photo'?.58:s.kind==='top1radar'?.52:s.kind==='teamintro'?.52:.47;
      if(isData)previousData.set(s.team,s.id);
      return {...s,i,variant,prev,start,stop,turn};
    });
    function cue(s,t){
      if(!isStats(s))return null;
      const p=roster[s.id], target=profiles[s.id];
      const from=s.prev?profiles[s.prev]:average[p.hot?'hot':'regular'];
      const progress=smooth((t-s.start)/(s.stop-s.start));
      return {progress,profile:radar.interpolate(from,target,progress),fromName:s.prev,
        oldValues:s.variant==='direct'&&t<s.start?1-smooth(t/s.start):0,
        readout:t>=s.stop?s.id:null};
    }
    function find(frame){
      const f=Math.min(frames-1e-5,Math.max(0,frame));
      let lo=0,hi=cuts.length;
      while(hi-lo>1){const mid=(lo+hi)>>1;if(f<cuts[mid].frame)hi=mid;else lo=mid;}
      return {s:cuts[lo],local:(f-cuts[lo].frame)/fps};
    }
    return {cuts,roster,cue,find};
  }
  window.PaperChoreography={create,isStats};
})();
