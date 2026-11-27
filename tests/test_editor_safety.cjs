const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const root = path.resolve(__dirname, '../runtime/web');
const html = fs.readFileSync(path.join(root, 'collage.html'), 'utf8');
const handlers = {}, elements = new Map(), revoked = [];
const element = () => ({value:'',style:{setProperty(){}},classList:{add(){},remove(){},toggle(){}},
  clientWidth:630, querySelectorAll:()=>[],addEventListener(){}});
const document = {body:element(),activeElement:{},addEventListener(){},querySelectorAll:()=>[],
  querySelector(selector){if(!selector.startsWith('#'))return null;if(!elements.has(selector))elements.set(selector,element());return elements.get(selector);},
  createElement:()=>({getContext:()=>({})})};
const window = {addEventListener:(name,fn)=>handlers[name]=fn};
const context = vm.createContext({document,window,Blob,TextEncoder,TextDecoder,Uint8Array,Uint8ClampedArray,Uint16Array,Uint32Array,Float64Array,
  URL:{createObjectURL:()=>`blob:restored-${revoked.length}`,revokeObjectURL:url=>revoked.push(url)},CSS:{escape:String},console,
  setTimeout:()=>0,clearTimeout(){},requestAnimationFrame:()=>0,cancelAnimationFrame(){},
  fetch:async()=>({ok:true,json:async()=>({projects:[]}),blob:async()=>new Blob(['test'])}),
  Image:class{naturalWidth=20;naturalHeight=10;set src(value){queueMicrotask(()=>this.onload());}}});
vm.runInContext(html.slice(html.lastIndexOf('<script>')+8,html.lastIndexOf('</script>')),context);

(async()=>{
  const d=window.__collageDebug;
  assert.equal(d.isDirty(),false);
  const first=await d.addDataUrl('blob:first','First');
  assert.equal(d.isDirty(),true);
  let prevented=false;handlers.beforeunload({preventDefault(){prevented=true;}});assert.equal(prevented,true);
  d.markSaved();assert.equal(d.isDirty(),false);
  await d.loadProjectBuffer(await d.buildProjectBlob().arrayBuffer(),'Roundtrip');
  assert.equal(d.cacheSizes().images,1);assert.equal(d.isDirty(),false);
  assert.ok(!revoked.includes(d.state.sections[0].url),'Loading must keep the newly restored media alive');
  d.removeSection(d.state.sections[0]);
  assert.equal(d.cacheSizes().media,1,'Undo must retain removed media');
  d.undo();assert.equal(d.state.sections[0].id,first);
  d.redo();assert.equal(d.state.sections.length,0);
  for(let i=0;i<65;i++){d.pushHistory();d.state.bg=`#${(i+1).toString(16).padStart(6,'0')}`;}
  d.pruneMedia();assert.equal(d.cacheSizes().media,0);assert.ok(revoked.includes('blob:first'));
  await d.addDataUrl('blob:second');d.removeSection(d.state.sections[0]);
  d.resetProjectState();assert.equal(d.cacheSizes().images,0);assert.equal(d.cacheSizes().media,0);assert.equal(d.isDirty(),false);

  // A Steam-patched ending is accepted, other truncated extensions are rejected.
  vm.runInContext(`const enc=new GifEncoder(2,1);const palette=new Uint8Array(768);palette[3]=255;
    enc.addIndexedFrame(new Uint8Array([1,0]),palette,10,0,null,2);
    enc.addIndexedFrame(new Uint8Array([0,1]),palette,10,0,null,2);`,context);
  const raw=new Uint8Array(await vm.runInContext('enc.finish().arrayBuffer()',context));
  raw[raw.length-1]=0x21;context.raw=raw;
  assert.equal(vm.runInContext('parseGif(raw).frames.length',context),2);
  const alpha=vm.runInContext('const player=new GifPlayer(parseGif(raw));player.setTimeCs(10);Array.from(player.screen)',context);
  assert.deepEqual([alpha[3],alpha[7]],[0,255]);
  context.truncated=new Uint8Array([...raw,0xf9]);
  assert.throws(()=>vm.runInContext('parseGif(truncated)',context));
  assert.equal(vm.runInContext('quantizeRgba(new Uint8Array([255,0,0,255]),1,1,true).transparentIndex',context),0);

  const source=fs.readFileSync(path.join(root,'app.js'),'utf8'),pending=[];
  const ui=vm.createContext({state:{},timelineVideo:null,URL:{createObjectURL:f=>'blob:'+f.name,revokeObjectURL(){}},
    stopSeamPreview(){},resetMediaElements(){},postFile(){return new Promise(r=>pending.push(r));},
    badge:element(),processButton:element(),bestLoopButton:element(),loopInfo:{replaceChildren(){}},resultEl:element(),
    $:()=>element(),isVideo:()=>false,isImage:()=>true,isGif:()=>false,imagePreview:element(),
    resetFraming(){},renderMode(){},setStatus(){},isUnframedMode:()=>false,formatBytes:String});
  vm.runInContext(source.slice(source.indexOf('async function loadFile('),source.indexOf("fileInput.addEventListener('change'")),ui);
  const a=vm.runInContext("loadFile({name:'A.png',size:10})",ui),b=vm.runInContext("loadFile({name:'B.png',size:10})",ui);
  pending[1]({ok:true,json:async()=>({width:200,height:100})});await b;
  pending[0]({ok:true,json:async()=>({width:100,height:200})});await a;
  assert.equal(ui.state.file.name,'B.png');assert.equal(ui.state.width,200);assert.equal(ui.state.height,100);
  const callbacks={}, loopPending=[];
  const loop=vm.createContext({state:{ready:true,generation:1,file:{}},startInput:{value:'1'},endInput:{value:'4'},
    isVideo:()=>true,sanitizeClip:()=>({s:1,e:4}),bestLoopButton:{addEventListener:(name,fn)=>callbacks[name]=fn},
    loopInfo:{textContent:''},postFile:()=>new Promise(resolve=>loopPending.push(resolve)),
    renderLoopCandidates:()=>{throw new Error('Stale loop result applied');}});
  vm.runInContext(source.slice(source.indexOf("bestLoopButton.addEventListener('click',async()=>{"),source.indexOf("processButton.addEventListener('click'")),loop);
  const searching=callbacks.click();loop.startInput.value='2';
  loopPending[0]({ok:true,json:async()=>({start:1,end:4})});await searching;
  assert.equal(loop.bestLoopButton.disabled,false);assert.match(loop.loopInfo.textContent,/Selection changed/);
  console.log('Editor safety: GIF interchange/disposal, dirty state, undo/cache cleanup, and stale probes passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
