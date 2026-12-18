"use strict";

const $ = id => document.getElementById(id);
const clamp = (v, min, max) => Math.min(Math.max(min,v),max);
const colors = {up:"#65bdff", down:"#bc9aff", join:"#ffc370", damaged:"#ff8088", selected:"#58e6bf"};
const signs = {up:"↑",down:"↓",join:"◇",damaged:"×"};
const mono = 'Consolas, "Liberation Mono", monospace';

function surface(canvas) {
  const scale = Math.min(window.devicePixelRatio || 1, 2);
  const w = canvas.clientWidth, h = canvas.clientHeight;
  if (canvas.width !== Math.round(w*scale) || canvas.height !== Math.round(h*scale)) {
    canvas.width = Math.round(w*scale);
    canvas.height = Math.round(h*scale);
  }
  const ctx = canvas.getContext("2d");
  ctx.setTransform(scale,0,0,scale,0,0);
  ctx.clearRect(0,0,w,h);
  return {ctx,w,h};
}

// Store each 100 ms slice as one texture column. A missing slice is transparent.
// Crop only the quiet band edges outside the eight EU868 channels.
const strip = document.createElement("canvas");
strip.height = 512;
const ink = strip.getContext("2d");
let lut;
function contrast() {
  const floor = 125 - Number($("contrast").value);
  lut = colorScale(floor, 52);
  $("weak").textContent = (floor/2-127.5) + "";
  $("strong").textContent = (floor/2-101.5) + " dBFS";
  document.querySelector(".power i").style.background = "linear-gradient(to right,"+palette.join(",")+")";
}

function radioImage(ctx, rows, segment, scale, height) {
  const {start, end, x} = segment;
  const first = Math.floor(start*10), count = Math.ceil(end*10) - first;
  if (count < 1) return;
  if (strip.width < count) strip.width = count;
  const pixels = ink.createImageData(count, 512);
  const out = new Uint32Array(pixels.data.buffer);
  for (let i=0; i<count; i++) {
    const row = rows.get(first+i);
    if (!row) continue;
    for (let k=0, j=i; k<512; k++, j+=count) out[j] = lut[row[511-k]];
  }
  ink.putImageData(pixels,0,0);
  ctx.imageSmoothingEnabled = false;
  ctx.drawImage(strip, 0,38.4,count,435.2, x+(first/10-start)*scale,0,count*scale/10,height);
}

function line(ctx,x,y,x2,y2,color) {
  ctx.strokeStyle = color;
  ctx.beginPath();
  ctx.moveTo(x,y);
  ctx.lineTo(x2,y2);
  ctx.stroke();
}

function label(ctx,text,center,y,color,limit) {
  const width = ctx.measureText(text).width + 10;
  const x = clamp(center-width/2,1,limit-width-1);
  ctx.fillStyle = "#0e1929f5";
  ctx.beginPath();
  ctx.roundRect(x,y-8,width,16,3);
  ctx.fill();
  ctx.fillStyle = color;
  ctx.textAlign = "left";
  ctx.fillText(text,x+5,y+4);
}

function chart(data) {
  const {ctx,w,h} = surface($("waterfall"));
  const tiny = w < 650, margin = tiny ? 50 : 68;
  const width = Math.max(1,w-margin), height = h-29;
  const {end, span, fraction, rows, packets, selected, now, hover} = data;
  const axis = timeline(packets,end,span,width,fraction,now-300);
  const {intervals,cuts,scale,split} = axis;
  const top = data.low + data.band * .925, hz = data.band * .85 / height;
  const yOf = freq => (top-freq)/hz;
  const hits = [];
  ctx.font = (tiny?"10":"11.5")+"px "+mono;
  ctx.textAlign = "right";
  ctx.fillStyle = "#8394ab";
  ctx.fillText("MHz",margin-10,13);
  ctx.translate(margin,0);
  ctx.fillStyle = "#0a111d";
  ctx.fillRect(0,0,width,height);
  for (const seg of intervals) {
    ctx.save();
    ctx.beginPath();
    ctx.rect(seg.x,0,seg.right-seg.x,height);
    ctx.clip();
    ctx.fillStyle = "#232d3b";
    ctx.fillRect(seg.x,0,seg.right-seg.x,height);
    radioImage(ctx,rows,seg,scale,height);
    ctx.restore();
  }
  for (let f=867100000; f<=868500000; f+=200000) {
    const y = Math.round(yOf(f))+.5;
    if (y<0 || y>height) continue;
    ctx.fillStyle = "#a9bad0";
    ctx.fillText((f/1e6).toFixed(1),-10,y+4);
    line(ctx,0,y,width,y,"#c6ebff25");
  }
  ctx.textAlign = "center";
  const step = [1,2,5,10,15,20,30,60].find(s => s*scale >= (tiny?66:92)) || 60;
  const recent = intervals[0];
  for (let t=Math.ceil(recent.start/step)*step;t<end;t+=step) {
    const x = Math.round(width-(end-t)*scale)+.5;
    line(ctx,x,0,x,height,"#c6ebff1c");
    ctx.fillStyle = "#97aac2";
    if (x>split+25 && x<width-26) ctx.fillText(clock(t),x,height+18);
  }
  if (split) {
    let edge = split;
    for (const cut of cuts) {
      const x = Math.round(cut.x)+.5;
      ctx.setLineDash([4,4]);
      line(ctx,x,0,x,height,"#c6d6e5ad");
      ctx.setLineDash([]);
      if (edge-x>48 && x>22) {
        ctx.fillStyle = "#e7bb78";
        ctx.fillText("+"+(cut.seconds<10?cut.seconds.toFixed(1):Math.round(cut.seconds))+"s",x,height+18);
        edge = x;
      }
    }
    line(ctx,split,0,split,height,"#b5cec7");
    if (intervals.length === 1 && split>80) {
      ctx.fillStyle = "#91a4bc";
      ctx.fillText(split>150 ? "No earlier matches" : "No match",split/2,height/2);
    }
    if (split > 58) label(ctx,split>120?"COMPACT":"CUTS",split-37,11,"#c1d3ed",split);
  }
  for (const p of packets) {
    if (p.time > end) continue;
    for (const seg of intervals) {
      if (p.time+p.airtime<=seg.start || p.time>=seg.end) continue;
      const a = seg.x + (Math.max(p.time,seg.start)-seg.start)*scale;
      const b = seg.x + (Math.min(p.time+p.airtime,seg.end)-seg.start)*scale;
      let box = hits.at(-1);
      if (box?.p === p && Math.abs(b-box.left)<.1) box.left=a;
      else hits.push({p,left:a,right:b,y:yOf(p.freq),height:p.bw/hz});
    }
  }
  const tags = [];
  hits.sort((a,b) => Number(a.p.id===selected)-Number(b.p.id===selected));
  for (const hit of hits) {
    const {p,y} = hit;
    const active = selected === p.id, over = hover === p.id;
    const kind = category(p);
    const color = active ? colors.selected : over ? "#ffffff" : colors[kind];
    const center = (hit.left+hit.right)/2;
    const bw = Math.max(7,hit.right-hit.left+3), bh = hit.height+4;
    const x = clamp(center-bw/2,0,width-bw);
    if (active) {
      ctx.setLineDash([3,3]);
      line(ctx,center,0,center,height,"#92f3d9bb");
      ctx.setLineDash([]);
      ctx.fillStyle = color;
      ctx.beginPath();
      ctx.moveTo(center-4,height); ctx.lineTo(center+4,height); ctx.lineTo(center,height-6); ctx.fill();
    }
    ctx.lineWidth = active || over ? 2 : 1.3;
    ctx.strokeStyle = color;
    ctx.beginPath();
    ctx.roundRect(x+.5,y-bh/2,bw-1,bh,2);
    ctx.stroke();
    ctx.lineWidth = 1;
    hit.left = x-4; hit.right = x+bw+4;
  }
  // Lay out the selected label first, reserving room for every trace.
  for (const hit of [...hits].reverse()) {
    const {p,y} = hit;
    const active = selected === p.id, over = hover === p.id;
    const kind = category(p);
    const color = active ? colors.selected : over ? "#ffffff" : colors[kind];
    const suffix = signs[kind]+" SF"+p.sf;
    ctx.font = (active?"bold ":"")+(tiny?"10":"11.5")+"px "+mono;
    if (!active && !over && tiny && hits.length>7) continue;
    const th = tiny?15:18, ty = y-th/2;
    let text, tw, tx;
    const labels = active && p.board && !tiny ? [p.board.name+" · "+suffix,suffix] : [suffix];
    for (text of labels) {
      tw = ctx.measureText(text).width+11;
      tx = [hit.right+1,hit.left-tw-1].find(x => x>=0 && x+tw<=width &&
        !tags.some(r=>Math.abs(r.ty-ty)<th && r.tx<x+tw && x<r.tx+r.tw) &&
        !hits.some(r=>r!==hit && Math.abs(r.y-y)<r.height/2+th/2+2 && r.left<x+tw && x<r.right));
      if (tx!==undefined) break;
    }
    if (tx===undefined) continue;
    tags.push(hit.tag={tx,ty,tw,th});
    ctx.fillStyle = active ? color : "#081323ed";
    ctx.beginPath(); ctx.roundRect(tx,ty,tw,th,4); ctx.fill();
    ctx.fillStyle = active ? "#092521" : color;
    ctx.textAlign = "left";
    ctx.fillText(text,tx+5.5,y+4);
  }
  if (!rows.size) {
    ctx.font = "13px Arial";
    label(ctx,"Waiting for spectrum",width/2,height/2,"#d1dae9",width);
  }
  return {hits,margin,scale,intervals,height,top,hz,cuts};
}

function overview({packets,selected,now,end,span,fraction},axis) {
  const {ctx,w,h} = surface($("overview"));
  const at = t => (t-now+300)/300*w;
  const start = end-span*(1-fraction);
  const left = at(start), right = at(end);
  if (fraction) {
    ctx.fillStyle = "#58e6bf29";
    for (const s of axis.intervals.slice(1)) ctx.fillRect(at(s.start),1,Math.max(1,(s.end-s.start)/300*w),h-2);
  }
  ctx.fillStyle = "#58e6bf19";
  ctx.fillRect(left,0,right-left,h);
  for (const p of packets) {
    ctx.fillStyle = selected===p.id ? colors.selected : colors[category(p)]+"99";
    const bar = Math.min(h-6, 5+(p.sf-7)*3+(p.id===selected?7:0));
    ctx.fillRect(Math.floor(at(p.time)),h-bar-3,Math.max(1.5,p.airtime/300*w),bar);
  }
  ctx.strokeStyle = "#58e6bfbf";
  ctx.beginPath(); ctx.roundRect(left+.5,.5,right-left-1,h-1,4); ctx.stroke();
  ctx.fillStyle = "#58e6bf";
  for (const x of [left+3,right-5]) ctx.fillRect(x,h/2-5,2,10);
  $("overview").setAttribute("aria-valuenow",Math.round(end-now));
  return {left,right,w};
}
