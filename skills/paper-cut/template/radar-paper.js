/* Continuous die-cut contour. All vertices remain on their assigned data axes. */
(() => {
  'use strict';
  const clamp=x=>Math.max(0,Math.min(x,1));
  const mix=(a,b,t)=>a+(b-a)*t;
  const unit=Array.from({length:6},(_,i)=>{
    const angle=(-90-i*60)*Math.PI/180;return [Math.cos(angle),Math.sin(angle)];
  });
  const team={base:'#edf0db',baseEdge:'#c4c7aa',rim:'#6b7b65',grid:'#9da988',crease:'#729174',
    dataEdge:'#688368',outline:'#426457',dash:'#39504f',pin:'#f2f4db'};
  const gold={base:'#eee5cf',baseEdge:'#d8c7a7',rim:'#857858',grid:'#b2a185',crease:'#b79356',
    dataEdge:'#b7934e',outline:'#917041',dash:'#634b32',pin:'#fbefca'};
  const channels=h=>[1,3,5].map(k=>Number.parseInt(h.slice(k,k+2),16));
  const inks=Object.keys(team).map(k=>[k,channels(team[k]),channels(gold[k])]);
  const palette=(t)=>t<=0?team:t>=1?gold:Object.fromEntries(inks.map(([k,a,b])=>[k,`rgb(${a.map((v,i)=>Math.round(mix(v,b[i],t))).join(',')})`]));
  function polygon(pts,dx=0,dy=0){
    const q=new Path2D();pts.forEach(([x,y],i)=>i?q.lineTo(x+dx,y+dy):q.moveTo(x+dx,y+dy));q.closePath();return q;
  }
  function create(spec){
    const {cx,cy,axes,normalRadius,topRadius}=spec;
    const normalize=vals=>axes.map((a,i)=>(vals[i]-a.min)/(a.outer-a.min));
    const avg=normalize(axes.map(a=>a.average));
    const point=(r,m=unit.map(()=>1))=>unit.map(([x,y],i)=>[cx+x*r*m[i],cy+y*r*m[i]]);
    const profile=(vals,hot)=>({n:normalize(vals),radius:hot?topRadius:normalRadius,ink:hot?1:0});
    function interpolate(a,b,u){
      u=clamp(u);
      // Reuse exact endpoints. No clipping at the fourth-place ring, or rank-based boosts.
      const s=u===0?a:u===1?b:{n:a.n.map((v,i)=>mix(v,b.n[i],u)),radius:mix(a.radius,b.radius,u),ink:mix(a.ink,b.ink,u)};
      const {n,radius,ink}=s;
      return {n,radius,ink,outer:point(radius),avg:point(radius,avg),data:point(radius,n)};
    }
    function draw(c,s,texture,{alpha=1,lift=0}={}){
      const pal=palette(s.ink), base=polygon(s.outer), top=polygon(s.data);
      const rings=[.25,.5,.75].map(r=>polygon(point(r*s.radius)));
      const spokes=new Path2D();
      for(const [x,y] of s.outer){spokes.moveTo(cx,cy);spokes.lineTo(x,y);}
      c.save(); c.lineJoin='round';
      // The off-white stock underlay stays put; only the die-cut chart scales.
      c.fillStyle=pal.baseEdge;c.save();
      c.shadowColor='rgba(76,59,32,.23)';c.shadowBlur=13;c.shadowOffsetX=5;c.shadowOffsetY=8;
      c.fill(polygon(s.outer,2,4));c.restore();
      c.fillStyle=pal.base;c.fill(base);
      c.strokeStyle=pal.rim;c.lineWidth=2;c.stroke(base);
      c.strokeStyle=pal.grid;c.lineWidth=1.5;
      for(const q of rings)c.stroke(q);
      c.stroke(spokes);
      if(alpha>0){
        c.save();c.globalAlpha*=alpha;
        c.fillStyle=pal.dataEdge;
        c.save();c.shadowColor='rgba(82,61,32,.38)';c.shadowBlur=8+lift*7;
        c.shadowOffsetX=4+lift*2;c.shadowOffsetY=6+lift*3;
        c.fill(polygon(s.data,3+lift,5+lift*2));c.restore();
        c.save();c.clip(top);texture(s.ink);
        c.strokeStyle=pal.crease;c.lineWidth=1.45;c.globalAlpha*=.59;
        for(const q of rings)c.stroke(q);
        c.stroke(spokes);c.stroke(base);
        c.restore();
        c.strokeStyle=pal.outline;c.lineWidth=2.6;c.stroke(top);c.restore();
      }
      c.strokeStyle=pal.dash;c.lineWidth=2;c.setLineDash([9,7]);c.stroke(polygon(s.avg));c.setLineDash([]);
      if(alpha>0){
        c.globalAlpha*=alpha;c.fillStyle=pal.pin;c.strokeStyle=pal.outline;c.lineWidth=1;
        for(const [x,y] of s.data){c.beginPath();c.arc(x,y,4.15,0,Math.PI*2);c.fill();c.stroke();}
      }
      c.restore();
    }
    return {profile,interpolate,draw};
  }
  window.DRGPaperRadar={create};
})();
