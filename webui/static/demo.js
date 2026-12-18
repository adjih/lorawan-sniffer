"use strict";

// Entirely synthetic. Packet ages use the same end-of-reception convention as the SDR.
function simulation(start) {
  const boards = [7, 3, 12, 5, 9, 2, 14].map(n => ({
    name: "Board " + String(n).padStart(2, "0"),
    dev_eui: "02000000ABCD00" + String(n).padStart(2, "0"),
    dev_addr: "260B7C" + String(n).padStart(2, "0")
  }));
  function random(seed) {
    return () => {
      seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
      return seed / 4294967296;
    };
  }
  const channels = [867.1,867.3,867.5,867.7,867.9,868.1,868.3,868.5];
  // Seconds, channel, SF, board, type. Stagger receptions across the band.
  const schedule = [
    [1.1,2,9,1,"up"],[3.2,6,7,2,"up"],[5.9,0,10,4,"up"],[8.1,5,9,3,"join"],
    [10.8,3,12,6,"up"],[12.4,7,7,1,"up"],[13.47,7,7,1,"down"],[15.5,1,8,2,"up"],
    [18.2,5,10,0,"up"],[20.3,2,7,4,"failed"],[22.8,7,8,5,"join"],
    [24.7,0,7,6,"up"],[26.2,4,9,0,"up"],[28.5,6,7,0,"up"]
  ];
  let period = -10;
  let frames = [];
  let tick = Math.round(start * 10) - 3000;
  function advance(end, addRow, addPacket) {
    while (period * 30 + start < end + 2) {
      const rand = random(891 + period);
      for (const [s,ch,sf,idx,kind] of schedule) {
        const time = start + period * 30 + s + (period === -1 ? 0 : rand() * .65);
        const id = 5400 + period * 30 + Math.round(s);
        const board = boards[(idx + Math.abs(period + 1)) % boards.length];
        const down = kind === "down", join = kind === "join", failed = kind === "failed";
        const size = down ? 12 : join ? 23 : 21;
        const airtime = (20.25 + 5 * Math.ceil((8*size - 4*sf + 28 + (down ? 0 : 16)) / (4*(sf-(sf>=11?2:0))))) * 2**sf / 125000;
        const bytes = Array.from({length:8}, () => Math.floor(rand()*256).toString(16).padStart(2,"0")).join("");
        const freq = channels[(ch + Math.abs(period+1)*2) % 8] * 1e6;
        const p = {
          id, time, freq, sf, airtime, size, cr:1, bw:125000, direction: down ? "down" : "up",
          status: down ? "no_crc" : failed ? "crc_error" : "ok",
          mtype: join ? "join_request" : down ? "unconfirmed_down" : s === 12.4 ? "confirmed_up" : "unconfirmed_up",
          snr: failed ? -11.2 : rand()*13 - 1, rssi_dbfs: -32 - rand()*21,
          board: failed ? null : board, signal: !failed,
          mac: failed ? null : join ? {dev_nonce:id} : {fcnt:id-4800, adr:true, ack:down, ...(!down && {fport:2, frm_payload:bytes})},
          gateway: !down && !failed && s !== 15.5 ? {rssi:Math.round(-65 - rand()*32), snr:rand()*8+2, match:"exact"} : null
        };
        frames.push(p);
      }
      period++;
    }
    if (tick < (end-300)*10) tick = Math.round((end-300)*10);
    for (;tick < Math.floor(end*10); tick++) {
      const t = tick/10, rand = random(tick);
      const levels = new Uint8Array(512);
      for (let k=0; k<512; k++) {
        const noise = (rand()+rand()+rand()-1.5)*7 + 1.15*Math.sin(k*.21) + Math.cos(k*.075);
        levels[k] = 132 + noise + (k === 256 ? 8 : 0);
      }
      for (const p of frames) {
        if (p.time >= t+.1 || p.time + p.airtime <= t) continue;
        const center = Math.round((p.freq-866800000)/2000000*512);
        for (let k=-18;k<=18;k++) {
          const power = (p.status === "crc_error" ? 11 : 41) * Math.min(1,(19-Math.abs(k))/4);
          levels[center+k] += power * (.52+rand()*.63);
        }
      }
      addRow(t, levels);
    }
    frames = frames.filter(p => {
      if (p.time + p.airtime > end) return true;
      if (p.time >= end - 300) addPacket(p);
      return false;
    });
  }
  return advance;
}
