const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../runtime/web/app.js'),'utf8');
const handlers={},classes=new Set(),loaded=[];
const document={body:{classList:{add:c=>classes.add(c),remove:c=>classes.delete(c),contains:c=>classes.has(c)}},
  addEventListener:(type,fn)=>{handlers[type]=fn;}};
vm.runInNewContext(source.slice(source.indexOf('let fileDragDepth='),source.indexOf("$$('.tab').forEach(btn=>btn.addEventListener")),
  {document,loadFile:file=>loaded.push(file)});
const video={name:'clip.mp4'};
const event=(types=['Files'],files=[])=>({dataTransfer:{types,files},preventDefault(){this.prevented=true;}});
let e=event();handlers.dragenter(e);assert.equal(e.prevented,true);assert.equal(e.dataTransfer.dropEffect,'copy');
handlers.dragenter(event());handlers.dragleave();assert.ok(classes.has('file-drag'),'Crossing child elements keeps the drop cue visible');
handlers.dragleave();assert.ok(!classes.has('file-drag'),'Leaving the page clears the cue');
e=event();handlers.dragover(e);assert.equal(e.prevented,true,'File drops outside the picker are accepted');
e=event(['Files'],[video]);handlers.drop(e);assert.equal(e.prevented,true,'Dropping files cannot navigate away');
assert.deepEqual(loaded,[video]);assert.ok(!classes.has('file-drag'));
e=event([], [video]);handlers.drop(e);assert.equal(e.prevented,true,'File lists also work without a types list');
for(const type of ['dragenter','dragover','drop']) {e=event(['text/plain']);handlers[type](e);assert.ok(!e.prevented,'Text and internal drags keep their normal behavior');}
for(const cancel of [()=>handlers.keydown({key:'Escape'}),()=>handlers.dragend()]) {
  handlers.dragenter(event());cancel();assert.ok(!classes.has('file-drag'),'Cancelled drags leave no overlay');
  handlers.dragenter(event());handlers.dragleave();assert.ok(!classes.has('file-drag'),'Cancelled drags reset nesting depth');
}
const before=loaded.length;classes.add('collage-open');
e=event();handlers.dragover(e);assert.equal(e.prevented,true);assert.equal(e.dataTransfer.dropEffect,'none');
e=event(['Files'],[video]);handlers.drop(e);assert.equal(e.prevented,true);assert.equal(loaded.length,before,'Collage header drops never replace hidden Showcase media');
assert.ok(!classes.has('file-drag'));
console.log('Page file drop: navigation guard, one import, nested targets, text drags, cancellation, and collage isolation passed');
