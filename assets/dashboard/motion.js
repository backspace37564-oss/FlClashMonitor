/* App Motion Design. Framework-free, scoped to one document.
   Position is in caller units, velocity in units/second. */
(() => {
  'use strict';
  function create(mode = 'normal') {
    const media = matchMedia('(prefers-reduced-motion: reduce)');
    const players = new Set(), slots = new WeakMap(), springs = new Set(), listeners = new Set();
    const reduced = () => mode === 'reduce' || media.matches;
    const factor = () => reduced() ? 0 : mode === 'slow' ? 2.4 : mode === 'quick' ? .65 : 1;
    function sync() {
      document.documentElement.style.setProperty('--motion-scale', String(factor()));
      for (const a of [...players]) {
        if (reduced()) { try { a.finish(); } catch { a.cancel(); } }
        else a.updatePlaybackRate(1 / factor());
      }
      if (reduced()) for (const s of [...springs]) s.jump(s.target);
      for (const fn of listeners) fn(reduced(),mode);
    }
    function play(node, frames, ms = 180, opts = {}) {
      // Final UI is the underlying DOM. Canceling a previous run must never commit business state.
      const {slot='main', easing='cubic-bezier(.22,.74,.18,1)', ...rest} = opts;
      if (!node) return;
      let map = slots.get(node);
      if (!map) slots.set(node, map = new Map());
      map.get(slot)?.cancel();
      if (reduced() || !node.animate || !(ms>0)) return;
      const a = node.animate(frames,{duration:ms, easing,...rest});
      a.playbackRate = 1 / factor();
      map.set(slot,a);
      players.add(a);
      const release=()=>{ if (map.get(slot)===a) map.delete(slot); players.delete(a); };
      a.finished.then(release,release);
      return a;
    }
    function positions(nodes,key=n=>n.dataset.key) {
      const rects = new Map();
      for (const n of nodes) {
        const k=key(n), r=n.getBoundingClientRect();
        if (k!=null && r.width && r.height) rects.set(k,r);
      }
      return rects;
    }
    function flip(before, nodes, ms=215, key=n=>n.dataset.key) {
      const all = Array.from(nodes);
      for (const n of all) slots.get(n)?.get('layout')?.cancel();
      if (reduced()) return;
      const after=positions(all,key);
      for (const n of all) {
        const k=key(n), a=before.get(k), b=after.get(k);
        if (!a || !b) continue;
        const x=a.left-b.left, y=a.top-b.top;
        if (Math.abs(x)+Math.abs(y)<.25) continue;
        play(n, [{translate:x+'px '+y+'px'}, {translate:'0px 0px'}],ms,{slot:'layout'});
      }
    }
    function spring(initial, paint, {frequency=3.6,damping=.94,precision=.001,onRest=()=>{}}={}) {
      if (!(frequency>0 && damping>0 && precision>0)) throw new RangeError('Positive spring parameters required');
      const w=2*Math.PI*frequency, z=damping;
      let x=initial, v=0, to=initial, frame=0, last=0;
      function halt(){cancelAnimationFrame(frame);frame=0;springs.delete(s);}
      function jump(value){halt();x=to=value;v=0;paint(x);onRest(x);}
      function step(now) {
        const scale=factor();
        if (!scale || now-last>800) return jump(to);
        const dt=Math.max(0,(now-last)/1000/scale);last=now;
        const y=x-to, d=z*w, e=Math.exp(-d*dt);
        let c,h;
        if (Math.abs(z-1)<.00001) { c=e; h=e*dt; }
        else if (z<1) {
          const a=w*Math.sqrt(1-z*z);
          c=e*Math.cos(a*dt);h=e*Math.sin(a*dt)/a;
        } else {
          const a=w*Math.sqrt(z*z-1), a1=Math.exp((-d+a)*dt), a2=Math.exp((-d-a)*dt);
          c=(a1+a2)/2;h=(a1-a2)/(2*a);
        }
        x=to+y*c+(v+d*y)*h;
        v=v*c-(d*v+w*w*y)*h;
        if (Math.abs(x-to)<precision && Math.abs(v)<precision*w) return jump(to);
        frame=requestAnimationFrame(step);
        paint(x);
      }
      const s={
        get value(){return x;}, get target(){return to;}, get velocity(){return v;},
        set(value, velocity=0){halt();x=to=value;v=velocity;paint(x);},
        to(value, velocity) {
          to=value;
          if (velocity!=null) v=velocity;
          if (reduced() || (x===to && !v)) return jump(to);
          if (!frame) {last=performance.now();springs.add(s);frame=requestAnimationFrame(step);}
        },
        stop:halt,jump
      };
      return s;
    }
    media.addEventListener?.('change',sync);
    sync();
    return {reduced,factor,play,positions,flip,spring,
      get mode(){return mode;},
      modeTo(value){mode=value;sync();},
      observe(fn){listeners.add(fn);return ()=>listeners.delete(fn);},
      destroy(){
        media.removeEventListener?.('change',sync);
        for (const s of [...springs]) s.stop();
        for (const a of [...players]) a.cancel();
        listeners.clear();
      }
    };
  }
  // Estimate terminal velocity in units/second from the recent uninterrupted movement.
  function tracker(position, now=performance.now()) {
    let points=[[position,now]], direction=0;
    return {
      add(value, time=performance.now()) {
        const last=points[points.length-1];
        if(time<last[1]) return;
        const d=Math.sign(value-last[0]);
        if(d && direction && direction!==d) points=[last];
        if(d)direction=d;
        points.push([value,time]);
        while(points.length>2 && points[1][1]<time-65)points.shift();
      },
      velocity(now=performance.now()){
        const first=points[0], last=points[points.length-1];
        if(now-last[1]>75 || last[1]<=first[1] || last[1]-first[1]>160)return 0;
        return (last[0]-first[0])*1000/Math.max(12,last[1]-first[1]);
      }
    };
  }
  window.AppMotion = Object.freeze({create,tracker});
})();
