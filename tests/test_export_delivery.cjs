const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const source=fs.readFileSync(path.join(__dirname,'../runtime/web/app.js'),'utf8');
const html=fs.readFileSync(path.join(__dirname,'../runtime/web/index.html'),'utf8');
const callbacks={}, zip={checked:false}, badge={}, result={classList:{add(){},remove(){}}};
let request, response, downloads=0;
const exportStatusEl={};
const context=vm.createContext({
  state:{file:{name:'input.png'},mode:'artwork',generation:1,ready:true,exporting:false,panX:0,panY:0},
  processButton:{addEventListener:(event,fn)=>callbacks[event]=fn},heightInput:{checkValidity:()=>true},
  tintColor:{value:'#ff8acb'},tintStrength:{value:'0'},fitInput:{value:'cover'},
  isGif:()=>false,isImage:()=>true,isVideo:()=>false,frameHeight:()=>0,currentZoom:()=>1,
  $:selector=>selector==='#zipOutput'?zip:{textContent:'Artwork Showcase preview'},badge,resultEl:result,exportStatusEl,
  postFile:async(url,params)=>{request=params;return response;},usesLegacyGif:()=>false,
  document:{createElement:()=>({click(){downloads++;},remove(){}}),body:{appendChild(){}}},
  URL:{createObjectURL:()=> 'blob:zip',revokeObjectURL(){}},setTimeout:fn=>fn(),
});
vm.runInContext(source.slice(source.indexOf("processButton.addEventListener('click',async()=>{"),source.indexOf('\nrenderMode();')),context);
(async()=>{
  response={ok:true,json:async()=>({folder:'C:\\Toolkit\\Exports\\batch',folder_opened:true,meta:null})};
  await callbacks.click();assert.equal(request.delivery,'folder');assert.equal(downloads,0);assert.match(exportStatusEl.textContent,/Saved to C:/);
  response={ok:true,json:async()=>({folder:'C:\\Toolkit\\Exports\\batch',folder_opened:false,meta:null})};
  await callbacks.click();assert.match(exportStatusEl.textContent,/open this folder manually/);
  zip.checked=true;response={ok:true,blob:async()=>({}),headers:{get:()=>null}};
  const pending=callbacks.click();
  context.state.mode='workshop';
  context.state.file={name:'next.png'};
  await pending;
  assert.equal(request.delivery,'zip');assert.equal(downloads,1);
  assert.equal(exportStatusEl.textContent,'input.png · Artwork Showcase · Done. ZIP downloaded.');
  assert.match(html,/<input id="zipOutput" type="checkbox">/,'Folder delivery is the default');
  console.log('Export delivery: folder default, ZIP option, and failed auto-open status passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
