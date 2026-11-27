const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const root=path.join(__dirname,'../runtime/web');
const source=fs.readFileSync(path.join(root,'app.js'),'utf8');
const html=fs.readFileSync(path.join(root,'index.html'),'utf8');
const summary={};
const context=vm.createContext({
  tintStrength:{value:'0'},fitInput:{value:'cover'},smoothLoopInput:{checked:false},adaptiveFpsInput:{checked:true},
  frameHeight:()=>0,canFrameMode:()=>true,isVideo:()=>true,
  $:s=>s==='#extraSummary'?summary:{addEventListener(){}},
});
vm.runInContext(source.slice(source.indexOf('function updateExtraSummary('),source.indexOf('function markTransformDirty(')),context);
vm.runInContext('updateExtraSummary()',context);assert.equal(summary.textContent,'Optional adjustments');
context.fitInput.value='contain';vm.runInContext('updateExtraSummary()',context);assert.equal(summary.textContent,'1 adjustment active');
context.smoothLoopInput.checked=true;vm.runInContext('updateExtraSummary()',context);assert.equal(summary.textContent,'2 adjustments active');
context.isVideo=()=>false;vm.runInContext('updateExtraSummary()',context);assert.equal(summary.textContent,'1 adjustment active','Video-only settings do not appear active for stills');
context.fitInput.value='cover';vm.runInContext('updateExtraSummary()',context);assert.equal(summary.textContent,'Optional adjustments');
const details=html.match(/<details id="extraOptions"([^>]*)>([\s\S]*?)<\/details>/);
assert.ok(details&&!/\bopen\b/.test(details[1]),'Extra Options starts collapsed');
for(const id of ['heightInput','fitInput','smoothLoopInput','adaptiveFpsInput'])assert.ok(details[2].includes(`id="${id}"`),id+' belongs in Extra Options');
assert.ok(!html.includes('limitInput')&&!source.includes('limitInput'),'The editor relies on the backend Steam limit without a manual size control');
for(const id of ['zoomInput','clipTimeline','bestLoopButton','loopInfo','processButton','tintColor','tintStrength'])assert.ok(!details[2].includes(`id="${id}"`),id+' stays beside the preview or visible');
console.log('Extra Options: collapsed defaults, essential controls, and hidden-setting indicators passed');
