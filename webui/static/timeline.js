"use strict";

// Coordinates are CSS pixels from the left of the plot, excluding the MHz axis.
// Input is newest first. Even across a cut the slope (pixels per second) never changes.
function timeline(packets, end, duration, width, fraction, earliest) {
  const scale = width / duration;
  const boundary = end - duration * (1 - fraction);
  const split = width * fraction;
  const intervals = [{start: boundary, end, x: split, right: width}];
  const cuts = [];
  if (fraction) {
    const windows = [];
    for (const p of packets) {
      const start = Math.max(earliest, p.time - .35);
      const stop = Math.min(boundary, p.time + p.airtime + .35);
      if (stop > start) windows.push([start, stop]);
    }
    // Merge in chronological order so a long packet can span several short ones.
    const groups = [];
    for (const [a, b] of windows.reverse()) {
      const last = groups.at(-1);
      if (last && last[1] + .25 >= a) last[1] = Math.max(b, last[1]);
      else groups.push([a, b]);
    }
    let right = split, next = boundary;
    for (const [a, b] of groups.reverse()) {
      const gap = next - b;
      if (gap > .25) {
        const seam = Math.min(20, width * .03);
        if (right < seam + 2) break;
        cuts.push({x: right - seam / 2, seconds: gap});
        right -= seam;
      }
      const stop = gap > .25 ? b : next;
      const start = Math.max(a, stop - right / scale);
      const x = Math.max(0, right - (stop - start) * scale);
      intervals.push({start, end: stop, x, right});
      next = a;
      right = x;
      if (right < 1) break;
    }
  }
  return {scale, intervals, cuts, split, boundary};
}

function normalize(text) {
  return text.toLowerCase().replace(/[\s:\-]/g, "").replace(/^0x/, "");
}

function boardMatches(board, query) {
  if (!query) return true;
  return !!board && [board.name, board.dev_addr, board.dev_eui].some(s => s && normalize(s).includes(query));
}

function category(p) {
  if (["crc_error", "undecoded"].includes(p.status)) return "damaged";
  if (p.mtype?.includes("join")) return "join";
  return p.direction;
}

function clock(t, ms = false) {
  return new Date(Math.round(t * 1000)).toISOString().slice(11, ms ? 23 : 19);
}

const palette = ["#080e21","#101b40","#192e65","#234e9d","#197ac4","#1fcad9","#61f3cd","#e2f974","#ffb142","#ff5e39"];
function colorScale(floor, range) {
  const colors = palette.map(c => [1,3,5].map(i => parseInt(c.slice(i,i+2),16)));
  const lut = new Uint8ClampedArray(256 * 4);
  for (let i=0; i<256; i++) {
    const f = Math.max(0, Math.min(.99999, (i-floor)/range)) * (colors.length-1);
    const j = Math.floor(f);
    for (let k=0; k<3; k++) lut[i*4+k] = colors[j][k] + (colors[j+1][k]-colors[j][k])*(f-j);
    lut[i*4+3]=255;
  }
  return new Uint32Array(lut.buffer);
}
