const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const source = fs.readFileSync(path.join(__dirname,'../runtime/web/app.js'),'utf8');
const nodes = {};
for(const id of ['tintMatrix','tintValue','resetTint','timelineFrames'])nodes[id]={style:{},setAttribute(k,v){this[k]=v;},addEventListener(e,fn){this[e]=fn;}};
const context = vm.createContext({
  $:s=>nodes[s.slice(1)],parseInt,Number,updateExtraSummary(){},
  tintColor:{value:'#ff80cc',addEventListener(){}},tintStrength:{value:'35',addEventListener(){}},
  imagePreview:{style:{}},videoPreview:{style:{}},loopHeadPreview:{style:{}},
});
vm.runInContext(source.slice(source.indexOf('function applyTint('),source.indexOf("const startInput")),context);
vm.runInContext('applyTint()',context);
const matrix=nodes.tintMatrix.values.split(' ').map(Number);
assert.ok(Math.abs(matrix[9]-.35*128/255)<1e-12);
assert.equal(matrix[0],.65);assert.equal(matrix[4],.35);assert.equal(matrix[18],1,'Alpha stays unchanged');
assert.equal(context.videoPreview.style.filter,'url(#mediaTint)');
assert.equal(context.loopHeadPreview.style.filter,'url(#mediaTint)');
assert.equal(nodes.timelineFrames.style.filter,'url(#mediaTint)');
nodes.resetTint.click();
assert.equal(context.tintStrength.value,'0');assert.equal(context.imagePreview.style.filter,'none');
assert.equal(nodes.tintValue.textContent,'0% · Off');
assert.ok(source.includes('tint_color:tintColor.value,tint_strength:tintStrength.value'),'Every export engine sends the same tint settings');
console.log('Tint preview, alpha, reset, and export settings passed');

const html=fs.readFileSync(path.join(__dirname,'../runtime/web/index.html'),'utf8');
const panel=html.match(/<details id="tintPanel"([^>]*)>([\s\S]*?)<\/details>/);
assert.ok(panel&&!/\bopen\b/.test(panel[1]),'Tint starts collapsed');
assert.ok(panel[2].includes('id="tintColor"')&&panel[2].includes('id="tintStrength"'));
assert.ok(html.indexOf('id="tintPanel"')<html.indexOf('id="stageWrap"'),'Tint controls share the editor with the live preview');
const events={}, tintPanel={open:true,addEventListener:(name,fn)=>events[name]=fn}, extra={open:false,addEventListener(){}};
const settings={offsetHeight:154,getBoundingClientRect:()=>({left:0})};
const wrap={clientWidth:640,getBoundingClientRect:()=>({left:0})}, hint={offsetHeight:18,classList:{toggle(){}}};
const layout=vm.createContext({
  state:{file:{},width:613,height:917},stage:{style:{}},imagePreview:{style:{}},videoPreview:{style:{}},loopHeadPreview:{style:{}},
  window:{innerHeight:600,addEventListener:(name,fn)=>events[name]=fn},
  $:s=>({'#tintPanel':tintPanel,'#extraOptions':extra,'#editorSettings':settings,'#stageWrap':wrap,'#dragHint':hint,'#previewEditor':{scrollIntoView(options){events.scrolled=options.block;}}}[s]),
  previewCanvas:()=>({w:613,h:917}),previewLayout:()=>({width:100,height:150,left:0,top:0,overflowX:0,overflowY:0}),
  isVideo:()=>false,canFrameMode:()=>true,fitInput:{value:'cover'},zoomInput:{},
  panPad:{classList:{toggle(){}}},updatePanPad(){},buildOverlay(){},updateGeometryText(){},
});
vm.runInContext(source.slice(source.indexOf('function applyFraming('),source.indexOf('function updateGeometryText(')),layout);
vm.runInContext(source.slice(source.indexOf("for(const id of ['tintPanel','extraOptions'])")),layout);
for(const [width,height,controlsHeight] of [[640,600,154],[340,500,190],[280,360,190],[1000,900,120]]){
  wrap.clientWidth=width;layout.window.innerHeight=height;settings.offsetHeight=controlsHeight;
  events.toggle();
  const w=parseFloat(layout.stage.style.width),h=parseFloat(layout.stage.style.height);
  assert.ok(w<=width&&h+controlsHeight+hint.offsetHeight+90<=height+.01,'Controls and full preview fit together');
  assert.ok(Math.abs(w/h-613/917)<1e-12,'Preview resizing preserves the crop aspect');
  assert.equal(events.scrolled,'start');
}
settings.getBoundingClientRect=()=>({left:700});settings.offsetHeight=1200;layout.window.innerHeight=600;
events.toggle();assert.equal(parseFloat(layout.stage.style.height),492,'Side settings can scroll without shrinking the preview');
tintPanel.open=false;wrap.clientWidth=640;events.toggle();
assert.equal(parseFloat(layout.stage.style.height),520,'Closing Tint restores the normal preview');
wrap.clientWidth=300;events.resize();assert.ok(parseFloat(layout.stage.style.width)<=300,'Window resize also fits the preview');
console.log('Tint layout: collapsed controls, short/narrow windows, crop aspect, resize, and restored preview passed');
