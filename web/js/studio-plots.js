/* Charts are drawn entirely from validated local bars and marked account samples. */
(() => {
  'use strict';
  let release;
  const green = '#62dfc2', red = '#fa876f', silver = '#8fa3c2', accent = '#8eb3fa';
  const numeric = (v, digits = 2) => Number(v).toLocaleString('en-US', {
    minimumFractionDigits: digits, maximumFractionDigits: digits
  });
  const day = t => new Date(t).toISOString().replace('T', ' ').slice(0, 16);
  const clamp = (n, a, b) => Math.max(a, Math.min(n, b));
  function clear() {
    if (release) release();
    release = null;
  }
  function spark(values) {
    const n = values.length;
    if (n < 2) return '';
    const lo = Math.min(...values), spread = Math.max(...values) - lo;
    const path = values.map((v,i) => (i ? 'L' : 'M') + (i*86/(n-1)).toFixed(1) + ' ' +
      (spread ? 29 - 26 * (v - lo)/spread : 16).toFixed(1)).join('');
    const color = values[n-1] >= values[0] ? green : red;
    return '<svg class="spark" viewBox="0 0 86 32" aria-hidden="true" fill="none">' +
      '<path d="'+path+'L86 32H0Z" fill="'+color+'" opacity=".06"/>' +
      '<path d="'+path+'" stroke="'+color+'" stroke-width="1.5" stroke-linejoin="round"/></svg>';
  }
  function display(rows, equity = false, initial = 0, withBenchmark = true) {
    clear();
    const el = document.querySelector('#plot'), label = document.querySelector('#readout');
    if (!el || !rows.length) return;
    const ctx = el.getContext('2d');
    const times = rows.map(r => equity ? r.ts : r[0]), n = rows.length;
    let high = initial;
    const dd = equity ? rows.map(r => {
      high = Math.max(high, r.equity);
      return r.dd ?? (high ? 1-r.equity/high : 0);
    }) : [];
    let index = -1, width = 0, height = 0, toX;
    function line(x, y, end, bottom, color, dash = []) {
      ctx.beginPath(); ctx.setLineDash(dash); ctx.lineWidth = 1; ctx.strokeStyle = color;
      ctx.moveTo(x,y); ctx.lineTo(end,bottom); ctx.stroke(); ctx.setLineDash([]);
    }
    function txt(s,x,y,color = silver, align = 'left') {
      ctx.textAlign = align; ctx.fillStyle = color; ctx.fillText(s,x,y);
    }
    function draw() {
      const w = width, h = height;
      if (w < 80 || h < 80) return;
      ctx.clearRect(0,0,w,h);
      const small = w < 540, left = 4, right = w-(small?69:87), top = 14;
      const bottom = Math.floor(h*.74), end = h-26, volTop = bottom+17;
      const size = (right-left)/n;
      const pos = i => left + size*(i+.5);
      toX = equity && n > 1 ? i => left + 4 + (right-left-9)*(times[i]-times[0])/(times[n-1]-times[0]) : pos;
      const lo = Math.min(...rows.map(r => equity ? (withBenchmark?Math.min(r.equity,r.benchmark):r.equity) : r[3]));
      const hi = Math.max(...rows.map(r => equity ? (withBenchmark?Math.max(r.equity,r.benchmark):r.equity) : r[2]));
      const pad = Math.max((hi-lo)*.09, hi*.0001, .001);
      const span = hi-lo+2*pad;
      const y = v => top+(bottom-top)*(hi+pad-v)/span;
      const fmt = v => numeric(v, span > 5000 ? 0 : 2);
      ctx.font = (small?10:11) + 'px AstroMono, monospace';
      ctx.textBaseline = 'middle';
      const levels = 5;
      for (let i = 0; i <= levels; i++) {
        const v = hi+pad-span*i/levels, row = Math.round(y(v))+.5;
        line(left,row,right,row,'#23303d');
        txt(fmt(v),right+8,row);
      }
      const columns = small ? 3 : 6;
      const multi = times[n-1]-times[0] > 360*86400000;
      for (let j = 0; j < columns; j++) {
        const i = Math.round((n-1)*(j+.37)/columns);
        if (i === 0 && j) continue;
        const fraction=(j+.37)/columns;
        const x = Math.round(equity&&n>1?left+4+(right-left-9)*fraction:toX(i))+.5;
        const dt=day(equity?times[0]+(times[n-1]-times[0])*fraction:times[i]);
        line(x,top,x,end,'#1b2833');
        txt(multi ? dt.slice(0,7) : dt.slice(5,10) + (n>1 && times[n-1]-times[0]<columns*86400000 ? ' '+dt.slice(11,13)+'h':''),
          clamp(x,31,right-27),h-9,silver,'center');
        if (n < columns) break;
      }
      if (!equity) {
        const candle = Math.max(1,Math.min(17,Math.floor(size*.69)));
        const maxVol = Math.max(...rows.map(r=>r[5]),.000001);
        rows.forEach(([,o,hi,lo,c,v],i) => {
          const x = Math.round(toX(i))+.5, col = c>=o?green:red;
          line(x,y(hi),x,y(lo),col);
          ctx.fillStyle = col;
          ctx.fillRect(x-candle/2,Math.min(y(o),y(c)),candle,Math.max(1,Math.abs(y(c)-y(o))));
          ctx.globalAlpha = .45;
          ctx.fillRect(x-candle/2,end,candle,-(end-volTop)*v/maxVol);
          ctx.globalAlpha = 1;
        });
        const last = rows[n-1], ly = y(last[4]), ink = last[4]>=last[1]?green:red;
        line(left,ly,right,ly,ink+'83',[5,4]);
        ctx.fillStyle = ink; ctx.fillRect(right,ly-9,w-right,18);
        txt(numeric(last[4]),right+4,ly,'#091718');
        txt('VOL',right+8,volTop+7);
      } else {
        function curve(points,color,thickness,base,fillAlpha) {
          ctx.strokeStyle = color; ctx.lineWidth = thickness; ctx.lineJoin='round'; ctx.beginPath();
          points.forEach((p,i) => i?ctx.lineTo(toX(i),p):ctx.moveTo(toX(i),p));
          if (n === 1) ctx.lineTo(toX(0)+3,points[0]);
          ctx.stroke();
          ctx.lineTo(toX(n-1),base); ctx.lineTo(toX(0),base); ctx.closePath();
          ctx.fillStyle=color; ctx.globalAlpha=fillAlpha; ctx.fill(); ctx.globalAlpha=1;
        }
        if(withBenchmark) curve(rows.map(r=>y(r.benchmark)),accent,1.6,bottom,.018);
        curve(rows.map(r=>y(r.equity)),green,2,bottom,.06);
        const worst = Math.max(.0001,...dd);
        line(left,volTop,right,volTop,'#283643');
        curve(dd.map(v=>volTop+(end-volTop)*v/worst),red,1,volTop,.18);
        txt('回撤',right+8,volTop+4);
        txt('-'+numeric(Math.max(...dd)*100)+'%',right+8,end-6,red);
      }
      const i = index < 0 ? n-1 : index, r=rows[i];
      if (index >= 0) {
        const x=toX(i), yy=y(equity?r.equity:r[4]);
        line(x,top,x,end,silver,[3,3]); line(left,yy,right,yy,silver,[3,3]);
        ctx.fillStyle='#e7efef'; ctx.beginPath(); ctx.arc(x,yy,3,0,2*Math.PI); ctx.fill();
      }
      label.textContent = day(times[i]) + ' UTC　' + (equity
        ? '组合 '+numeric(r.equity)+(withBenchmark?'　基准 '+numeric(r.benchmark):'')+'　回撤 '+numeric(dd[i]*100)+'%　仓位 '+numeric(r.gross*100,1)+'%'
        : ['开','高','低','收','量'].map((t,j)=>t+' '+numeric(r[j+1])).join('　'));
    }
    const resize = () => {
      const rect = el.getBoundingClientRect();
      width = Math.floor(rect.width); height = Math.floor(rect.height);
      const scale = Math.min(3, window.devicePixelRatio || 1);
      el.width = Math.round(width*scale); el.height = Math.round(height*scale);
      ctx.setTransform(scale,0,0,scale,0,0);
      draw();
    };
    const observer = new ResizeObserver(resize);
    observer.observe(el);
    const move = ev => {
      const x = ev.clientX-el.getBoundingClientRect().left;
      if (!toX) return;
      let closest = 0;
      for(let i=1; i<n; i++) if(Math.abs(toX(i)-x)<Math.abs(toX(closest)-x)) closest=i;
      if (index !== closest) { index=closest; draw(); }
    };
    const reset = () => { index=-1; draw(); };
    const keys = ev => {
      if (ev.key !== 'ArrowLeft' && ev.key !== 'ArrowRight') return;
      ev.preventDefault();
      index=clamp((index<0?n-1:index)+(ev.key==='ArrowLeft'?-1:1),0,n-1); draw();
    };
    el.addEventListener('pointermove',move);
    el.addEventListener('pointerleave',reset);
    el.addEventListener('keydown',keys);
    resize();
    document.fonts.ready.then(()=>{ if(el.isConnected) draw(); });
    release = () => {
      observer.disconnect();
      el.removeEventListener('pointermove',move); el.removeEventListener('pointerleave',reset);
      el.removeEventListener('keydown',keys);
    };
  }
  window.StudioPlots = { display, spark, clear };
})();
