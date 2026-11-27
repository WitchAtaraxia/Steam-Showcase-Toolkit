const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../runtime/web/app.js'), 'utf8');
const handlers = {};
const element = value => ({value, addEventListener(){}, classList:{toggle(){}}, setAttribute(){}});
const callbacks = new Map();
let id = 0, pauses = 0;
const video = {
  currentTime: 0, paused: true, seeking: false,
  addEventListener(name, fn){handlers[name] = fn;},
  play(){this.paused = false; handlers.playing(); return Promise.resolve();},
  pause(){this.paused = true; pauses++; handlers.pause();},
};
const smoothInput = {checked:false,addEventListener(){}};
const head = {currentTime:0, paused:true, style:{}, classList:{add(){},remove(){}}, play(){this.paused=false;return Promise.resolve();},pause(){this.paused=true;}};
const context = vm.createContext({
  videoPreview: video, loopHeadPreview:head, smoothLoopInput:smoothInput, loopBlendInput:element('.3'), fpsInput:element('30'), state:{duration:5,fps:30}, isVideo:()=>true,
  startInput:element('1'), endInput:element('4'), seekInput:element('0'), seekTime:{},
  trimStart:element('1'), trimEnd:element('4'), clipTimeline:{style:{setProperty(){}}}, clipDuration:{},
  seamPreviewButton:element(), playPauseButton:element(), clamp:(v,a,b)=>Math.max(a,Math.min(b,v)),
  requestAnimationFrame(fn){callbacks.set(++id, fn);return id;},
  cancelAnimationFrame(key){callbacks.delete(key);},
  setTimeout(){throw new Error('Loop preview must not introduce a timed pause');},
});
vm.runInContext(source.slice(source.indexOf('let seamPreviewActive='), source.indexOf('function applyLoopCandidate(')), context);
function tick(time){
  video.currentTime = time;
  assert.equal(callbacks.size, 1);
  const [key, fn] = callbacks.entries().next().value;
  callbacks.delete(key); fn();
}

// Normal trimmed playback wraps without waiting for a timeupdate event.
video.play(); tick(3.99);
assert.equal(video.currentTime, 1);
video.seeking = true; tick(4);
assert.equal(video.currentTime, 4);
video.seeking = false;
handlers.playing(); handlers.playing();
assert.equal(callbacks.size, 1, 'Only one display-frame clock may run');
video.pause(); assert.equal(callbacks.size, 0);

// Seam tail→head and artificial head→tail reset have no deliberate pause.
vm.runInContext('startSeamPreview()', context);
const before = pauses;
tick(3.99); assert.equal(video.currentTime, 1);
tick(1.64); assert.equal(video.currentTime, 3.35);
assert.equal(pauses, before);
vm.runInContext('stopSeamPreview()', context);
assert.equal(callbacks.size, 0);

// Physical video end must restart normal Play as well as Preview Seam.
video.currentTime = 5; video.paused = true; handlers.ended();
assert.equal(video.currentTime, 1); assert.equal(video.paused, false);
handlers.emptied(); assert.equal(callbacks.size, 0);
// The displayed blend uses the same overlap and rotated loop start as export.
smoothInput.checked=true;
video.play(); tick(3.85);
assert.ok(Math.abs(Number(head.style.opacity)-.5)<1e-6);
assert.ok(Math.abs(head.currentTime-1.15)<1e-6);
assert.equal(head.paused,false);
tick(3.99); assert.equal(video.currentTime,1.3);
handlers.seeked(); assert.equal(head.paused,true);
video.pause(); assert.equal(callbacks.size,0);
console.log('Preview loop and crossfade checks passed');

