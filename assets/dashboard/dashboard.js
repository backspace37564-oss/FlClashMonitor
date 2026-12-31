(() => {
  'use strict';
  const $ = (q, parent=document) => parent.querySelector(q);
  const all = (q, parent=document) => Array.from(parent.querySelectorAll(q));
  const host = window.chrome?.webview;
  if (!host) return;
  const post = data => host.postMessage(data);
  const fail = () => post({type:'failed'});
  addEventListener('error', fail);
  addEventListener('unhandledrejection', fail);
  const motion = window.AppMotion.create();
  const root = document.documentElement, home = $('#dashboard'), drawer = $('#drawer');
  const body = $('#body'), actions = $('#panel-actions');
  let state, slot, seq = 0, preview = 0, suspended = false, painted = 0;
  let panel = '', picker, back = '', closing = false, toastJob, pendingPick = 0;
  const item = key => state.lines.find(row => row.slot === key);
  const current = () => item(slot);
  const shown = (el, yes) => { if (el.hidden === !!yes) el.hidden = !yes; };
  const attr = (el, name, val) => { if (el.getAttribute(name) !== String(val)) el.setAttribute(name,val); };
  function text(el, val, title=false) {
    const value = String(val ?? '');
    if (el.textContent !== value) el.textContent = value;
    if (title) attr(el,'title',value);
    return el;
  }
  function node(tag, css='', content='') {
    const el = document.createElement(tag);
    if (css) el.className = css;
    if (content) text(el,content);
    return el;
  }
  const paths = {
    grid:'M3 3h7v7H3z M14 3h7v7h-7z M3 14h7v7H3z M14 14h7v7h-7z',
    file:'M5 3h9l5 5v13H5z M14 3v6h5 M9 13h6 M9 17h4',
    link:'M9 15l6-6 M10 7l3-3a5 5 0 0 1 7 7l-3 3 M14 17l-3 3a5 5 0 0 1-7-7l3-3',
    star:'M12 2.8 15 8.8 21.8 9.8 16.9 14.6 18 21.2 12 18 6 21.2 7.1 14.6 2.2 9.8 9 8.8Z',
    rescue:'M12 3a9 9 0 1 0 .01 0 M12 8a4 4 0 1 0 .01 0 M5.7 5.7l3.4 3.4 M14.9 14.9l3.4 3.4 M18.3 5.7l-3.4 3.4 M9.1 14.9l-3.4 3.4',
    sun:'M12 7.5a4.5 4.5 0 1 0 .01 0 M12 1v2.5 M12 20.5V23 M1 12h2.5 M20.5 12H23 M4 4l1.8 1.8 M18.2 18.2L20 20 M20 4l-1.8 1.8 M5.8 18.2L4 20',
    moon:'M21 14.1A9.2 9.2 0 0 1 9.9 3A9.3 9.3 0 1 0 21 14.1Z',
    settings:'M10 2h4l.9 2.7 2 .9 2.7-1.1 2 3.4-2.1 2.2.1 3.5 2 2.1-2 3.5-2.8-.9-2 1.1L14 22h-4l-.8-2.6-2-1.1-2.8.9-2-3.5 2-2.1.1-3.5-2.1-2.2 2-3.4 2.7 1.1 2-.9Z M12 8.7a3.3 3.3 0 1 0 .01 0',
    power:'M12 2v10M6 5a9 9 0 1 0 12 0',
    right:'M9 5l7 7-7 7',left:'M15 5l-7 7 7 7',down:'M6 9l6 6 6-6',
    signal:'M3 19v-1 M9 19v-5 M15 19V9 M21 19V4',
    clock:'M12 2a10 10 0 1 0 .01 0M12 6v6l3 2',
    switch:'M21 7H3l4-4M3 17h18l-4 4', arrow:'M12 3v17l-6-6m6 6 6-6',
    refresh:'M3 11a9 9 0 0 1 15-6l3 3M21 2v6h-6M21 13a9 9 0 0 1-15 6l-3-3M3 22v-6h6',
    route:'M5 15a3 3 0 1 0 0 6 3 3 0 1 0 0-6M19 3a3 3 0 1 0 0 6 3 3 0 1 0 0-6M8 18h9a3 3 0 0 0 0-6H7a3 3 0 0 1 0-6h9',
    layers:'M2 7 12 2l10 5-10 5zM2 12l10 5 10-5M2 17l10 5 10-5',
    domestic:'M2 19 11 4h2l9 15H6M9 13h8M15 10l-5 9',
    other:'M12 2a10 10 0 1 0 .01 0M2 12h20M12 2c-6 4-6 16 0 20 6-4 6-16 0-20',
    claude:Array.from({length:12}, (_,i) => {
      const a = (i+.15)*Math.PI/6;
      return 'M12 12l'+(10*Math.cos(a))+' '+(10*Math.sin(a));
    }).join(' '),
    check:'M4 12l5 5L20 6', close:'M5 5l14 14M5 19 19 5',lock:'M5 10h14v11H5z M8 10V7a4 4 0 0 1 8 0v3M12 15v2'
  };
  function icon(key, el=node('i')) {
    const ns='http://www.w3.org/2000/svg', svg=document.createElementNS(ns,'svg');
    const path=document.createElementNS(ns,'path');
    for (const [k,v] of Object.entries({viewBox:'0 0 24 24',fill:'none',stroke:'currentColor',
        'stroke-width':key==='signal'?3.2:key==='claude'?2.8:1.75,'stroke-linecap':'round','stroke-linejoin':'round'})) {
      svg.setAttribute(k,v);
    }
    path.setAttribute('d', paths[key] || paths.right);
    svg.append(path);
    el.dataset.icon=key;
    el.setAttribute('aria-hidden','true');
    el.replaceChildren(svg);
    return el;
  }
  all('[data-icon]').forEach(el => icon(el.dataset.icon, el));
  function brand(key) {
    const id=key==='codex'?'openai':key;
    const el=node('span','brand '+id);
    if (['openai','google','muse'].includes(id)) {
      const img=node('img');
      img.alt='';
      img.src='../brands/'+id+'.png';
      el.append(img);
    } else el.append(icon(id));
    return el;
  }
  function send(type, extra={}) {
    if (!state || suspended) return 0;
    const next = ++seq;
    post({type,seq:next,revision:state.revision,slot,...extra});
    return next;
  }
  function request(key) { return send('action',{key}); }
  function toast(message) {
    clearTimeout(toastJob);
    const el=$('#toast');
    (drawer.open ? drawer : document.body).append(el);
    text(el,message);
    shown(el,true);
    motion.play(el,[{opacity:0,translate:'0 7px'},{opacity:1,translate:'0 0'}],225);
    toastJob=setTimeout(() => shown(el,false),3200);
  }
  function action(el, key, label, glyph) {
    const sign = [key,label,glyph].join(':');
    if (el.dataset.sign!==sign) {
      el.dataset.do=key;
      el.dataset.sign=sign;
      el.replaceChildren();
      if (glyph) el.append(icon(glyph));
      el.append(node('span','',label));
    }
    return el;
  }
  function button(key,label,css='soft',glyph='') { return action(node('button',css),key,label,glyph); }

  // Two independently retargetable axes. No layout read inside an animation frame.
  const cards=new Map(), marker=$('#marker'), tray=$('#groups');
  let mx=0, my=0;
  const move=()=>{marker.style.transform='translate3d('+mx+'px,'+my+'px,0)';};
  const spring={frequency:3.55,damping:.86,precision:.05};
  const sx=motion.spring(0,v=>{mx=v;move();},spring), sy=motion.spring(0,v=>{my=v;move();},spring);
  function mark(snap=false) {
    const dest=cards.get(slot);
    if (!dest || !dest.offsetWidth) return;
    const {offsetLeft:x,offsetTop:y,offsetWidth:w,offsetHeight:h}=dest;
    marker.style.width=w+'px';
    marker.style.height=h+'px';
    sx[snap?'jump':'to'](x);
    sy[snap?'jump':'to'](y);
  }
  new ResizeObserver(()=>mark(true)).observe(tray);
  function renderGroups(snap=false) {
    tray.classList.toggle('waiting',!state.connected);
    for (const row of state.lines) {
      const key=row.slot;
      if (!cards.has(key)) {
        const card=node('button','group');
        card.dataset.slot=key;
        const heading=node('div','row');
        heading.append(brand(key),node('b','',row.label));
        const sub=node('div','row sub');
        sub.append(node('span'),node('strong'));
        card.append(heading,sub);
        cards.set(key,card);
        tray.append(card);
      }
      const card=cards.get(key);
      attr(card,'aria-pressed',key===slot);
      const details=state.connected?[row.node,row.status,row.sample]:[state.status];
      attr(card,'title',[row.label,...details,'点击预览，右键查看趋势'].filter(Boolean).join(' · '));
      // Keep arbitrary subscription prefixes visible. Only the identical
      // location prefix can be omitted from the compact card.
      const prefix=row.area.replace(/ · 推断$/u,'')+' · ';
      const name=row.node.startsWith(prefix) && row.node.length>prefix.length?
        row.node.slice(prefix.length):row.node;
      text($('.sub span',card),state.connected?name:'');
      const metric=!state.connected?'':state.measuring===key?'测速中':row.metric;
      attr(text($('.sub strong',card),metric),'data-tone',row.tone);
    }
    mark(snap);
  }
  function choose(key) {
    if (!state || slot===key || !item(key) || suspended) return;
    slot=key;
    preview=send('preview');
    renderGroups();
    renderHero();
    renderHeader();
  }
  tray.addEventListener('contextmenu',event=>{
    const key=event.target.closest('.group')?.dataset.slot;
    if (!key) return;
    event.preventDefault();
    choose(key);
    request('observe');
  });
  tray.addEventListener('keydown',event=>{
    const keys=[...cards.keys()];
    const delta={ArrowRight:1,ArrowDown:1,ArrowLeft:-1,ArrowUp:-1}[event.key];
    if (!delta || event.ctrlKey || event.metaKey || event.altKey) return;
    event.preventDefault();
    const target=keys[(keys.indexOf(event.target.dataset.slot)+delta+keys.length)%keys.length];
    choose(target);
    cards.get(target).focus();
  });
  // Route rendering

const coords={
    pacific:[.165,.794,.856,.704],west:[.165,.794,.782,.561],
    japan:[.311,.636,.703,.465],korea:[.311,.636,.453,.368],relay:[.165,.794,.66,.44]
  };
  const art=$('#art'), camera=$('#camera');
  let scene='', pulses=[], lastService='', lastInk='', lastTest=false, lastFeedback='';
  function stopPulses() {
    pulses.forEach(a=>a.cancel());
    pulses=[];
  }
  function pulse(delay=0) {
    stopPulses();
    const layer=art.lastElementChild;
    if (motion.reduced() || suspended || document.hidden || !layer || layer.dataset.exit) return;
    const cycle=(el,frames,duration,offset,easing='linear')=>{
      pulses.push(el.animate(frames,{duration,delay:delay+offset,easing,fill:'backwards',iterations:Infinity}));
    };
    cycle($('.tracer',layer),[{strokeDashoffset:5,opacity:0},{opacity:1,offset:.09},
      {opacity:.95,offset:.90},{strokeDashoffset:-101,opacity:0}],2630,0);
    all('.location em',layer).forEach((el,i)=>cycle(el,[{opacity:.73,transform:'scale(1)'},
      {opacity:0,transform:'scale(3.65)'}],2450,i*430-520,'ease-out'));
  }
  motion.observe(()=>pulse());
  document.addEventListener('visibilitychange',()=>pulse());
  function map(row,snap) {
    const id=JSON.stringify([row.slot,row.node,row.route,row.camera,row.area]);
    if (scene===id) {
      // Returning to the same route only resumes its stopped tracer.
      // Keep the composited SVG, labels and the camera in place.
      if (snap) pulse();
      return;
    }
    scene=id;
    const east=row.camera==='japan'||row.camera==='korea'||row.slot==='domestic';
    const changed=east!==camera.classList.contains('east');
    if (changed) {
      const image=$('#asia');
      const start=getComputedStyle(image).opacity;
      const scale=getComputedStyle(camera).transform;
      camera.classList.toggle('east',east);
      if (!snap) {
        motion.play(image,[{opacity:start},{opacity:east?1:0}],690,{slot:'cam'});
        motion.play(camera,[{transform:scale},{transform:'scale(1.115)',offset:.37},{transform:'scale(1)'}],800,{slot:'zoom'});
      }
    }
    stopPulses();
    for (const old of Array.from(art.children)) {
      if (old.dataset.exit || !row.route || snap) { old.remove(); continue; }
      old.dataset.exit='1';
      const exit=motion.play(old,[{opacity:getComputedStyle(old).opacity},{opacity:0}],changed?235:150);
      if (!exit) old.remove();
      else exit.finished.then(()=>old.remove(),()=>old.remove());
    }
    if (!row.route) return;
    const layer=$('#map').content.firstElementChild.cloneNode(true);
    const [x,y,bx,by]=coords[row.camera] || coords.relay;
    const h=((east?.114:.09)-(y+by)/8)/.75, dx=(bx-x)*(east?.14:.22);
    const d=['M',1000*x,384*y,'C',1000*(x+dx),384*h,1000*(bx-dx),384*h,1000*bx,384*by].join(' ');
    all('path',layer).forEach(p=>p.setAttribute('d',d));
    all('.location',layer).forEach((el,i)=>{
      el.style.left=100*(i?bx:x)+'%';
      el.style.top=100*(i?by:y)+'%';
    });
    text($('.target span',layer),row.area);
    art.append(layer);
    const lag=changed?160:0;
    if (!snap) {
      motion.play(layer,[{opacity:0},{opacity:1}],390,{delay:lag,fill:'backwards'});
      all('.path,.halo',layer).forEach(p=>motion.play(p,[{strokeDasharray:'100 100',strokeDashoffset:100},
        {strokeDasharray:'100 100',strokeDashoffset:0}],700,{delay:lag,fill:'backwards',easing:'cubic-bezier(.24,.5,.2,1)'}));
      motion.play($('.target',layer),[{opacity:0,transform:'scale(.35)'},{opacity:1,transform:'scale(1.12)',offset:.7},
        {opacity:1,transform:'scale(1)'}],380,{delay:lag+370,fill:'backwards'});
    }
    pulse(snap?0:lag+390);
  }
  function scan() {
    motion.play($('.scan'),[{opacity:0,translate:'-110% 0'},{opacity:1,offset:.3},
      {opacity:1,offset:.6},{opacity:0,translate:'620% 0'}],940,{easing:'ease-in-out'});
    motion.play($('.target i'),[{boxShadow:'0 0 0 0 #68ecf873'},{boxShadow:'0 0 0 56px #68ecf800'}],760,{delay:350});
  }
  const feedback={switching:'正在切换，等待读回节点…',confirmed:'已确认当前节点',failed:'切换未确认，请查看运行日志',
    pending_verify:'等待读回节点，请稍候…',partial_saved:'节点已切换，部分设置未保存'};
  function renderHero(snap=false) {
    const row=current();
    const changed=lastService!==row.slot;
    if (changed) {
      $('#service').replaceChildren(brand(row.slot),node('span','',row.label));
      if (!snap) motion.play($('#service'),[{opacity:.45,translate:'-8px 0'},{opacity:1,translate:'0 0'}],285);
      lastService=row.slot;
    }
    const name=(state.connected?row.node:'') || (state.connected?row.status:state.status);
    if (changed || lastInk!==name) {
      lastInk=name;
      const title=text($('#name'), name, true);
      title.classList.toggle('long',Array.from(name).length>=14);
      if (!snap) motion.play($('#ink'),[{opacity:.18,transform:'translateY(11px)'},{opacity:1,transform:'translateY(0)'}],380);
    }
    const testing=state.measuring===row.slot;
    const phase=state.slot===slot?state.feedback:'';
    text($('#mode span'),row.mode);
    $('#mode').dataset.do=row.control?'policy':'details';
    attr($('#mode'),'title',row.control?'管理本组监控、切换和锁定':'查看线路详情');
    const metric=$('#metric');
    text($('span',metric),testing?'测速中…':row.metric);
    attr(metric,'data-tone',testing?'muted':row.tone);
    attr(metric,'title',row.sample);
    shown($('.meta'),state.connected);
    shown($('#uptime'),!!state.uptime);
    const elapsed=state.uptimeSeconds;
    const duration=Number.isInteger(elapsed) && elapsed>=0
      ? [Math.floor(elapsed/3600),Math.floor(elapsed/60)%60,elapsed%60].map(n=>String(n).padStart(2,'0')).join(':')
      : state.uptime;
    text($('#uptime span'),'已运行 '+duration,true);
    attr($('#uptime'),'title','节点监控本次运行时长');
    text($('#hint span'),feedback[phase] || row.note || row.status,true);
    shown($('#previous'),state.canReturn && phase==='confirmed');
    attr($('#hint'),'data-tone',row.shared?'warn':row.tone==='danger'||row.tone==='warn'?row.tone:'subtle');
    const glyphs={'pick-node':'switch',connect:'power',measure:'refresh',policy:'lock',details:'right',manage:'route'};
    const [primary,secondary]=[row.primary,row.secondary];
    const a=action($('#primary'), ...primary, glyphs[primary[0]] || 'settings');
    const b=action($('#secondary'), ...secondary, glyphs[secondary[0]] || 'layers');
    a.disabled=phase==='switching' && primary[0]==='pick-node';
    b.disabled=testing && secondary[0]==='measure';
    map(row,snap);
    if (!snap && testing && (!lastTest || changed)) {
      motion.play($('svg',b),[{transform:'rotate(0)'},{transform:'rotate(720deg)'}],1140,{easing:'ease-in-out'});
      scan();
    }
    if (!snap && phase==='confirmed' && phase!==lastFeedback) scan();
    lastFeedback=phase; lastTest=testing;
    text($('.summary strong'),row.label+' · 线路详情');
    text($('.summary span'),row.group?row.group+'　·　'+row.rule:row.reason,true);
  }
  function renderHeader() {
    const s=state;
    text($('#status span'), s.status,true);
    attr($('#status'),'data-tone',s.connected?'normal':'warn');
    $('#status').toggleAttribute('data-issues',s.connected && s.issues.length>0);
    const alerts=$('#alerts');
    shown(alerts,s.connected && s.issues.length);
    text(alerts,s.issues.length+' 组需留意');
    shown($('.global'),s.connected);
    const setup=!s.canPause && !s.paused, power=$('#power');
    const sub=s.paused?'已暂停':s.automatic?'日常开启 '+s.automatic+' 组':s.startup?'仅启动时校正':'各组均未开启';
    text($('#auto-label small'),sub);
    power.classList.toggle('needs-setup',setup);
    if (setup) {
      text(power,current().control?.automatic?'设置本组':'设置分流');
      power.dataset.do=current().control?.automatic?'policy':'group-settings';
      power.removeAttribute('role');power.removeAttribute('aria-checked');power.removeAttribute('aria-label');
    } else {
      if (!$('i',power)) power.replaceChildren(node('i'));
      power.dataset.do='pause';
      attr(power,'role','switch');attr(power,'aria-checked',!s.paused);
      attr(power,'aria-label','自动切换总开关');
    }
    attr(power,'title',setup?power.textContent:s.paused?'恢复各组原有自动切换设置':'暂停各组自动切换，保留每组设置');
    if ($('#theme').dataset.theme!==s.theme) {
      $('#theme').dataset.theme=s.theme;
      $('#theme').replaceChildren(icon(s.theme==='dark'?'sun':'moon'));
      attr($('#theme'),'title',s.theme==='dark'?'切换到浅色':'切换到深色');
    }
    const rt=s.runtime, bar=$('.runtime');
    shown(bar,!!rt);
    if (rt) {
      text($('span',bar),[rt.title,rt.port?'本机端口 '+rt.port:'',s.system].filter(Boolean).join('　·　'),true);
      $('[data-do="desk-stop"]',bar).disabled=rt.busy || !rt.live;
    }
    $('[data-do="applications"]',home).disabled=!s.connected;
    home.classList.toggle('routes-first',s.routesFirst);
  }
  // Traffic and subscription views

const fmt=n=>String(Number(n.toFixed(n>=100?0:n>=10?1:2)));
  function scale(n,speed=false) {
    if (!Number.isFinite(n)) return ['—',''];
    const pow=n>0?Math.min(4,Math.max(0,Math.floor(Math.log2(n)/10))):0;
    return [fmt(n/(1024**pow)),['B','KiB','MiB','GiB','TiB'][pow]+(speed?'/s':'')];
  }
  const speed=n=>scale(n,true).join(' ');
  const amount=n=>scale(n).join(' ');
  const plot=$('.plot'), readout=$('#readout');
  let plotted=[], graphKey='', cursor=null;
  const ranges=[[15,'15 秒'],[30,'30 秒'],[60,'1 分钟'],[300,'5 分钟'],[3600,'1 小时']];
  function ago(seconds,brief=false) {
    if (seconds<60) return seconds+'秒前';
    if (seconds%3600===0) return seconds/3600+'小时前';
    const min=Math.floor(seconds/60), sec=seconds%60;
    if (brief && sec) return min+'分'+sec+'秒前';
    return min+'分'+(sec?sec+'秒':'钟')+'前';
  }
  // Monotone Hermite interpolation, through real samples only. Never invent a leading history.
  function path(points) {
    const slope=(a,b)=>(b[1]-a[1])/Math.max(.00001,b[0]-a[0]);
    const tangents=points.map((p,i)=>{
      const prev=points[i-1], next=points[i+1];
      if (!prev || !next) return 0;
      const a=slope(prev,p), b=slope(p,next);
      return a*b<=0?0:2*a*b/(a+b);
    });
    let d='M'+points[0].join(' ');
    for (let i=1;i<points.length;i++) {
      const [x,y]=points[i-1],[x1,y1]=points[i], h=(x1-x)/3;
      d+=' C'+[x+h,y+h*tangents[i-1],x1-h,y1-h*tangents[i],x1,y1].join(' ');
    }
    return d;
  }
  function graph(data) {
    const end=data.trail.at(-1)[0], cuts=new Set(data.breaks);
    const samples=data.trail.map((row,i)=>({row,gap:cuts.has(i)}))
      .filter(({row})=>row[0]>=end-data.period && row.every(Number.isFinite));
    if (samples.length<2) return false;
    const key=JSON.stringify([data.period,samples]);
    if (key===graphKey) return true;
    graphKey=key;
    // The chosen range is an upper bound. Start at the first real reading.
    const span=end-samples[0].row[0];
    const stepTime=span<=60?4:span<=300?60:300;
    const limit=Math.min(data.period,Math.max(8,Math.ceil(span/stepTime)*stepTime)), start=end-limit;
    const top=Math.max(1,...samples.flatMap(({row})=>[row[1],row[2]]));
    const unit=Math.min(4,Math.max(0,Math.floor(Math.log2(top)/10)));
    const base=1024**unit, step=Math.max(1,Math.ceil(top/base/3));
    const ceiling=step*base*3;
    $('#yaxis').replaceChildren(...[3,2,1,0].map(n=>node('span','',n*step+'')));
    $('#xaxis').replaceChildren(...[1,.75,.5,.25,0].map(n=>node('span','',n?ago(Math.round(n*limit),true):'现在')));
    attr($('#chart'),'aria-label','最近 '+limit+' 秒流量，纵轴单位 '+['B','KiB','MiB','GiB','TiB'][unit]+'/s');
    plotted=samples.map(({row:[t,d,u],gap})=>({x:(t-start)/limit,ago:Math.round(end-t),d,u,gap}));
    const runs=[];
    for (const p of plotted) {
      if (!runs.length || p.gap) runs.push([]);
      runs.at(-1).push(p);
    }
    ['d','u'].forEach((key,i)=>{
      let curve='',shade='';
      for (const run of runs) {
        const pts=run.map(p=>[p.x*600,120*(1-p[key]/ceiling)]);
        const d=path(pts);
        curve+=d+(pts.length===1?'h0.01':'');
        if (pts.length>1) shade+=d+' L'+pts.at(-1)[0]+' 120 L'+pts[0][0]+' 120Z';
      }
      attr(all('.curve',plot)[i],'d',curve);
      attr(all('.shade',plot)[i],'d',shade);
      all('.point',plot)[i].style.top=100*(1-plotted.at(-1)[key]/ceiling)+'%';
    });
    if (cursor!==null) showReading(cursor);
    return true;
  }
  function showReading(pos) {
    if (!plotted.length) return;
    const r=plot.getBoundingClientRect(), x=Math.max(0,Math.min(1,(pos-r.left)/r.width));
    const p=plotted.reduce((a,b)=>Math.abs(a.x-x)<Math.abs(b.x-x)?a:b);
    if (x<plotted[0].x-.025 || plotted.some((s,i)=>i && s.gap && x<s.x-.005 && x>plotted[i-1].x+.005)) {
      shown(readout,false);return;
    }
    text(readout,(p.ago?ago(p.ago):'最新采样')+'\n↓ '+speed(p.d)+'\n↑ '+speed(p.u));
    shown(readout,true);
    readout.style.left=Math.max(-12,Math.min(r.width-readout.offsetWidth,p.x*r.width+10))+'px';
  }
  plot.addEventListener('pointermove',e=>{cursor=e.clientX;showReading(cursor);});
  plot.addEventListener('pointerleave',()=>{cursor=null;shown(readout,false);});
  function renderTraffic() {
    const data=state.traffic, connected=state.connected;
    const live=connected && data.mode!=='off', full=live && data.mode==='graph';
    const graphVisible=full && data.trail.length>=2 && graph(data);
    shown(plot,graphVisible);
    if (!graphVisible) {
      shown(readout,false);
      graphKey='';plotted=[];cursor=null;
    }
    shown($('#range'),full);
    shown($('.traffic [data-do="traffic-graph"]'),live && !full);
    const inline=data.period<60?ranges.slice(0,3):ranges.slice(2);
    const k=inline.findIndex(([seconds])=>seconds===data.period);
    all('#range button').forEach((b,i)=>{
      const [seconds,label]=inline[i];
      action(b,'period/'+seconds,label);
      attr(b,'aria-pressed',k===i);
    });
    $('#range i').style.transform='translateX('+Math.max(0,k)*100+'%)';
    shown($('.counters'),live);
    ['download','upload'].forEach((key,i)=>{
      const row=$('#'+key), [value,unit]=scale(data.rates[i],true);
      text($('strong',row),value);
      text($('small',row),unit);
    });
    shown($('#empty'),!graphVisible);
    shown($('#empty button'),connected && !live);
    const [down,up,count]=data.totals;
    const totals=data.totals.length?count+' 条连接　累计 ↓ '+amount(down)+'　↑ '+amount(up):'';
    text($('#empty span'),!connected?'连接后显示实时流量':!live?'流量采样已关闭':data.note ||
      (full?'等待下一次采样…':totals));
    const summary=$('.flow-summary');
    shown(summary,graphVisible && !!data.note);
    text(summary,data.note,true);
    attr($('.traffic h3 button'),'title',(totals || '流量采样')+' · 查看详情');
  }
  function renderQuota() {
    const q=state.quota, full=q.fraction!==null;
    text($('#quota-title'),q.title);
    text($('.quota .text-link span'),q.profiles.length>1?q.profiles.length+' 份订阅':'详情');
    $('.usage').classList.toggle('missing',!full);
    const stats=$('.statistics').children;
    let labels;
    if (full) {
      const used=q.fraction*100;
      let percent=String(+used.toFixed(1))+'%';
      if (used>0 && used<.1) percent='<0.1%';
      if (used<100 && percent==='100%') percent='>99.9%';
      text($('#percent'),percent);
      text($('#descriptor'),'已用');
      $('#level').style.strokeDasharray=used+' 100';
      $('#level').style.visibility=used?'visible':'hidden';
      attr($('#level'),'data-tone',q.usageTone);
      labels=['已用流量',q.usage,q.remaining?'剩余流量':'总量',q.remaining || q.detail];
    } else if (q.sources) labels=['本机来源',q.sources+' 份','已选节点',q.nodes+' 个'];
    else if (q.local) labels=['本地节点',q.inventory[0]+' 个','已知地区',q.inventory[1]+' 个'];
    else if (!state.connected) labels=['订阅用量','连接后读取','到期时间','等待读取'];
    else labels=['已用流量',q.usage,'剩余时间',q.until];
    labels.forEach((v,i)=>text(stats[i],v,true));
    attr(stats[1],'data-tone',q.usageTone==='danger'||q.usageTone==='warn'?q.usageTone:'');
    text($('.source strong'),q.name,true);
    const footer=text($('.source small'),q.sources?q.expiry || '本机记录':q.local?'查看节点':
      q.until==='未提供'?'详情':q.until==='时间已过'?'已到期':'剩余 '+q.until,true);
    attr(footer,'title',q.expiry || q.detail);
    attr(footer,'data-tone',q.expiryTone);
  }
  // The independent edition keeps its existing connection and import commands.
  function renderLaunch(rt,first) {
    const intro=rt?.intro, entering=!!intro!==home.classList.contains('standby');
    home.classList.toggle('standby',!!intro);
    home.classList.toggle('independent-live',!!rt?.live && !intro);
    for (const q of ['.copy','.groups','.metrics','.summary','.space small']) shown($(q),!intro);
    shown($('.launch-copy'),!!intro);
    shown($('#imports'),intro && !rt.sources && !intro.recovery && !rt.busy);
    shown($('#saved'),intro && rt.sources && !intro.recovery);
    $('#status').dataset.do=intro?'desk-sources':'info';
    if (!intro) return false;
    if (entering || first) {
      stopPulses();art.replaceChildren();camera.classList.remove('east');
      lastService=lastInk=scene='';
      if (drawer.open) dismiss(true,false);
      if (!first) motion.play($('.launch-copy'),[{opacity:.25,translate:'0 9px'},{opacity:1,translate:'0 0'}],280);
    }
    shown($('.runtime'),false);
    shown($('.global'),false);
    shown($('#alerts'),false);
    attr($('#status'),'data-tone','warn');
    $('#status').removeAttribute('data-issues');
    text($('#status span'),rt.busy?'处理中':intro.recovery?'待恢复':'未连接',true);
    $('#status').disabled=!!rt.busy;
    text($('#launch-title'),rt.title,true);
    text($('#launch-note'),intro.note);
    shown($('#launch-draft'),rt.draft && rt.sources);
    text($('#launch-draft'),intro.ready?'勾选待应用，连接仍使用上次保存的节点。':'勾选尚未应用。');
    const a=$('#launch-primary'), b=$('#launch-secondary');
    shown(a,!rt.busy);shown(b,!rt.busy && !intro.recovery && rt.sources);
    if (intro.recovery) action(a,'desk-sources','恢复订阅目录','layers');
    else if (!rt.sources) action(a,'desk-sources','添加订阅','layers');
    else if (intro.ready) {
      action(a,'desk-connect','连接并启用系统代理','power');
      action(b,'desk-port','仅开本机端口');
    } else {
      action(a,'desk-nodes','选择节点','grid');
      action(b,'desk-sources','管理订阅');
    }
    const [source,library]=all('#saved .card');
    all('#saved button').forEach(el=>{el.disabled=!!rt.busy});
    shown($('#saved [data-do="desk-groups"]'),intro.ready);
    shown($('#saved p'),intro.ready);
    text($('b',source),intro.local?'节点来源':'订阅与用量');
    text($('strong',source),intro.name,true);
    text($('small',source),intro.usage,true);
    text($('small:last-child',source),intro.expires || '管理订阅',true);
    const fill=$('.progress i',source);
    shown(fill.parentNode,intro.fraction!=null);
    fill.style.width=100*(intro.fraction??0)+'%';
    fill.classList.toggle('warn',intro.fraction>=.9);
    text($('strong',library),rt.selected+' / '+rt.total,true);
    text($('small',library),intro.sourceLabel || '共 '+rt.sources+' 个来源',true);
    text($('small:last-child',library),rt.draft?'查看并应用勾选':'勾选节点与保存方案');
    return true;
  }

  let distributionKey='';
  function distribution() {
    const rt=state.runtime, region=$('.distribution');
    const enabled=rt?.sources>0 && (rt.live || rt.intro?.ready && !rt.busy);
    shown(region,enabled);
    if (!enabled) {distributionKey='';return;}
    $('.section-title button',region).dataset.do=rt.live?'library':'desk-nodes';
    const key=JSON.stringify([rt.regions,rt.total,rt.selected,rt.draft,rt.sources,rt.live]);
    if (key===distributionKey) return;
    distributionKey=key;
    const bars=$('.bars',region),legend=$('.legend',region);
    shown($('small',region),rt.live);
    if (rt.live) text($('small',region),rt.sources+' 个来源 · 已选 '+rt.selected+' 个 · 共 '+rt.total+' 条'+
      (rt.draft?'　勾选待应用，当前线路保持不变':''));
    bars.replaceChildren(); legend.replaceChildren();
    rt.regions.forEach(([name,n],i)=>{
      const bar=node('i'),btn=button('region/'+i,name+' '+n,'text-link');
      bar.style.flex=String(n); bars.append(bar); legend.append(btn);
    });
    if (!rt.regions.length) text(legend,rt.selected?'打开全部节点读取地区信息':'尚未选择节点');
  }
  function title(s) {text($('#panel-title'),s);}
  function paragraph(s) {if (s) body.append(node('p','',s));}
  function heading(s) {body.append(node('h3','group-title',s));}
  function block(rows) {
    const box=node('div','block');
    for (const [key,value,style,id] of rows) {
      if (value==null || value==='') continue;
      const line=node('div','row'), label=node('strong','',value);
      if (style) label.dataset.tone=style;
      if (id) label.id=id;
      line.append(node('span','',key),label); box.append(line);
    }
    if (box.childElementCount) body.append(box);
  }
  function links(list) {
    const box=node('div','block');
    for (const entry of list.filter(Boolean)) {
      const [key,name]=entry;
      const btn=button(key,name,'');
      btn.append(icon('right')); box.append(btn);
    }
    if (box.childElementCount) body.append(box);
  }
  function details() {
    const row=current();
    title(row.label+' · 线路详情');
    paragraph(row.reason);
    if (row.shared && row.shared!==row.reason) paragraph(row.shared);
    if (state.note && row.slot!=='domestic') paragraph(state.note);
    block([['策略组',row.group],['当前节点',row.node],['分流',row.rule],
      ['出口地区',row.route && row.area!=='出口'?row.area:''],['本组模式',row.mode],
      ['测试结果',row.metric,row.tone],['最近采样',row.sample],['服务入口',row.slot==='other'?'':row.entry],
      ['实际使用',row.evidence]]);
    for (const line of row.paths) paragraph(line);
    const route=row.slot==='other'?'应用分流':row.slot==='domestic'?'查看测速项':'管理线路';
    links([row.control && ['policy','监控与自动切换'],state.connected && ['manage',route],
      row.canTest && ['measure','复测本组'],row.canTest && row.slot!=='other' && ['service','检查服务入口'],
      state.connected && ['observe','查看趋势'],
      !state.connected && ['settings','连接设置'],['group-settings','分流设置']]);
  }
  function policy() {
    const row=current(), c=row.control;
    if (!c) {details();return;}
    title(row.label+' · 本组模式');
    paragraph(row.node || row.group);
    const modes=[
      ['manual','手动选点','平时不巡检，需要时可手动测速和换点。'],
      ['monitor','仅测速','按设定间隔巡检，平时不自动换点。'],
      ['auto','自动切换','定时测速，按本组地区和选点策略切换。']
    ];
    for (const [key,name,note] of modes) {
      if (key==='auto' && !c.automatic) continue;
      const el=node('button','option');
      el.dataset.do='mode/'+key;
      attr(el,'aria-pressed',c.mode===key);
      el.append(node('strong','',name),icon(c.mode===key?'check':'right'),node('small','',note));
      body.append(el);
    }
    heading('重启与锁定');
    paragraph(c.locked?'当前节点已锁定，启动时也不会换点。':state.paused?
      '自动切换总开关已暂停，启动时也不换点。':c.startup?
      '启动时会回到所选地区。之后按本组模式运行。':'尚未启用启动地区校正。');
    links([(c.locked || c.canLock) && ['lock',c.locked?'解锁当前节点':'锁定当前节点'],
      ['policies','地区与选点策略'],['group-settings','分流设置']]);
  }
  function info() {
    const s=state;
    title('网络状态');
    block([['运行方式',s.independent?'独立代理':'监控 FlClash'],['连接',s.status],
      ['运行时长',s.uptime,null,'panel-uptime'],['分流模式',s.connected?s.proxyMode:''],['接管状态',s.system],
      ['自动切换',s.paused?'总开关已暂停':s.automatic+' 组开启'],['启动地区校正',s.startup+' 组设置']]);
    paragraph('总开关暂停各组自动换点，保留原有设置。恢复后各组仍按自己的模式运行。');
    if (s.temporary) paragraph('正在使用临时设置。');
    paragraph(s.note);
    if (s.connected && s.issues.length) {
      heading('需留意的策略组');
      links(s.issues.map(key=>['issue/'+key,item(key).label+' · '+item(key).status]));
    }
    links([['quick',s.quick],['settings','连接设置'],['group-settings','分流设置'],['rescue','网络急救']]);
  }
  function subscriptions() {
    const q=state.quota;
    title('代理订阅');
    paragraph('首页用量与到期时间对应当前代理订阅。各来源分别统计。');
    if (q.saved) paragraph(q.name+' · '+q.saved);
    if (q.profiles.length) {
      for (const p of q.profiles) {
        body.append(node('h3','profile-name',p.name));
        block([['流量',p.usage],['到期时间',p.deadline],['剩余时间',p.remaining]]);
      }
    } else {
      block([['来源',q.name],['用量',q.usage],['总量',q.detail],['到期时间',q.expiry]]);
    }
    if (q.truncated) paragraph('还有部分来源未展开，可前往订阅页面查看。');
    links([['profiles','连接与订阅'],['library','查看全部节点']]);
  }
  function traffic() {
    const data=state.traffic;
    title('实时流量');
    if (data.note) paragraph(data.note);
    const [d,u,n]=data.totals;
    if (data.totals.length) block([['活动连接',String(n)],['累计下载',amount(d)],['累计上传',amount(u)]]);
    paragraph(!state.connected?'连接后可显示当前内核流量。':'仅统计当前内核可见的流量。关闭采样后不再采集速率和曲线。');
    if (state.connected && data.mode==='graph') {
      heading('图表范围');
      paragraph('仅在首页可见时采样。时间轴随实际记录增长，采样中断处留空。切换订阅或关闭曲线会清空记录。');
      links(ranges.map(([s,label])=>['period/'+s,label+(s===data.period?' · 当前':'')]));
    }
    links([data.mode!=='off' && ['traffic-graph',data.mode==='rates'?'显示曲线':'只看速率'],
      ['traffic-toggle',data.mode==='off'?'开启采样':'关闭采样'],['details','本组连接记录']]);
  }
  const views={details,policy,info,quota:subscriptions,traffic};
  // Drawers are interruptible. Business events are dispatched before any exit animation.
  const sheet=$('.sheet');
  let returnFocus=null, openedFrom='', panelKey='';
  function refreshPanel(force=false) {
    if (!panel || panel==='pick' || closing) return;
    const row=current();
    const key=JSON.stringify([panel,state.revision,slot,state.system,state.status,
      panel==='info'?[state.proxyMode,state.automatic,state.startup,state.temporary,state.note,!!state.uptime,
        state.issues.map(key=>[key,item(key).status])]:null,
      panel==='traffic'?[state.traffic.note,state.traffic.totals.length,state.traffic.period]:null,
      panel==='quota'?state.quota:null,panel==='details'?[row,state.note]:null]);
    if (panelKey===key && !force) {
      if (panel==='info' && $('#panel-uptime')) text($('#panel-uptime'),state.uptime);
      if (panel==='traffic') {
        const [down,up,n]=state.traffic.totals;
        const data=all('.block strong',body);
        if (data.length===3 && n!=null) [n,amount(down),amount(up)].forEach((v,i)=>text(data[i],v));
      }
      return;
    }
    panelKey=key;
    const pos=force?0:body.scrollTop, focus=document.activeElement?.dataset.do;
    body.replaceChildren();
    views[panel]();
    body.scrollTop=pos;
    if (!force && focus) all('button',body).find(btn=>btn.dataset.do===focus)?.focus({preventScroll:true});
  }
  function showPanel(next,reverse=false) {
    const visible=drawer.open;
    const initial=visible?getComputedStyle(sheet):null;
    const from=initial && {transform:initial.transform,opacity:initial.opacity};
    if (!visible) {
      returnFocus=document.activeElement;
      drawer.showModal();
    }
    const restarting=closing;
    closing=false;
    if (picker && next!=='pick') clearPicker(true);
    back=visible && !reverse && !restarting && panel!==next?panel:'';
    openedFrom=slot;
    panel=next;
    shown($('[data-do="back"]'),!!back);
    actions.replaceChildren();
    shown(actions,false);
    if (next==='pick') pickDialog();
    else refreshPanel(true);
    if (next!=='pick') $('#panel-title').focus({preventScroll:true});
    if (!visible || restarting) {
      motion.play(drawer,[{backgroundColor:'transparent'},{backgroundColor:getComputedStyle(drawer).backgroundColor}],260);
      motion.play(sheet,[from || {transform:'translateX(102%)',opacity:.8},{transform:'translateX(0)',opacity:1}],
        400,{easing:'cubic-bezier(.19,.78,.2,1)'});
    } else {
      motion.play(body,[{transform:'translateX('+(reverse?-17:17)+'px)',opacity:.3},
        {transform:'translateX(0)',opacity:1}],270);
    }
  }
  function dismiss(immediate=false,notify=true) {
    if (!drawer.open || (closing && !immediate)) return;
    closing=true;
    if (picker) clearPicker(notify);
    pendingPick=0;
    const end=()=>{
      if (!closing) return;
      panel=back=openedFrom=panelKey='';
      closing=false;
      if ($('#toast').parentElement===drawer) document.body.append($('#toast'));
      drawer.close();
      body.replaceChildren();actions.replaceChildren();
      if (!suspended && returnFocus?.isConnected) returnFocus.focus({preventScroll:true});
      returnFocus=null;
    };
    if (immediate || motion.reduced()) {
      for (const a of drawer.getAnimations({subtree:true})) a.cancel();
      end();
      return;
    }
    const style=getComputedStyle(sheet);
    const first={transform:style.transform,opacity:style.opacity};
    const exit=motion.play(sheet,[first,{transform:'translateX(102%)',opacity:.85}],215,{easing:'cubic-bezier(.4,0,.8,.36)'});
    motion.play(drawer,[{backgroundColor:getComputedStyle(drawer).backgroundColor},{backgroundColor:'transparent'}],215);
    if (exit) exit.finished.then(end,()=>{});else end();
  }
  drawer.addEventListener('cancel',event=>{event.preventDefault();dismiss();});
  drawer.addEventListener('click',event=>{if (event.target===drawer) dismiss();});
  // Searchable node picker

  const rowHeight=72;
  new ResizeObserver(()=>paintRows(false)).observe(body);
  function clearPicker(notify) {
    if (notify && picker && !picker.sending) send('close');
    picker=null;
    body.onscroll=null;
  }
  function pickDialog() {
    const p=picker;
    title('切换节点 · '+current().label);
    body.replaceChildren();
    body.scrollTop=0;
    const search=node('div','search'), input=node('input');
    input.type='search';input.placeholder='搜索节点、地区或来源';
    input.setAttribute('aria-label',input.placeholder);
    input.spellcheck=false;
    input.autocomplete='off';
    const count=node('small');
    count.setAttribute('aria-live','polite');
    const controls=node('div','row choice-tools'), tabs=node('div','row filters');
    tabs.setAttribute('role','group');
    tabs.setAttribute('aria-label','筛选并排列节点');
    const track=node('i');
    track.setAttribute('aria-hidden','true');
    tabs.append(track);
    const favorite=node('button','favorite'), symbol=icon('star');
    favorite.append(symbol,node('span','','收藏'));
    controls.append(tabs,favorite);
    search.append(input,controls,count);
    const list=node('div','nodes');
    list.setAttribute('role','listbox');
    list.setAttribute('aria-label','可选节点');
    list.tabIndex=0;
    body.append(search,list);
    const label=node('small'), apply=button('commit','确认切换','primary','switch');
    actions.append(label,button('dismiss','取消'),apply);
    shown(actions,true);
    p.list=list;p.count=count;p.label=label;p.apply=apply;p.favorite=favorite;
    p.order='all';
    favorite.addEventListener('click',()=>{
      const rec=p.selected;
      if (!rec || rec.star==null || p.sending || p.starring || picker!==p) return;
      p.starring=send('favorite',{picker:p.picker,index:rec.id,enabled:!rec.star});
      favorite.disabled=true;
      motion.play(symbol,[{scale:1},{scale:1.24,offset:.42},{scale:1}],280);
    });
    const select=(index,scroll)=>{
      if (p.sending || !p.visible[index]) return;
      p.selected=p.visible[index];
      const top=index*rowHeight;
      if (scroll) {
        if (top<body.scrollTop) body.scrollTop=top;
        if (top+rowHeight>body.scrollTop+body.clientHeight-search.offsetHeight)
          body.scrollTop=top+rowHeight-body.clientHeight+search.offsetHeight;
      }
      paintRows(true);
    };
    const filter=(preserve=false, scrollTop=!preserve)=>{
      if (p.sending) return;
      const query=input.value.trim().toLowerCase();
      const list=query?p.items.filter(v=>(v.name+' '+v.detail).toLowerCase().includes(query)):p.items;
      p.visible=p.order==='stars'?list.filter(r=>r.star):
        p.order==='delay'?[...list].sort((a,b)=>(a.ms??Infinity)-(b.ms??Infinity)):list;
      if (!preserve || !p.visible.includes(p.selected))
        p.selected=query?null:p.visible.find(v=>v.current);
      if (scrollTop) body.scrollTop=0;
      text(count,p.visible.length?p.visible.length+' 个候选 · 单击选择，双击切换':
        (query?'没有匹配的节点':p.order==='stars'?'暂无收藏，选择节点后点星标即可收藏。':'没有匹配的节点'));
      attr(count,'title',p.group);
      paintRows(true);
    };
    for (const [id,label] of [['all','全部'],['delay','延迟 ↑'],['stars','已收藏']]) {
      const el=node('button','',label);
      el.dataset.order=id;
      attr(el,'aria-pressed',p.order===id);
      if (id==='delay') el.title='按可用延迟从低到高，未测速的排在后面';
      el.addEventListener('click',()=>{
        if (p.sending || picker!==p || p.order===id) return;
        p.order=id;
        const buttons=all('button',tabs);
        buttons.forEach(b=>attr(b,'aria-pressed',b===el));
        track.style.transform='translateX('+100*buttons.indexOf(el)+'%)';
        p.entered=false;
        filter(true,true);
      });
      tabs.append(el);
    }
    p.reconcile=()=>filter(true);
    filter();
    if (Number.isInteger(p.preset) && p.items[p.preset] && !p.items[p.preset].current) {
      select(p.preset,true);
    }
    let composing=false;
    input.addEventListener('compositionstart',()=>{composing=true;});
    input.addEventListener('compositionend',()=>{composing=false;filter();});
    input.addEventListener('input',()=>{if (!composing) filter();});
    const follow=(evt,submit)=>{
      if (p.sending) return;
      const target=evt.target.closest('[role="option"]');
      if (!target) return;
      const index=Number(target.dataset.index);
      if (p.selected!==p.visible[index]) select(index,false);
      if (submit) commit();
    };
    list.addEventListener('click',evt=>follow(evt,false));
    list.addEventListener('dblclick',evt=>follow(evt,true));
    input.addEventListener('keydown',e=>{
      if (composing || e.isComposing || e.keyCode===229 || p.sending || !p.visible.length) return;
      if (e.key==='ArrowDown' || e.key==='Enter') {
        // Selecting is a separate gesture from committing a route.
        e.preventDefault();select(0,true);list.focus({preventScroll:true});
      }
    });
    list.addEventListener('keydown',e=>{
      if (e.isComposing || e.keyCode===229 || e.repeat && e.key==='Enter') return;
      if (e.key==='Enter') {e.preventDefault();commit();return;}
      const pos=p.visible.indexOf(p.selected);
      const i={ArrowUp:pos-1,ArrowDown:pos+1,Home:0,End:p.visible.length-1,
        PageUp:pos-5,PageDown:pos+5}[e.key];
      if (i!==undefined) {
        e.preventDefault();
        select(Math.max(0,Math.min(p.visible.length-1,i)),true);
      }
    });
    body.onscroll=()=>paintRows(false);
    input.focus({preventScroll:true});
  }
  function paintRows(force) {
    const p=picker;
    if (!p?.list) return;
    const start=Math.max(0,Math.floor(body.scrollTop/rowHeight)-3);
    const end=Math.min(start+Math.ceil(body.clientHeight/rowHeight)+7,p.visible.length);
    const label=p.selected?p.selected.current?'当前节点':p.selected.name:'先选节点，再确认切换';
    text(p.label,label,true);
    const returning=Number.isInteger(p.preset) && p.selected && p.selected.id===p.preset;
    if (Number.isInteger(p.preset)) {
      title((returning?'核对上一个节点':'切换节点')+' · '+current().label);
      if (returning) text(p.count,'已选中上一个节点，确认后才会切回');
      else if (p.visible.length) text(p.count,p.visible.length+' 个候选 · 单击选择，双击切换');
    }
    text($('span',p.apply),returning?'确认切回':'确认切换');
    p.apply.disabled=!p.selected || p.selected.current || !!p.sending;
    const star=p.selected?.star;
    p.favorite.disabled=star==null || !!p.sending || !!p.starring;
    attr(p.favorite,'aria-pressed',!!star);
    attr(p.favorite,'title',!p.selected?'先选择一个节点':star==null?'订阅来源尚未确认':
        star?'从「全部节点」取消收藏':'添加到「全部节点」的收藏');
    attr(p.favorite,'aria-label',p.favorite.title);
    text($('span',p.favorite),star?'取消收藏':'收藏');
    if (p.first===start && p.last===end && p.lastVisible===p.visible) {
      if (force) {
        // Preserve the pointer's original DOM target between click and dblclick.
        p.list.removeAttribute('aria-activedescendant');
        all('[role="option"]',p.list).forEach(el=>{
          const picked=p.selected===p.visible[+el.dataset.index];
          attr(el,'aria-selected',picked);
          if (picked) p.list.setAttribute('aria-activedescendant',el.id);
          shown($('[data-icon="check"]',el),picked);
          shown($('[data-icon="star"]',el),!!p.visible[+el.dataset.index].star);
        });
      }
      return;
    }
    p.lastVisible=p.visible;
    p.first=start;p.last=end;
    const view=document.createDocumentFragment();
    p.list.removeAttribute('aria-activedescendant');
    for (let i=start;i<end;i++) {
      const option=p.visible[i], picked=p.selected===option;
      const el=node('div','node');
      el.id='candidate-'+option.id;
      el.dataset.index=i;
      el.setAttribute('role','option');el.setAttribute('aria-selected',picked);
      el.setAttribute('aria-posinset',i+1);el.setAttribute('aria-setsize',p.visible.length);
      if (picked) p.list.setAttribute('aria-activedescendant',el.id);
      const summary=node('div'), name=node('strong','',option.name);
      if (option.current) name.append(node('span','now','当前'));
      summary.append(name,node('small','',option.detail));
      const ms=node('strong','',option.metric);
      ms.dataset.tone=option.tone;
      attr(el,'title',[option.name,option.detail,option.metric].filter(Boolean).join(' · '));
      el.append(summary,ms);
      const badge=icon('star'),tick=icon('check');
      shown(badge,!!option.star);shown(tick,picked);el.append(badge,tick);
      if (!force || p.entered) view.append(el);
      else {
        view.append(el);
        motion.play(el,[{opacity:0,translate:'10px 0'},{opacity:1,translate:'0 0'}],240,
          {delay:Math.min(7,i)*21+60,fill:'backwards'});
      }
    }
    p.entered=true;
    const inner=node('div');
    inner.style.paddingTop=start*rowHeight+'px';
    inner.style.paddingBottom=Math.max(0,p.visible.length-end)*rowHeight+'px';
    inner.append(view); p.list.replaceChildren(inner);
  }
  function commit() {
    const p=picker;
    if (!p || !p.selected || p.sending || p.selected.current || closing) return;
    p.sending=send('commit',{picker:p.picker,index:p.selected.id});
    p.apply.disabled=true;
    text(p.label,'正在核对候选列表…');
  }
  function dispatch(key) {
    if (key==='dismiss') return dismiss();
    if (key==='back') return showPanel(back || 'details',true);
    if (key==='commit') return commit();
    if (key.startsWith('issue/')) {
      choose(key.slice(6));showPanel('details');return;
    }
    if (Object.hasOwn(views,key)) {
      if (key==='quota' && state.quota.profiles.length>1) request('subscriptions');
      showPanel(key);return;
    }
    if (key==='pick-node' || key==='pick-previous') {
      if (!pendingPick) {
        const ref=pendingPick=request(key);
        setTimeout(()=>{
          if (ref && pendingPick===ref) {
            pendingPick=0;
            toast('暂时没有读到候选，请重试或打开管理策略。');
          }
        },6500);
      }
      return;
    }
    if (key.startsWith('period/')) {
      const before=$('#chart').getBoundingClientRect();
      if (before.width && +key.slice(7)!==state.traffic.period)
        motion.play($('#chart'),[{opacity:.48},{opacity:1}],220);
    }
    if (drawer.open && !['lock','traffic-toggle','traffic-graph'].includes(key) && !key.startsWith('mode/')) dismiss();
    request(key);
  }
  document.addEventListener('click',e=>{
    const btn=e.target.closest('button');
    if (!btn || btn.disabled || suspended || closing) return;
    if (btn.dataset.slot) choose(btn.dataset.slot);
    else if (btn.dataset.do) dispatch(btn.dataset.do);
  });
  document.addEventListener('keydown',e=>{
    if (e.isComposing || e.keyCode===229 || suspended || !state || e.defaultPrevented) return;
    if (e.key==='Escape' && !drawer.open) {
      if (e.repeat) return;
      if (pendingPick) pendingPick=0;
      else if (!$('#toast').hidden) shown($('#toast'),false);
      else send('shortcut',{key:'dismiss-toast'});
      return;
    }
    if (drawer.open || e.altKey || e.shiftKey || e.metaKey) return;
    const ctrl={f:'find',',':'settings',F8:'rescue',q:'exit',Enter:'primary'};
    const key=e.ctrlKey ? (/^[1-8]$/.test(e.key)?e.key:ctrl[e.key]):(e.key==='F5'?'refresh':'');
    if (key) {e.preventDefault();if (!e.repeat) send('shortcut',{key});}
  });
  // Only the palette participates in a view transition. Never defer a new
  // selection, acknowledgement or topology update to an animation callback.
  let revealing=null, paletteVersion=0, requestedPalette='';
  function palette(data,first) {
    const key=data.theme+'/'+data.accent;
    if (requestedPalette===key && !first) return;
    requestedPalette=key;
    const version=++paletteVersion;
    revealing?.skipTransition();
    revealing=null;
    const apply=()=>{
      if (version!==paletteVersion) return;
      root.classList.add('changing-theme');
      root.dataset.theme=data.theme;
      root.dataset.accent=data.accent;
      requestAnimationFrame(()=>requestAnimationFrame(()=>{
        if (version===paletteVersion) root.classList.remove('changing-theme');
      }));
    };
    if (first || root.dataset.theme===data.theme || motion.reduced() || !document.startViewTransition ||
        document.hidden || drawer.open) {apply();return;}
    const b=$('#theme').getBoundingClientRect(), x=b.left+b.width/2,y=b.top+b.height/2;
    const radius=Math.ceil(Math.hypot(Math.max(x,innerWidth-x),Math.max(y,innerHeight-y)));
    const circle=px=>'circle('+px+'px at '+x+'px '+y+'px)';
    try {
      const change=revealing=document.startViewTransition(apply);
      change.ready.then(()=>{
        if (revealing===change && !motion.reduced() && !suspended)
          motion.play(root,[{clipPath:circle(0)},{clipPath:circle(radius)}],520,
            {slot:'palette',easing:'cubic-bezier(.42,0,.14,1)',pseudoElement:'::view-transition-new(root)'});
      }).catch(()=>{});
      change.finished.then(()=>{if (revealing===change) revealing=null;},apply);
    } catch { apply(); }
  }
  function sync(data) {
    const first=!state || suspended;
    suspended=false;
    state=data;
    if (data.ack>=preview || !slot || !item(slot)) slot=data.slot;
    if (data.ack>=preview) preview=0;
    const mode=data.motion?'normal':'reduce';
    if (mode!==motion.mode) motion.modeTo(mode);
    palette(data,first);
    shown(home,true);
    renderHeader();
    const wasStandby=home.classList.contains('standby');
    if (!renderLaunch(data.runtime,first)) {
      $('#status').disabled=false;
      renderGroups(first || wasStandby);renderHero(first || wasStandby);
      renderTraffic();renderQuota();
    }
    distribution();
    if (drawer.open && !closing) {
      if (openedFrom!==slot || (picker && picker.picker!==data.picker && !picker.sending)) {
        dismiss(false,false);
        toast('线路或候选已变化，请重新选择。');
      } else refreshPanel();
    }
    if (painted!==state.revision || first) {
      painted=state.revision;
      const revision=state.revision;
      requestAnimationFrame(()=>requestAnimationFrame(()=>{
        if (!suspended && revision===state.revision) post({type:'painted',revision});
      }));
    }
  }
  host.addEventListener('message',e=>{
    const data=e.data;
    switch(data.type) {
      case 'ping':post({type:'alive'});break;
      case 'reset':
        revealing?.skipTransition();
        suspended=true;preview=pendingPick=0;stopPulses();dismiss(true,false);
        shown($('#toast'),false);break;
      case 'state':sync(data);break;
      case 'options':
        if (data.ack===pendingPick && data.revision===state.revision && data.slot===slot && !drawer.open
            && state.picker===data.picker && !suspended) {
          picker=data;showPanel('pick');
        } else if (data.ack===pendingPick && !drawer.open && !suspended) toast('候选有变化，请重新选择。');
        if (data.ack>=pendingPick) pendingPick=0;
        break;
      case 'submitted':
        if (picker && data.picker===picker.picker) dismiss(false,false);
        break;
      case 'starred':
        if (picker && data.picker===picker.picker && data.ack===picker.starring) {
          const row=picker.items.find(i=>i.id===data.index);
          picker.starring=0;
          if (row) row.star=data.enabled;
          picker.reconcile();
        }
        break;
      case 'notice':
        if (data.ack>=pendingPick) pendingPick=0;
        if (picker?.starring && data.ack>=picker.starring) {
          picker.starring=0;
          paintRows(true);
        }
        if (picker && data.ack>=picker.sending) {
          picker.sending=0;
          if (state.picker!==picker.picker) dismiss(false,false);
          else paintRows(true);
        }
        if (!suspended) toast(data.text);
        break;
    }
  });
  post({type:'ready'});
})();
