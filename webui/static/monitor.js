"use strict";

const demo = location.protocol === "file:" || new URLSearchParams(location.search).has("demo");
const packets = new Map(), rows = new Map();
const state = {
  now: 0, end: 0, span: 30, fraction: 0, low: 866800000, band: 2000000,
  selected: null, hover: null, following: true, rows, packets: []
};
let statusInfo = {}, connection = false, axis, mini, drag;
let dirty = true, lastTable = "", lastDetails = "", samples = null, boardName = null;
let syncedAt = 0, syncedTime = 0, latest = 0;
const icon = id => '<svg aria-hidden="true"><use href="#'+id+'"/></svg>';
const esc = s => String(s).replaceAll("&","&amp;").replaceAll("<","&lt;").replaceAll(">","&gt;").replaceAll('"',"&quot;");
const ms = p => (p.airtime*1000).toFixed(1);
const nameOf = p => p.board?.name || "Anonymous";
const groupNames = {up:"Uplink",down:"Downlink",join:"Join",damaged:"Failed"};
const kinds = {confirmed_up:"Confirmed uplink",unconfirmed_up:"Unconfirmed uplink", confirmed_down:"Confirmed downlink",
  unconfirmed_down:"Unconfirmed downlink",join_request:"Join request",join_accept:"Join accept",rejoin_request:"Rejoin request"};
function typeLabel(p, full=false) {
  const cat = category(p);
  let title = groupNames[cat];
  if (full) {
    if (cat==="damaged") title = p.status==="crc_error"?"CRC error":"Undecoded";
    else title = kinds[p.mtype] || title;
  }
  return '<span class="type '+cat+'">'+icon(cat==="up"||cat==="down"?"arrow":cat)+title+'</span>';
}

function report(p) {
  if (p.direction==="down") return "Downlink";
  if (p.gateway) return "Received";
  if (!connection || statusInfo.gateway === false) return "Feed offline";
  if (statusInfo.gateway == null) return "No feed";
  return state.now < p.time+p.airtime+2 ? "Pending" : "No report";
}

function sync(info) {
  statusInfo = info;
  state.low = info.low;
  state.band = info.span;
  syncedTime = info.now;
  syncedAt = performance.now();
  connection = true;
  dirty = true;
}

function addRow(time, bytes) {
  latest = Math.max(latest,time);
  rows.set(Math.round(time*10),bytes);
}

function addPacket(p) {
  packets.set(p.id,p);
  dirty = true;
}

async function history(from, until, signal) {
  const r = await fetch("history?from="+from+"&until="+until,{signal});
  if (!r.ok) return;
  const bytes = await r.arrayBuffer(), view = new DataView(bytes);
  for (let i=0; i+520<=bytes.byteLength; i+=520) {
    const t = view.getFloat64(i,true);
    if (t >= state.now-301) addRow(t,new Uint8Array(bytes,i+8,512));
  }
}

async function receive(signal) {
  const r = await fetch("stream",{signal});
  if (!r.ok) throw Error("Stream unavailable");
  const reader = r.body.getReader(), decoder = new TextDecoder();
  let pending = new Uint8Array(), prev = latest;
  while (true) {
    const {value,done} = await reader.read();
    if (done) return;
    const bytes = new Uint8Array(pending.length+value.length);
    bytes.set(pending);
    bytes.set(value,pending.length);
    const view = new DataView(bytes.buffer);
    let i=0;
    while (i+4<=bytes.length) {
      const n = view.getUint32(i,true), next = i+4+(n||520);
      if (next>bytes.length) break;
      if (n===0) {
        const t = view.getFloat64(i+4,true);
        if (t-prev>.16) history(prev,t,signal).catch(()=>{});
        prev = Math.max(prev,t);
        addRow(t,bytes.slice(i+12,next));
      } else {
        const info = JSON.parse(decoder.decode(bytes.subarray(i+4,next)));
        if (info.packets) info.packets.forEach(addPacket);
        else sync(info);
      }
      i=next;
    }
    pending = bytes.slice(i);
  }
}

async function connect() {
  for (;;) {
    const controller = new AbortController();
    const began = performance.now();
    const check = setInterval(()=>{
      if (performance.now()-Math.max(syncedAt,began)>6500) controller.abort();
    },1000);
    try {
      await receive(controller.signal);
    } catch (e) {
      console.warn("Receiver connection interrupted",e.name);
    } finally {
      clearInterval(check);
      controller.abort();
      connection = false;
      dirty = true;
    }
    await new Promise(resolve=>setTimeout(resolve,1500));
  }
}

function status() {
  const live = connection && statusInfo.radio && latest>state.now-3;
  const gateway = connection && statusInfo.gateway;
  $("radio").className = "health "+(live?"ok":"off");
  $("gateway").className = "health "+(gateway?"ok":gateway===null?"":"off");
  const remote = connection && statusInfo.source === false;
  $("radio").title = live?"Receiving spectrum":remote?"Receiver’s site disconnected":"Receiver unavailable";
  $("gateway").title = gateway?"Gateway feed connected":gateway===null?"No gateway configured":"Gateway feed offline";
  $("clock").innerHTML = (state.now?clock(state.now):"--:--:--")+" <small>UTC</small>";
  const notice = !connection ? "Connecting to the lab monitor…" :
    remote ? "The receiver’s site is disconnected. Retrying…" :
    !live ? "Waiting for the sniffer’s waterfall…" : !statusInfo.decoder ? "Packet stream disconnected. Retrying…" : "";
  $("notice").hidden = !notice;
  $("notice").querySelector("span").textContent = notice;
  const paused = !state.following;
  $("state").textContent = paused ? "Paused" : !live ? "Waiting" : demo ? "Demo" : "Live";
  $("state").className = paused ? "paused" : live ? "live" : "";
  const follow = $("follow");
  if (paused !== follow.classList.contains("resume")) {
    follow.innerHTML = paused ? icon("play")+(demo?"Resume":"Go live") : icon("pause")+"Pause";
    follow.classList.toggle("resume",paused);
  }
}

function matches(p) {
  if ($("type").value && category(p)!==$("type").value) return false;
  return boardName!==null ? p.board?.name===boardName : boardMatches(p.board,normalize($("filter").value));
}

function suggest() {
  const box = $("suggestions"), boards = new Map();
  for (const p of packets.values()) {
    if (p.board && boardMatches(p.board,normalize($("filter").value))) boards.set(p.board.name,p.board);
  }
  const options = [...boards.values()].sort((a,b)=>a.name.localeCompare(b.name));
  const help = !statusInfo.configured ? "The instructor hasn’t loaded the course roster. Devices are anonymous." :
    "No matching board seen in the last five minutes.";
  box.innerHTML = options.map(b=>'<button type="button" data-name="'+esc(b.name)+'">'+esc(b.name)+
    '<code>'+esc(b.dev_eui||b.dev_addr)+'</code></button>').join("") || '<p>'+help+'</p>';
  box.hidden=false;
}

function filterChanged() {
  $("clear").hidden = !$("filter").value;
  $("filterBox").classList.toggle("active",!!$("filter").value);
  $("scroll").scrollTop=0;
  state.hover=null;
  dirty=true;
  draw();
}

function table(items) {
  const body = $("rows");
  const key = items.map(p=>[p.id,p.sf,p.freq,p.snr,report(p),p.time,p.board?.name,p.status,p.airtime].join("/")).join(",");
  if (lastTable!==key) {
    const focusID = document.activeElement?.closest("tr")?.dataset.id;
    lastTable=key;
    $("count").textContent=items.length;
    body.innerHTML=items.map(p=>{
      const heard = report(p);
      const mark = p.gateway?'<span class="heard">'+icon("check")+'</span>':heard==="Pending"?"…":heard==="No report"?"×":"–";
      return '<tr data-id="'+p.id+'"><td><button aria-label="Inspect packet '+p.id+'">'+clock(p.time)+
        '<small>'+clock(p.time,true).slice(8)+'</small></button></td><td class="'+(p.board?"":"muted")+'">'+esc(nameOf(p))+
        '</td><td>'+typeLabel(p)+'</td><td>'+(p.freq/1e6).toFixed(1)+'</td><td><span class="sf">'+p.sf+
        '</span></td><td>'+ms(p)+'<small> ms</small></td><td>'+p.snr.toFixed(1)+
        '<small> dB</small></td><td class="muted" title="'+heard+'" aria-label="'+heard+'">'+mark+'</td></tr>';
    }).join("");
    if (focusID) body.querySelector('[data-id="'+focusID+'"] button')?.focus({preventScroll:true});
  }
  for (const el of body.children) {
    const id = Number(el.dataset.id);
    el.classList.toggle("selected",id===state.selected);
    el.classList.toggle("hover",id===state.hover);
  }
  const filtered = $("filter").value || $("type").value;
  $("empty").hidden = !!items.length;
  $("empty").querySelector("span").textContent = filtered ? "No matching packets in this history." : "Waiting for packets…";
  $("empty").querySelector("button").hidden = !filtered;
}

function plotChirps(p,bytes) {
  const {ctx,w,h} = surface($("chirps"));
  const count = bytes ? Math.floor(bytes.length/64) : w;
  if (!count) return;
  const src = document.createElement("canvas");
  src.width=count;
  src.height=64;
  const brush = src.getContext("2d"), image = brush.createImageData(count,64);
  const values = new Uint32Array(image.data.buffer);
  let table;
  if (bytes) {
    const sorted = bytes.slice().sort(), floor = sorted[Math.floor(sorted.length*.5)];
    table = colorScale(floor-4,Math.max(14,sorted[Math.floor(sorted.length*.997)]-floor+8));
  } else table = colorScale(0,100);
  for (let x=0;x<count;x++) {
    const shift = x/count*12, s = Math.floor(shift);
    const phase = (shift + (s===8?.375:s===9?.5:0))%1;
    const peak = 16 + (s>=10 !== (p.direction==="down") ? 1-phase : phase)*32;
    for (let k=0;k<64;k++) {
      const level = bytes ? bytes[x*64+k] : Math.round(Math.random()*17+75*Math.exp(-((k-peak)**2)/3));
      values[(63-k)*count+x]=table[level];
    }
  }
  brush.putImageData(image,0,0);
  ctx.drawImage(src,0,0,w,h);
}

async function chirps(p) {
  try {
    let bytes = null;
    if (!demo) {
      const result = await fetch("chirps/"+p.id);
      if (!result.ok) throw Error();
      bytes = new Uint8Array(await result.arrayBuffer());
      if (!bytes.length) throw Error();
    }
    if ($("chirps") && state.selected===p.id) {
      samples = {id:p.id,bytes};
      plotChirps(p,bytes);
    }
  } catch {
    if ($("chirps") && state.selected===p.id) {
      $("chirps").hidden = true;
      $("details").querySelector(".caption").textContent = "Preamble unavailable";
    }
  }
}

function details(p) {
  const key = p ? JSON.stringify(p)+report(p) : "empty";
  if (key===lastDetails) return;
  lastDetails=key;
  const el=$("details");
  $("locate").disabled = !p;
  if (!p) {
    el.innerHTML='<div class="no-selection">'+icon("target")+"Select a packet to inspect it.</div>";
    return;
  }
  const fields = [];
  function field(label,value) { fields.push("<dt>"+label+"</dt><dd>"+value+"</dd>"); }
  field("Channel",(p.freq/1e6).toFixed(1)+" MHz · "+p.bw/1000+" kHz");
  field("Spreading factor","SF"+p.sf+(p.bw===125000?" · DR"+(12-p.sf):"")+" · CR 4/"+(4+p.cr));
  const mac = p.mac;
  if (mac?.fcnt!=null) field("Frame counter", mac.fcnt+(mac.fport!=null?" · Port "+mac.fport:""));
  if (mac?.dev_nonce!=null) field("DevNonce",mac.dev_nonce);
  if (mac?.join_eui) field("JoinEUI",esc(mac.join_eui.toUpperCase()));
  if (mac?.adr!=null) field("MAC flags","ADR "+(mac.adr?"on":"off")+" · ACK "+(mac.ack?"yes":"no"));
  if (p.board) {
    const join = category(p)==="join";
    field(join?"DevEUI":"DevAddr",esc(join?p.board.dev_eui:p.board.dev_addr));
  }
  field("Sniffer level",p.rssi_dbfs.toFixed(1)+" dBFS");
  const gw = p.gateway;
  const result = gw ? (gw.match==="damaged"?"Damaged match":"Received")+" · "+gw.rssi+" dBm" : report(p);
  if (p.direction!=="down") field("TTN gateway",'<span class="report"><i class="status-dot '+(gw?"ok":"")+'"></i>'+result+'</span>');
  if (gw) field("Gateway SNR", gw.snr.toFixed(1)+" dB");
  const air = p.status==="undecoded" ? "To header" : "Airtime";
  const open = el.querySelector("details")?.open && el.dataset.pid===String(p.id);
  const openFrame = el.querySelector("details.frame")?.open && el.dataset.pid===String(p.id);
  // Whole frames come only from a bridge started with --show-all. Text is shown when the bytes read as text.
  const bytes = p.payload ? p.payload.match(/../g).map(h=>parseInt(h,16)) : [];
  const text = bytes.filter(c=>c>=32 && c<127).length>=bytes.length*.8 ? String.fromCharCode(...bytes.map(c=>c>=32 && c<127?c:183)) : "";
  el.dataset.pid=p.id;
  el.innerHTML='<div class="packet-title"><b>'+esc(nameOf(p))+'</b>'+typeLabel(p,true)+'<time>'+clock(p.time,true)+'</time></div>'+
    (p.signal?'<div class="caption"><span>LoRa preamble</span><span>SF'+p.sf+" · "+(12000*2**p.sf/p.bw).toFixed(1)+' ms</span></div><canvas id="chirps" aria-label="Preamble chirps"></canvas>':"")+
    '<dl class="stats"><div><dt>'+air+'</dt><dd>'+ms(p)+'<small> ms</small></dd></div><div><dt>SNR</dt><dd>'+p.snr.toFixed(1)+
    '<small> dB</small></dd></div><div><dt>Frame size</dt><dd>'+(p.size!=null?p.size+'<small> B</small>':"—")+'</dd></div></dl>'+
    '<dl class="fields">'+fields.join("")+'</dl>'+
    (mac?.frm_payload ? '<details '+(open?"open":"")+'><summary>Encrypted payload · '+mac.frm_payload.length/2+
    ' bytes</summary><code>'+esc(mac.frm_payload.toUpperCase().match(/../g).join(" "))+'</code></details>' : "")+
    (p.payload ? '<details class="frame" '+(openFrame?"open":"")+'><summary>Frame bytes · '+bytes.length+
    ' bytes</summary><code>'+esc(p.payload.toUpperCase().match(/../g).join(" "))+'</code>'+(text?'<code>'+esc(text)+'</code>':"")+'</details>' : "");
  if (p.signal) {
    if (samples?.id===p.id) plotChirps(p,samples.bytes);
    else chirps(p);
  }
}

function draw() {
  const oldest = state.now-300;
  if (state.following) state.end=state.now;
  else state.end=clamp(state.end,oldest+state.span*(1-state.fraction),state.now);
  for (const [k,p] of packets) if (p.time<oldest) {
    packets.delete(k);
    dirty=true;
  }
  for (const k of rows.keys()) if (k<(oldest-1)*10) rows.delete(k);
  if (dirty || !state.packets.length) {
    state.packets=[...packets.values()].filter(matches).sort((a,b)=>b.time-a.time);
  }
  const visible = state.packets.filter(p=>p.time<=state.end);
  if (state.following || !visible.some(p=>p.id===state.selected)) state.selected=visible[0]?.id ?? null;
  status();
  table(visible);
  details(packets.get(state.selected));
  axis=chart(state);
  mini=overview(state,axis);
  dirty=false;
}

function move(end) {
  state.following=false;
  state.end=Math.min(end,state.now);
  state.hover=null;
  $("tip").hidden=true;
  draw();
}

function follow() {
  state.following=true;
  state.hover=null;
  $("scroll").scrollTop=0;
  $("tip").hidden=true;
  draw();
}

function toggle() { if (state.following) move(state.now); else follow(); }

function choose(id,locate=false,source="table") {
  const p=packets.get(id);
  if (!p) return;
  state.selected=id;
  const anchor=p.time+p.airtime/2+state.span*(1-state.fraction)/2;
  move(locate || !axis.hits.some(h=>h.p.id===id) ? anchor : state.end);
  if (source==="chart") {
    const row = $("rows").querySelector(".selected");
    if (row) $("scroll").scrollTop=Math.max(0,row.offsetTop-$("rows").offsetTop-80);
  }
  if (window.innerWidth<=960 && !locate) document.querySelector(".details").scrollIntoView({block:"nearest"});
  if (locate) document.querySelector(".waterfall").scrollIntoView({block:"nearest"});
}

function coords(event) {
  const rect=event.currentTarget.getBoundingClientRect();
  return {x:event.clientX-rect.left,y:event.clientY-rect.top};
}
function hit(x,y) {
  x-=axis.margin;
  const traces=axis.hits.filter(h=>x>=h.left && x<=h.right && Math.abs(y-h.y)<h.height/2+6);
  if (traces.length) {
    const distance = h=>Math.abs(x-clamp(x,h.left+4,h.right-4)) + Math.abs(y-h.y);
    return traces.reduce((a,b)=>distance(a)<distance(b)?a:b).p;
  }
  return axis.hits.findLast(h=>{
    const t=h.tag;
    return t && x>=t.tx && x<=t.tx+t.tw && y>=t.ty && y<=t.ty+t.th;
  })?.p;
}

function tooltip(x,y) {
  const packet=hit(x,y), tip=$("tip");
  const px=x-axis.margin;
  const seg=axis.intervals.find(s=>s.x<=px && px<=s.right);
  const cut=axis.cuts.find(c=>Math.abs(c.x-px)<11);
  $("waterfall").style.cursor=packet?"pointer":"grab";
  state.hover=packet?.id;
  if ((!packet && !seg && !cut) || y>axis.height) { tip.hidden=true;return; }
  tip.textContent=packet ? nameOf(packet)+" · "+groupNames[category(packet)]+" · SF"+packet.sf+"\n"+
    clock(packet.time,true)+" · "+ms(packet)+" ms" :
    seg ? clock(seg.start+(px-seg.x)/axis.scale,true)+" · "+((axis.top-y*axis.hz)/1e6).toFixed(3)+" MHz" :
    cut.seconds.toFixed(2)+" s skipped";
  tip.hidden=false;
  tip.style.left=clamp(x+14,0,$("waterfall").clientWidth-tip.offsetWidth)+"px";
  tip.style.top=(y<65 ? y+19 : y-tip.offsetHeight-12)+"px";
}

function pan(ev) {
  const {x}=coords(ev);
  const dx=x-drag.x;
  if (!drag.moved && Math.abs(dx)<4) return;
  drag.moved=true;
  move(drag.end+(drag.small?dx/mini.w*300:-dx/axis.scale));
}

for (const el of [$("waterfall"),$("overview")]) {
  const small=el===$("overview");
  el.addEventListener("pointerdown",ev=>{
    if (ev.button!==0) return;
    const {x,y}=coords(ev);
    drag={small,x,end:state.end,packet:small?null:hit(x,y),moved:false};
    if (small && (x<mini.left || x>mini.right)) {
      move(state.now+(x-mini.w)/mini.w*300+state.span*(1-state.fraction)/2);
      drag.end=state.end;
      drag.moved=true;
    }
    el.setPointerCapture(ev.pointerId);
    el.style.cursor="grabbing";
  });
  el.addEventListener("pointermove",ev=>{
    if (drag) pan(ev);
    else if (!small) {
      const {x,y}=coords(ev);
      tooltip(x,y);
    }
  });
  el.addEventListener("pointerup",()=>{
    if (!drag?.moved && drag?.packet) choose(drag.packet.id,false,"chart");
    drag=null;
    el.style.cursor="grab";
  });
  el.addEventListener("pointercancel",()=>{drag=null;});
  el.addEventListener("pointerleave",()=>{state.hover=null;$("tip").hidden=true;});
  el.addEventListener("wheel",ev=>{
    if (ev.ctrlKey || ev.metaKey) return;
    ev.preventDefault();
    const delta=Math.abs(ev.deltaX)>Math.abs(ev.deltaY) ? ev.deltaX : -ev.deltaY;
    move(state.end+delta*(ev.deltaMode?16:1)*state.span/850);
  },{passive:false});
  el.addEventListener("keydown",ev=>{
    if (ev.key==="End") follow();
    else if (ev.key==="Home") move(state.now-300);
    else if (ev.key==="ArrowLeft") move(state.end-state.span/10);
    else if (ev.key==="ArrowRight") move(state.end+state.span/10);
    else return;
    ev.preventDefault();
  });
}

$("follow").onclick=toggle;
$("now").onclick=follow;
$("locate").onclick=()=>choose(state.selected,true);
$("rows").onclick=ev=>{
  const tr=ev.target.closest("tr");
  if (tr) choose(Number(tr.dataset.id));
};
$("rows").onpointerover=ev=>{state.hover=Number(ev.target.closest("tr")?.dataset.id);};
$("rows").onpointerleave=()=>{state.hover=null;};
$("zoom").onclick=ev=>{
  if (!ev.target.dataset.span) return;
  for (const el of $("zoom").children) el.setAttribute("aria-pressed",el===ev.target);
  state.span=Number(ev.target.dataset.span);
  draw();
};
$("contrast").oninput=()=>{contrast();draw();};
$("compact").onclick=()=>{
  const enabled=state.fraction===0;
  $("compact").setAttribute("aria-checked",enabled);
  $("splitBox").hidden=!enabled;
  state.fraction=enabled?Number($("split").value):0;
  draw();
};
$("split").onchange=()=>{state.fraction=Number($("split").value);draw();};
$("type").onchange=filterChanged;
$("filter").oninput=()=>{boardName=null;filterChanged();suggest();};
$("filter").onfocus=suggest;
$("filter").onclick=suggest;
$("filter").onkeydown=ev=>{
  if (["Enter","Escape"].includes(ev.key)) $("suggestions").hidden=true;
};
$("suggestions").onclick=ev=>{
  const item=ev.target.closest("button");
  if (item) {
    boardName=$("filter").value=item.dataset.name;
    $("suggestions").hidden=true;
    filterChanged();
  }
};
$("clear").onclick=()=>{
  boardName=null;
  $("filter").value="";
  $("suggestions").hidden=true;
  filterChanged();
};
$("empty").querySelector("button").onclick=()=>{$("type").value="";$("clear").click();};
document.addEventListener("pointerdown",ev=>{
  if (!ev.target.closest(".filters")) $("suggestions").hidden=true;
});
document.addEventListener("focusin",ev=>{
  if (!ev.target.closest(".filters")) $("suggestions").hidden=true;
});
document.addEventListener("keydown",ev=>{
  if (ev.code==="Space" && !ev.target.closest("input,button,select,summary,dialog") && !$("helpDialog").open) {
    ev.preventDefault();
    toggle();
  }
});
$("guide").onclick=()=>$("helpDialog").showModal();

contrast();
let simulate;
if (demo) {
  const now=Date.now()/1000;
  sync({now,low:866800000,span:2000000,radio:true,decoder:true,gateway:true,configured:true});
  simulate=simulation(now);
  $("sample").hidden=false;
  if (location.protocol==="file:") $("mode").hidden=true;
  else {
    $("mode").textContent="Return to the receiver";
    $("mode").href=$("sample").href="./";
    $("sample").title="Return to the receiver";
  }
} else connect();

function tick() {
  if (document.hidden) return;
  if (syncedAt || demo) state.now=syncedTime+(performance.now()-syncedAt)/1000;
  if (simulate) simulate(state.now,addRow,addPacket);
  draw();
}
tick();
setInterval(tick,100);
window.addEventListener("resize",()=>{
  draw();
  const p=packets.get(state.selected);
  if (p?.signal && samples?.id===p.id && $("chirps")) plotChirps(p,samples.bytes);
});
