const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname, '../runtime/web/app.js'), 'utf8');
const input = value => ({value, handlers:{}, attrs:{}, addEventListener(name,fn){this.handlers[name]=fn;},setAttribute(name,value){this.attrs[name]=value;}});
const styles = {};
let pauses = 0;
const context = vm.createContext({
  state:{duration:10}, startInput:input('1'), endInput:input('8'), trimStart:input('1'), trimEnd:input('8'),
  seekInput:input('0'), seekTime:{}, clipDuration:{}, clipTimeline:{style:{setProperty(name,value){styles[name]=value;}}},
  videoPreview:{currentTime:0,addEventListener(){}}, isVideo:()=>true,
  stopSeamPreview(){pauses++;}, clamp:(v,a,b)=>Math.max(a,Math.min(b,v)),
});
vm.runInContext(source.slice(source.indexOf('function sanitizeClip('),source.indexOf('function stopPreviewClock(')),context);
context.trimStart.value='2.34'; context.trimStart.handlers.input();
assert.equal(context.startInput.value,'2.34'); assert.equal(context.endInput.value,'8.00');
assert.equal(context.videoPreview.currentTime,2.34, 'Start drag previews the chosen frame immediately');
context.trimEnd.value='6.78'; context.trimEnd.handlers.input();
assert.equal(context.endInput.value,'6.78'); assert.ok(Math.abs(context.videoPreview.currentTime-6.779)<1e-9);
assert.equal(context.clipDuration.textContent,'Selected: 4.44s');
assert.equal(styles['--clip-start'],'23.4%');
context.trimStart.value='9'; context.trimStart.handlers.input();
assert.equal(context.startInput.value,'6.68'); assert.equal(context.endInput.value,'6.78', 'Dragging Start cannot move End');
context.trimEnd.value='0'; context.trimEnd.handlers.input();
assert.equal(context.startInput.value,'6.68'); assert.equal(context.endInput.value,'6.78', 'Dragging End cannot move Start');
context.startInput.value='1.25'; context.startInput.handlers.change();
assert.equal(context.trimStart.value,'1.25');
context.endInput.value='3.5'; context.endInput.handlers.change();
assert.equal(context.trimEnd.value,'3.5');
context.startInput.value='NaN'; context.endInput.value='Infinity';
assert.deepEqual(JSON.parse(vm.runInContext('JSON.stringify(sanitizeClip())',context)),{s:0,e:10});
context.state.duration=.05; context.startInput.value='0'; context.endInput.value='.05';
assert.deepEqual(JSON.parse(vm.runInContext('JSON.stringify(sanitizeClip())',context)),{s:0,e:.05});
context.state.duration=10; context.startInput.value='10'; context.endInput.value='10';
assert.deepEqual(JSON.parse(vm.runInContext('JSON.stringify(sanitizeClip())',context)),{s:9.9,e:10});
assert.ok(pauses>=6);
console.log('Trim handles: live seeking, shared numeric fields, crossing guards, and short clips passed');

// Applying the search result itself must not be mistaken for a stale user selection.
context.state.ready=true; context.state.file={name:'test.mp4'}; context.state.generation=1;
context.startInput.value='1'; context.endInput.value='8';
context.bestLoopButton=input(''); context.loopInfo={};
context.postFile=async(path,params)=>{
  assert.deepEqual(JSON.parse(JSON.stringify(params)),{start:1,end:8});
  return {ok:true,json:async()=>({start:2,end:6})};
};
context.renderLoopCandidates=data=>{context.startInput.value=String(data.start);context.endInput.value=String(data.end);context.loopInfo.textContent='Loop results';};
vm.runInContext(source.slice(source.indexOf("bestLoopButton.addEventListener('click'"),source.indexOf("processButton.addEventListener('click'")),context);
context.bestLoopButton.handlers.click().then(()=>{
  assert.equal(context.loopInfo.textContent,'Loop results');
  assert.equal(context.bestLoopButton.disabled,false);
  console.log('Best Loop keeps successful results after applying its trim');
}).catch(error=>{console.error(error);process.exitCode=1;});
