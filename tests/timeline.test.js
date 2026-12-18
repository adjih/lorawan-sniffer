// Run with node --test tests/timeline.test.js. No package install required.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync(require.resolve('../webui/static/timeline.js'), 'utf8');
const {timeline, boardMatches, normalize} = vm.runInNewContext(src+'\n({timeline,boardMatches,normalize});');

const frame = (time, airtime=.1) => ({time, airtime});
test('linear time stays on the right, even when there are no matches', () => {
  for (const fraction of [0,.25,.5,.75]) {
    const {intervals,scale} = timeline([],100,20,800,fraction,0);
    assert.equal(intervals.length,1);
    assert.equal(intervals[0].start,80+fraction*20);
    assert.equal(intervals[0].right,800);
    assert.equal(scale,40);
  }
});
test('compact mode keeps margins, coalesces overlaps and measures each skipped interval', () => {
  const {intervals,cuts,scale} = timeline([frame(96),frame(71),frame(70,2),frame(40)],100,20,800,.5,0);
  assert.equal(intervals.length,3);
  assert.equal(intervals[1].start,69.65);
  assert.equal(intervals[1].end,72.35);
  assert.equal(cuts.length,2);
  assert.ok(Math.abs(cuts[0].seconds-17.65)<1e-6);
  assert.ok(Math.abs(cuts[1].seconds-29.2)<1e-6);
  for (const r of intervals) assert.ok(Math.abs((r.end-r.start)*scale-(r.right-r.x))<.001);
});
test('a packet spanning the split stays continuous', () => {
  const {intervals, cuts} = timeline([frame(89,2)],100,20,800,.5,0);
  assert.equal(cuts.length,0);
  assert.equal(intervals[1].end,intervals[0].start);
  assert.equal(intervals[1].right,intervals[0].x);
});
test('lookup accepts TTN hex formats and omits anonymous frames when filtering', () => {
  const board={name:"Board 07", dev_addr:"260B7C07", dev_eui:"02000000ABCD0007"};
  for (const q of ["Board 07","02:00:00:00:ab:cd:00:07","0x260b7c07","26 0B 7C 07"]) {
    assert.ok(boardMatches(board,normalize(q)));
    assert.ok(!boardMatches(null,normalize(q)));
  }
});
