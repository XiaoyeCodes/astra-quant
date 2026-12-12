/* CPU projection for embedded browsers with WebGL disabled or a lost context. */
(() => {
  'use strict';
  const A=window.ASTRA, cv=A.$('deckCanvas'), C=A.C, tau=2*Math.PI;
  const colors={ma7:'#efc27d',ma25:'#bb98ef',ma99:'#67d9c8'};
  let frame=0, drag=null, last=0, model=null, angle=0, pitch=0, zoom=1, lastMove=0;
  function reset(){
    angle=model.ring?(A.camMode==='follow'?0:.26):-.16;
    pitch=model.ring?.4:.24;zoom=1;lastMove=performance.now();
  }
  function update(s){
    const ring=A.viewStyle==='halo', key=[s.focus.symbol,ring,A.camMode,A.holoTrack].join('|');
    const rows=s.candles.slice(ring?-72:-64), n=rows.length;
    if(!n)return;
    const price=s.ticker.last, ind=A.Ind.compute(s.candles,rows.at(-1)[4]);
    const lines=Object.entries(colors).filter(([key])=>A.vis[key]).map(([key,col])=>[ind[key].slice(-n),col]);
    if(A.vis.boll)for(const side of ['up','lo']) lines.push([ind.boll[side].slice(-n),'#719fcf']);
    const levels=A.vis.sr?[...ind.sr.sup,...ind.sr.res].map(l=>[l.price,l.name,'#bcc7d9']):[];
    for(const p of s.positions) if(p.symbol===s.focus.symbol) levels.push([p.entry,'成本',C.gold]);
    if(A.vis.orders) for(const o of s.orders) if(o.symbol===s.focus.symbol) levels.push([o.price,o.side==='buy'?'买':'卖',o.side==='buy'?C.bull:C.bear]);
    const range=[price,...rows.flatMap(x=>[x[2],x[3]]),...lines.flatMap(([vs])=>vs.filter(Number.isFinite))];
    const hi=Math.max(...range),lo=Math.min(...range),gap=Math.max(hi-lo,price*.001);
    const home=model?.key!==key;
    model={key,ring,rows,price,levels,lines,y:p=>((lo+hi)/2-p)*(ring?.95:.82)/gap};
    if(home)reset();
    if(!frame)frame=requestAnimationFrame(draw);
  }
  function draw(ts){
    if(cv.hidden||!model){frame=0;return;}
    frame=requestAnimationFrame(draw);
    if(!A.deckVisible(cv,ts,30))return;
    const {ctx:c,w,h}=A.prep(cv);
    const {rows,price,levels,lines,y,ring}=model,n=rows.length,follow=A.camMode==='follow';
    const dt=Math.min(0.06,(ts-last)/1000);last=ts;
    const free=!A.reduceMotion&&!drag&&ts-lastMove>3000;
    if(free&&ring&&!follow)angle+=dt*.12;
    if(free&&follow)angle*=1-dt*2;
    const yaw=angle+(!ring&&free&&!follow?.20*Math.sin(ts/6800):0);
    const scale=Math.min(h*.415,w*(w>910?.24:.363))*zoom;
    const ca=Math.cos(yaw),sa=Math.sin(yaw),cp=Math.cos(pitch),sp=Math.sin(pitch);
    const ax=follow&&!ring&&A.holoTrack?.68:0,ay=follow&&(ring||A.holoTrack)?y(price):0;
    const project=([x,b,z])=>{
      const d=(x-ax)*sa+z*ca,b2=b-ay,f=scale*4.8/(4.8-d*cp+b2*sp);
      return [w/2+((x-ax)*ca-z*sa)*f,h*.50+(b2*cp+d*sp)*f,d];
    };
    const point=(i,b,r=1)=>{
      if(!ring)return [(i/Math.max(1,n-1)-.5)*2.22,b,r-1];
      const t=(i-n+1)*tau/Math.max(n,8);
      return [r*Math.sin(t),b,r*Math.cos(t)];
    };
    function line(path,color,width=1,fill=null){
      if(path.length<2)return;
      c.beginPath();
      for(const [x,b] of path)c.lineTo(x,b);
      if(fill){c.fillStyle=fill;c.fill();}
      c.lineWidth=width;c.strokeStyle=color;c.stroke();
    }
    function orbit(b,r,col,width=1){
      const path=[];
      for(let i=0;i<=120;i++){
        const t=i*tau/120;
        path.push(project([r*Math.cos(t),b,r*Math.sin(t)]));
      }
      line(path,col,width);
    }
    function glow(p,col,r){
      const g=c.createRadialGradient(...p.slice(0,2),0,...p.slice(0,2),r);
      g.addColorStop(0,'#fff');g.addColorStop(.10,A.alpha(col,.8));g.addColorStop(1,A.alpha(col,0));
      c.fillStyle=g;c.fillRect(p[0]-r,p[1]-r,r*2,r*2);
    }
    c.clearRect(0,0,w,h);
    c.lineJoin='round';c.lineCap='round';
    for(let i=0;i<w/3;i++){
      const a=i*138.28;
      c.fillStyle=A.alpha('#b2d8ff',.10+.13*Math.sin(i));
      c.fillRect(w*(.5+.5*Math.sin(a)),h*(.5+.5*Math.cos(a*3.21)),1,1);
    }
    if(ring){
      for(let i=1;i<9;i++)orbit(.59,.19*i,A.alpha('#789fd0',i===8?.24:.13));
      for(let i=0;i<120;i++){
        const t=i*tau/120;
        line([1.52,i%5?1.49:1.43].map(r=>project([r*Math.cos(t),.59,r*Math.sin(t)])),i%5?'#8aafdf44':'#b6d7ff77');
      }
      line([project([0,-.7,0]),project([0,.59,0])],'#c3dcff2a');
      line([project([0,y(price),0]),project(point(n-1,y(price)))],'#bbd8ff77');
      for(const v of [-.51,.51])orbit(v,1.16,'#829dc933');
    }else{
      for(let i=-11;i<=11;i++){
        line([project([i*.118,.56,-.86]),project([i*.118,.56,1.05])],'#7da3d81c');
        if(i%2===0)line([project([-1.3,.56,i*.08]),project([1.3,.56,i*.08])],'#7da3d81c');
      }
      for(let i=-3;i<=3;i++)line([project([-1.16,i*.15,-.2]),project([1.16,i*.15,-.2])],'#94a9cb33');
      line([project(point(0,y(price))),project(point(n-1,y(price)))],'#bbd8ff88');
    }
    const taken=[];
    c.font='11px '+C.mono;
    for(const [v,label,col] of levels){
      const b=y(v);
      if(Math.abs(b)>.59)continue;
      c.setLineDash([5,5]);
      if(ring)orbit(b,1.09,A.alpha(col,.45));
      else line([project([-1.17,b,0]),project([1.17,b,0])],A.alpha(col,.55));
      c.setLineDash([]);
      const [xx,yy]=project(ring?[1.13*ca,b,-1.13*sa]:[1.16,b,0]);
      if(w>630&&xx+85<w&&taken.every(p=>Math.abs(p-yy)>14)){
        taken.push(yy);c.fillStyle=col;c.fillText(label+' '+A.fmtPx(v),xx,yy);
      }
    }
    const sorted=rows.map((r,i)=>({i,r,d:project(point(i,0))[2]})).sort((a,b)=>a.d-b.d);
    for(const {i,r} of sorted){
      const col=r[4]>=r[1]?C.bull:C.bear;
      const top=Math.min(y(r[1]),y(r[4])),bottom=Math.max(top+.007,y(r[1]),y(r[4]));
      line([project(point(i,y(r[2]))),project(point(i,y(r[3])))],A.alpha(col,.85),1.1);
      const edges=[top,bottom].map(b=>[[-1,-1],[1,-1],[1,1],[-1,1]].map(([a,d])=>project(point(i+a*.35,b,1+d*(ring?.021:.016)))));
      for(const face of edges)line([...face,face[0]],A.alpha(col,.82),.85,A.alpha(col,.15));
      for(let j=0;j<4;j++)line([edges[0][j],edges[1][j]],col,.8);
      line([edges[0][2],edges[0][3],edges[1][3],edges[1][2],edges[0][2]],col,.85,A.alpha(col,.32));
    }
    for(const [vs,col] of lines){
      const path=[];
      vs.forEach((v,i)=>{if(Number.isFinite(v))path.push(project(point(i,y(v),.994)));});
      line(path,A.alpha(col,.1),5);line(path,A.alpha(col,.9),1.8);
    }
    const p=project(point(n-1,y(price)));
    c.globalCompositeOperation='lighter';glow(p,'#b4e0ff',A.reduceMotion?20:22+4*Math.cos(ts*.003));c.globalCompositeOperation='source-over';
    c.textAlign='center';c.font='bold 13px '+C.mono;c.fillStyle='#eff8ff';
    c.shadowColor='#79aeff';c.shadowBlur=7;
    c.fillText(A.fmt(price),p[0],Math.min(p[1],project(point(n-1,y(rows.at(-1)[2])))[1])-12);
    c.shadowBlur=0;c.textAlign='start';
  }
  cv.addEventListener('pointerdown',e=>{drag=e;cv.setPointerCapture(e.pointerId);});
  cv.addEventListener('pointermove',e=>{
    if(!drag||e.pointerId!==drag.pointerId)return;
    angle-=(e.clientX-drag.clientX)*.007;pitch=A.clamp(pitch+(e.clientY-drag.clientY)*.006,-1.35,1.35);
    drag=e;lastMove=performance.now();
  });
  cv.addEventListener('lostpointercapture',()=>{drag=null;lastMove=performance.now();});
  cv.addEventListener('wheel',e=>{
    if(!A.deckWheel(e))return;
    e.preventDefault();zoom=A.clamp(zoom*(e.deltaY<0?1.1:1/1.1),.48,2.3);
  },{passive:false});
  cv.addEventListener('dblclick',()=>{if(model)reset();});
  A.Projection={update};
})();
