const $ = (s) => document.querySelector(s);
const $$ = (s) => [...document.querySelectorAll(s)];
const state = {
  file: null, url: null, width: 0, height: 0, fps: 0, duration: 0,
  mode: 'artwork', kind: null, panX: 0, panY: 0, transformDirty: false,
  generation: 0, ready: false, exporting: false, previewJob: null,
};

const fileInput = $('#fileInput'), dropZone = $('#dropZone'), processButton = $('#processButton');

// Top-level workspace switch. Vertical Collage stays in its own iframe so its
// self-contained collage editor stays isolated from showcase CSS/ID/event
// collisions or duplicating its GIF backend inside this app.
const showcaseTool = $('#showcaseTool'), collageTool = $('#collageTool'), collageFrame = $('#collageFrame');
function setTool(tool){
  const collage = tool === 'collage';
  $$('.tool-tab').forEach(btn => btn.classList.toggle('active', btn.dataset.tool === tool));
  showcaseTool.classList.toggle('hidden', collage);
  collageTool.classList.toggle('hidden', !collage);
  document.body.classList.toggle('collage-open', collage);
  if(collage && !collageFrame.getAttribute('src')) collageFrame.src = collageFrame.dataset.src;
  if(!collage&&state.file) applyFraming();
}
$$('.tool-tab').forEach(btn => btn.addEventListener('click', () => setTool(btn.dataset.tool)));

const statusEl = $('#status'), exportStatusEl = $('#exportStatus'), resultEl = $('#result'), badge = $('#qualityBadge');
const stage = $('#previewStage'), overlay = $('#splitOverlay'), imagePreview = $('#imagePreview'), videoPreview = $('#videoPreview'), panPad = $('#panPad'), panKnob = $('#panKnob');
const heightInput = $('#heightInput'), fitInput = $('#fitInput'), zoomInput = $('#zoomInput'), zoomValue = $('#zoomValue');
const tintColor = $('#tintColor'), tintStrength = $('#tintStrength');

function applyTint(){
  const amount=Number(tintStrength.value)/100;
  const offsets=[1,3,5].map(i=>amount*parseInt(tintColor.value.slice(i,i+2),16)/255), scale=1-amount;
  $('#tintMatrix').setAttribute('values',`${scale} 0 0 0 ${offsets[0]} 0 ${scale} 0 0 ${offsets[1]} 0 0 ${scale} 0 ${offsets[2]} 0 0 0 1 0`);
  $('#tintValue').textContent=amount?`${tintStrength.value}%`:'0% · Off';
  for(const media of [imagePreview,videoPreview,loopHeadPreview,$('#timelineFrames')])media.style.filter=amount?'url(#mediaTint)':'none';
  updateExtraSummary();
}
tintColor.addEventListener('input',applyTint);
tintStrength.addEventListener('input',applyTint);
$('#resetTint').addEventListener('click',()=>{tintStrength.value='0';applyTint();});
const startInput = $('#startInput'), endInput = $('#endInput'), fpsInput = $('#fpsInput'), seekInput = $('#seekInput'), seekTime = $('#seekTime');
const trimStart=$('#trimStart'), trimEnd=$('#trimEnd'), clipTimeline=$('#clipTimeline'), clipDuration=$('#clipDuration');
const smoothLoopInput=$('#smoothLoopInput'), loopBlendInput=$('#loopBlendInput'), loopHeadPreview=$('#loopHeadPreview');
const bestLoopButton = $('#bestLoopButton'), playPauseButton = $('#playPauseButton'), seamPreviewButton = $('#seamPreviewButton'), loopInfo = $('#loopInfo'), adaptiveFpsInput = $('#adaptiveFpsInput');

// Keep one server-held connection per real browser tab. Unlike a JS heartbeat,
// this is not defeated by background-tab timer throttling. The local server
// exits a few seconds after the final Toolkit page connection disappears.
if(location.protocol==='http:'||location.protocol==='https:'){
  const sessionId=(globalThis.crypto?.randomUUID?.()||`${Date.now()}-${Math.random()}`);
  const toolkitSessionStream=new EventSource(`/api/session?id=${encodeURIComponent(sessionId)}`);
}

function formatBytes(n) {
  if (n < 1024) return `${n} B`;
  if (n < 1024*1024) return `${(n/1024).toFixed(1)} KB`;
  return `${(n/(1024*1024)).toFixed(2)} MB`;
}
function setStatus(text, cls='') { statusEl.textContent = text; statusEl.className = `status ${cls}`; }
function modeBaseWidth() { return state.mode === 'artwork' ? 613 : state.mode === 'workshop' ? 632 : state.mode === 'single' ? 630 : state.width; }
function frameHeight() { const v = Number(heightInput.value || 0); return Number.isFinite(v) && v > 0 ? Math.round(v) : 0; }
function currentZoom() { return Number(zoomInput.value || 1); }
function isVideo() { return state.kind === 'video'; }
function isGif() { return state.kind === 'gif'; }
function isImage() { return state.kind === 'image'; }
function clamp(v,a,b){ return Math.max(a,Math.min(b,v)); }
function isUnframedMode(){ return state.mode==='optimize'; }
function canFrameMode(){ return !isUnframedMode(); }
function usesLegacyGif(){
  return isGif()&&!state.transformDirty&&(
    (state.mode==='artwork'&&state.width>=613)||
    (state.mode==='workshop'&&state.width>=632)||
    state.mode==='optimize'
  );
}
function roundCrop(n){
  const whole=Math.floor(n);
  return n-whole===.5&&whole%2===0?whole:Math.round(n);
}

function artworkGeometry(w,h) {
  const steamHeight = Math.floor(h*613/w); if (steamHeight<=0) throw new Error('Too wide for Artwork geometry.');
  let big=Math.floor(h*508/steamHeight), small=Math.floor(h*102/steamHeight);
  for(let i=0;i<Math.max(w*2,1000);i++){
    if(big<=0||small<=0) throw new Error('Too small for Artwork geometry.');
    const bh=roundCrop(h*Math.min(506,big)/big), sh=roundCrop(h*Math.min(100,small)/small);
    if(bh===sh){const left=w-small; if(big>left)break;return {big,small,left,gap:left-big,boxes:[[0,big],[left,w]]};}
    if(bh>sh){big++;small--;} else big--;
  }
  throw new Error('Could not resolve Artwork geometry.');
}
function workshopGeometry(w) {
  const slice=roundCrop(123*w/632), gap=roundCrop((w-slice*5)/4), step=slice+gap;
  return {slice,gap,boxes:[0,step,step*2,step*3,w-slice].map(x=>[x,x+slice])};
}

function previewCanvas() {
  if (!state.width || !state.height) return {w:632,h:360};
  if (state.mode === 'optimize') return {w:state.width,h:state.height};
  if (state.mode === 'guide_long') return {w:320,h:550};
  if (state.mode === 'guide_square') return {w:320,h:320};
  if(usesLegacyGif()&&Math.max(state.width,state.height)<=1000) return {w:state.width,h:state.height};
  const bw=modeBaseWidth(), h=frameHeight();
  if(fitInput.value==='stretch'&&!h) return {w:bw,h:state.height};
  return {w:bw,h:h || Math.max(1,Math.round(bw*state.height/state.width))};
}
function resetMediaElements(){
  imagePreview.classList.add('hidden'); videoPreview.classList.add('hidden');
  hideLoopBlend(); loopHeadPreview.removeAttribute('src'); loopHeadPreview.load();
  imagePreview.removeAttribute('src'); videoPreview.removeAttribute('src'); videoPreview.load();
}
function buildOverlay(canvas=previewCanvas()){
  overlay.innerHTML='';
  if(!['artwork','workshop'].includes(state.mode)) return;
  const addGap=(left,width)=>{ const d=document.createElement('div'); d.className='split-gap'; d.style.left=`${left*100}%`; d.style.width=`${width*100}%`; overlay.appendChild(d); };
  const addEdge=(left)=>{ const d=document.createElement('div'); d.className='split-edge'; d.style.left=`${left*100}%`; overlay.appendChild(d); };
  try{
    const {w,h}=canvas;
    const {boxes}=state.mode==='artwork'?artworkGeometry(w,h):workshopGeometry(w);
    for(let i=1;i<boxes.length;i++){
      const left=boxes[i-1][1]/w,right=boxes[i][0]/w;
      addEdge(left);if(right>left)addGap(left,right-left);addEdge(right);
    }
  }catch{
    // Geometry errors are shown next to the preview.
  }
}
function previewLayout(){
  const r=stage.getBoundingClientRect();
  const boxW=Math.max(1,r.width), boxH=Math.max(1,r.height);
  if(!state.width||!state.height) return {boxW,boxH,width:boxW,height:boxH,left:0,top:0,overflowX:0,overflowY:0};
  if(isUnframedMode()) return {boxW,boxH,width:boxW,height:boxH,left:0,top:0,overflowX:0,overflowY:0};
  const contain=fitInput.value==='contain';
  const stretch=fitInput.value==='stretch';
  if(stretch){
    const z=currentZoom();
    const width=boxW*z, height=boxH*z;
    const overflowX=Math.max(0,width-boxW), overflowY=Math.max(0,height-boxH);
    const left=(boxW-width)/2-state.panX*overflowX/2;
    const top=(boxH-height)/2-state.panY*overflowY/2;
    return {boxW,boxH,width,height,left,top,overflowX,overflowY};
  }
  const base=(contain?Math.min(boxW/state.width,boxH/state.height):Math.max(boxW/state.width,boxH/state.height));
  const z=contain?1:currentZoom();
  const width=state.width*base*z, height=state.height*base*z;
  const overflowX=Math.max(0,width-boxW), overflowY=Math.max(0,height-boxH);
  const left=(boxW-width)/2-state.panX*overflowX/2;
  const top=(boxH-height)/2-state.panY*overflowY/2;
  return {boxW,boxH,width,height,left,top,overflowX,overflowY};
}
function updatePanPad(layout=previewLayout()){
  if(!panPad||!panKnob) return;
  // The knob represents the media's movement, which is the inverse of the
  // encoder crop coordinate: dragging the knob right moves the media right.
  const fx=layout.overflowX<.5?0.5:(-state.panX+1)/2;
  const fy=layout.overflowY<.5?0.5:(-state.panY+1)/2;
  panKnob.style.left=`${12+76*clamp(fx,0,1)}%`;
  panKnob.style.top=`${12+76*clamp(fy,0,1)}%`;
}
function applyFraming(){
  if(!state.file||!$('#stageWrap').clientWidth) return;
  const c=previewCanvas();
  const settings=$('#editorSettings'), beside=settings.getBoundingClientRect().left>$('#stageWrap').getBoundingClientRect().left;
  const maxH=$('#tintPanel').open?Math.min(520,Math.max(60,window.innerHeight-(beside?0:settings.offsetHeight)-$('#dragHint').offsetHeight-90)):520;
  const maxW=Math.min(632,$('#stageWrap').clientWidth), scale=Math.min(1,maxW/c.w,maxH/c.h);
  stage.style.width=`${Math.max(1,c.w*scale)}px`;
  stage.style.height=`${Math.max(1,c.h*scale)}px`;
  stage.style.backgroundColor=isVideo()&&canFrameMode()&&fitInput.value==='contain'?'#000':'';
  const media=isVideo()?videoPreview:imagePreview;
  const layout=previewLayout();
  media.style.objectFit='fill';
  media.style.objectPosition='50% 50%';
  media.style.transform='none';
  media.style.width=`${layout.width}px`;
  media.style.height=`${layout.height}px`;
  media.style.left=`${layout.left}px`;
  media.style.top=`${layout.top}px`;
  const canPan=canFrameMode()&&fitInput.value!=='contain';
  zoomInput.disabled=!canPan;
  $('#dragHint').classList.toggle('hidden',!canPan);
  panPad.classList.toggle('hidden',!canPan);
  panPad.classList.toggle('x-locked',layout.overflowX<.5);
  panPad.classList.toggle('y-locked',layout.overflowY<.5);
  updatePanPad(layout);
  const blendOpacity=loopHeadPreview.style.opacity;
  loopHeadPreview.style.cssText=videoPreview.style.cssText; loopHeadPreview.style.opacity=blendOpacity;
  buildOverlay(c);
  updateGeometryText();
}
function updateGeometryText(){
  if(!state.file) return;
  const c=previewCanvas();
  let text=`Source ${state.width}×${state.height}`;
  if(isVideo()) text+=` · ${state.duration.toFixed(2)}s · ${state.fps.toFixed(2)} FPS`;
  if(state.mode==='artwork'){
    try{
      const g=artworkGeometry(c.w,c.h); text+=` → frame ${c.w}×${c.h}; Artwork split ≈ ${g.big} + ${g.small}, gap ${g.gap}.`;
    }catch{ text+=' · Set a taller frame to preview the split.'; }
  } else if(state.mode==='workshop'){
    const g=workshopGeometry(c.w); text+=` → frame ${c.w}×${c.h}; five ≈ ${g.slice}px slices, gap ${g.gap}px.`;
  } else if(state.mode==='guide_long'){
    text+=` → Long Guide canvas 160:275 (working preview ${c.w}×${c.h}); pan/zoom chooses the final framing.`;
  } else if(state.mode==='guide_square'){
    text+=` → square Guide / single-Workshop canvas 1:1 (working preview ${c.w}×${c.h}); pan/zoom chooses the final framing.`;
  } else if(state.mode==='single'){
    text+=` → one ${c.w}×${c.h} file; no cuts. Pan/zoom chooses the framing; width stays 630px.`;
  } else text+=` → no crop; optimizer keeps the largest useful result it can fit.`;
  if(isGif()&&!state.transformDirty&&state.mode==='workshop'&&state.width<632){
    text+=` Source is ${state.width}px wide; output is normalized to Steam width. Use Stretch to keep the current height.`;
  }
  if(isGif()&&!state.transformDirty&&state.mode==='artwork'&&state.width<613){
    text+=` Source is narrower than the Artwork width; output is normalized to the full frame.`;
  }
  $('#geometryText').textContent=text;
}
function renderMode(){
  const titles={
    artwork:'Artwork Showcase preview',
    workshop:'Workshop Showcase preview',
    guide_long:'Long Guide preview',
    guide_square:'Guide (Square) preview',
    single:'Single GIF preview · 630px wide',
    optimize:'Optimize Only preview',
  };
  $('#previewTitle').textContent=titles[state.mode];
  const noun=isImage()?'image':'GIF';
  processButton.textContent=state.mode==='artwork'?`Build 2 Steam-ready ${noun}s`:state.mode==='workshop'?`Build 5 Steam-ready ${noun}s`:state.mode==='optimize'?`Optimize 1 Steam-ready ${noun}`:`Build 1 Steam-ready ${noun}`;
  $('#framingPanel').classList.toggle('hidden',!state.file||isUnframedMode());
  $('#tintPanel').classList.toggle('hidden',!state.file);
  $('#extraOptions').classList.toggle('hidden',!state.file);
  $('#advancedFraming').classList.toggle('hidden',isUnframedMode());
  $('#videoExtraOptions').classList.toggle('hidden',!isVideo());
  $('#heightField').classList.toggle('hidden',!['artwork','workshop','single'].includes(state.mode));
  $('#resetFraming').disabled=!state.file||isUnframedMode();
  if(state.file) applyFraming();
  updateExtraSummary();
}
function updateExtraSummary(){
  const adjusted=[canFrameMode()&&frameHeight()>0,
    canFrameMode()&&fitInput.value!=='cover',isVideo()&&smoothLoopInput.checked,
    isVideo()&&!adaptiveFpsInput.checked,$('#zipOutput').checked].filter(Boolean).length;
  $('#extraSummary').textContent=adjusted?`${adjusted} adjustment${adjusted===1?'':'s'} active`:'Optional adjustments';
}
$('#extraOptions').addEventListener('input',updateExtraSummary);
$('#extraOptions').addEventListener('change',updateExtraSummary);
function markTransformDirty(){ state.transformDirty=true; applyFraming(); updateExtraSummary(); }
function resetFraming(){ state.panX=0; state.panY=0; heightInput.value=''; fitInput.value='cover'; zoomInput.value='1'; zoomValue.textContent='1.00×'; state.transformDirty=false; applyFraming(); updateExtraSummary(); }

let timelineVideo=null;
async function buildTimeline(url,generation){
  if(timelineVideo){timelineVideo.removeAttribute('src');timelineVideo.load();}
  const source=document.createElement('video'), canvas=$('#timelineFrames'), ctx=canvas.getContext('2d');
  timelineVideo=source; source.muted=true; source.preload='auto';
  // shortcut: cap the overview at twelve frames; use a zoomable strip if long clips need finer navigation.
  const count=clamp(Math.ceil(clipTimeline.clientWidth/96),4,12), w=128, h=72;
  canvas.width=count*w; canvas.height=h; ctx.fillStyle='#101a2a'; ctx.fillRect(0,0,canvas.width,h);
  try{
    await new Promise((resolve,reject)=>{
      const done=error=>{clearTimeout(timer);source.onloadedmetadata=source.onerror=null;error?reject(error):resolve();};
      const timer=setTimeout(()=>done(new Error('Thumbnail metadata timed out')),8000);
      source.onloadedmetadata=()=>done(); source.onerror=()=>done(new Error('Thumbnail decoder unavailable')); source.src=url;
    });
    const duration=Math.min(state.duration,source.duration);
    if(!Number.isFinite(duration)||duration<=0)return;
    for(let i=0;i<count;i++){
      if(generation!==state.generation)return;
      const time=Math.max(.001,Math.min(duration-.001,duration*i/(count-1)));
      await new Promise((resolve,reject)=>{
        const done=error=>{clearTimeout(timer);source.onseeked=source.onerror=source.onemptied=null;error?reject(error):resolve();};
        const timer=setTimeout(()=>done(new Error('Thumbnail seek timed out')),8000);
        source.onseeked=()=>done(); source.onerror=source.onemptied=()=>done(new Error('Thumbnail seek cancelled')); source.currentTime=time;
      });
      if(generation!==state.generation)return;
      const scale=Math.min(w/source.videoWidth,h/source.videoHeight), dw=source.videoWidth*scale, dh=source.videoHeight*scale;
      ctx.drawImage(source,i*w+(w-dw)/2,(h-dh)/2,dw,dh);
    }
  }catch{}finally{
    source.removeAttribute('src');source.load();if(timelineVideo===source)timelineVideo=null;
  }
}

async function postFile(path, params={}, file=state.file){
  const q=new URLSearchParams({...params,filename:file.name});
  return fetch(`${path}?${q}`,{method:'POST',headers:{'Content-Type':file.type||'application/octet-stream'},body:file});
}
function loadPreviewSource(url, signal){
  return new Promise((resolve,reject)=>{
    function finish(error){
      clearTimeout(timer);
      videoPreview.removeEventListener('loadeddata',loaded);
      videoPreview.removeEventListener('error',failed);
      signal.removeEventListener('abort',failed);
      if(error)reject(error);else resolve();
    }
    const loaded=()=>finish(),failed=()=>finish(new Error('Video preview unavailable.'));
    const timer=setTimeout(failed,8000);
    videoPreview.addEventListener('loadeddata',loaded);
    videoPreview.addEventListener('error',failed);
    signal.addEventListener('abort',failed);
    if(signal.aborted)failed();
    else videoPreview.src=url;
  });
}
async function prepareVideoPreview(file,generation,signal){
  const note=$('#videoPreviewStatus');
  let url=state.url;
  try{
    try{ await loadPreviewSource(url,signal); }
    catch(error){
      if(signal.aborted)return;
      note.textContent='Preparing a compatible preview…';
      const query=new URLSearchParams({filename:file.name});
      const res=await fetch(`/api/video-preview?${query}`,{method:'POST',body:file,signal});
      if(!res.ok)throw error;
      const blob=await res.blob();
      if(signal.aborted)return;
      url=URL.createObjectURL(blob);
      URL.revokeObjectURL(state.url);
      state.url=url;
      await loadPreviewSource(url,signal);
    }
    if(signal.aborted)return;
    loopHeadPreview.src=url;
    playPauseButton.disabled=seamPreviewButton.disabled=seekInput.disabled=false;
    badge.className='badge ok'; badge.textContent='Video ready';
    note.textContent='';
    buildTimeline(url,generation);
  }catch{
    if(signal.aborted)return;
    badge.className='badge warn';badge.textContent='Preview unavailable';
    note.textContent='Preview unavailable. Trim by time or export directly from the source.';
  }
}
async function loadFile(file){
  if(!file) return;
  stopSeamPreview();
  const ext=(file.name.split('.').pop()||'').toLowerCase();
  const imageExts=['png','jpg','jpeg','webp','bmp'];
  const ok=['gif','mp4','webm','mov','mkv','avi','m4v',...imageExts].includes(ext);
  if(!ok){setStatus('Choose a GIF, image, or supported video file.','warn');return;}
  const generation=state.generation=(state.generation||0)+1;
  state.previewJob?.abort();
  state.ready=false; state.width=state.height=state.duration=state.fps=0;
  if(timelineVideo){timelineVideo.removeAttribute('src');timelineVideo.load();}
  bestLoopButton.disabled=false; loopInfo.replaceChildren();
  if(state.url) URL.revokeObjectURL(state.url); resetMediaElements();
  state.file=file; state.url=URL.createObjectURL(file); state.kind=ext==='gif'?'gif':imageExts.includes(ext)?'image':'video'; state.transformDirty=false; state.panX=0; state.panY=0;
  badge.className='badge warn'; badge.textContent='Reading media…'; processButton.disabled=true;
  try{
    const res=await postFile('/api/probe',{},file); if(!res.ok) throw new Error((await res.json()).error||'Could not inspect media.');
    const info=await res.json(); if(generation!==state.generation)return;
    state.width=info.width; state.height=info.height; state.fps=Number(info.fps||0); state.duration=Number(info.duration||0);
    $('#fileInfo').textContent=`${file.name} · ${state.width}×${state.height} · ${formatBytes(file.size)}${state.duration?` · ${state.duration.toFixed(2)}s`:''}`;
    if(isVideo()){
      smoothLoopInput.checked=false;
      videoPreview.classList.remove('hidden'); videoPreview.loop=false; adaptiveFpsInput.checked=true;
      playPauseButton.disabled=seamPreviewButton.disabled=seekInput.disabled=true;
      $('#videoPreviewStatus').textContent='Loading preview…';
      const timeline=$('#timelineFrames');
      timeline.getContext('2d').clearRect(0,0,timeline.width,timeline.height);
      startInput.value='0'; endInput.value=state.duration.toFixed(2); fpsInput.value=String(Math.min(50,Math.max(1,Number((state.fps||24).toFixed(3)))));
      seekInput.max=String(state.duration); seekInput.value='0'; seekTime.textContent=`0.00 / ${state.duration.toFixed(2)}s`;
      sanitizeClip();
    } else { imagePreview.src=state.url; imagePreview.classList.remove('hidden'); }
    $('#videoPanel').classList.toggle('hidden',!isVideo()); $('#previewEmpty').classList.add('hidden'); $('#stageWrap').classList.remove('hidden');
    $('#framingPanel').classList.toggle('hidden',isUnframedMode());
    resetFraming(); renderMode(); state.ready=true; processButton.disabled=!!state.exporting;
    badge.className=isVideo()?'badge warn':'badge ok'; badge.textContent=isGif()?'GIF ready':isImage()?'Image ready':'Loading preview…';
    if(isVideo()){state.previewJob=new AbortController();prepareVideoPreview(file,generation,state.previewJob.signal);}
    setStatus(isImage()?'Ready. Adjust framing if needed.':isVideo()?'Ready. Adjust clip/framing if needed.':'Ready. Adjust framing if needed.','ok');
  }catch(err){ if(generation!==state.generation)return; badge.className='badge warn'; badge.textContent='Needs attention'; setStatus(err.message,'warn'); }
}

fileInput.addEventListener('change',()=>loadFile(fileInput.files[0]));
let fileDragDepth=0;
function isFileDrop(e){return Array.from(e.dataTransfer?.types||[]).includes('Files')||e.dataTransfer?.files?.length>0;}
function clearFileDrag(){fileDragDepth=0;document.body.classList.remove('file-drag');}
for(const ev of ['dragenter','dragover']) document.addEventListener(ev,e=>{
  if(!isFileDrop(e)) return;
  e.preventDefault();
  const collage=document.body.classList.contains('collage-open');
  e.dataTransfer.dropEffect=collage?'none':'copy';
  if(collage) return;
  if(ev==='dragenter') fileDragDepth++;
  document.body.classList.add('file-drag');
});
document.addEventListener('dragleave',()=>{if(fileDragDepth>0&&--fileDragDepth===0) clearFileDrag();});
document.addEventListener('drop',e=>{
  clearFileDrag();
  if(!isFileDrop(e)) return;
  e.preventDefault();
  if(!document.body.classList.contains('collage-open')) loadFile(e.dataTransfer.files[0]);
});
document.addEventListener('dragend',clearFileDrag);
document.addEventListener('keydown',e=>{if(e.key==='Escape') clearFileDrag();});
$$('.tab').forEach(btn=>btn.addEventListener('click',()=>{$$('.tab').forEach(x=>x.classList.remove('active'));btn.classList.add('active');state.mode=btn.dataset.mode;renderMode();}));
heightInput.addEventListener('input',markTransformDirty); fitInput.addEventListener('change',markTransformDirty);
zoomInput.addEventListener('input',()=>{zoomValue.textContent=`${Number(zoomInput.value).toFixed(2)}×`;markTransformDirty();});
$('#resetFraming').addEventListener('click',resetFraming);

// Browser media elements never receive pointer input. Framing has two controls:
// direct preview dragging, plus a dedicated pan pad whose blue square behaves
// like a tiny 2-D joystick. The pan pad is the reliable path on browsers where
// media drag gestures are otherwise awkward.
[imagePreview, videoPreview, stage, panPad, panKnob].forEach(el=>el&&el.addEventListener('dragstart',e=>e.preventDefault()));
imagePreview.draggable=false; videoPreview.draggable=false;

let dragging=false,dragPointer=null,dragOriginX=0,dragOriginY=0,startPanX=0,startPanY=0;
function startPanDrag(e){
  if(isUnframedMode()||fitInput.value==='contain'||e.button!==0)return;
  if(panPad.contains(e.target)) return;
  e.preventDefault();
  dragging=true; dragPointer=e.pointerId; dragOriginX=e.clientX; dragOriginY=e.clientY; startPanX=state.panX; startPanY=state.panY;
  stage.classList.add('dragging');
  stage.setPointerCapture?.(e.pointerId);
}
function movePanDrag(e){
  if(!dragging||e.pointerId!==dragPointer)return;
  e.preventDefault();
  const layout=previewLayout();
  const dx=e.clientX-dragOriginX, dy=e.clientY-dragOriginY;
  state.panX=layout.overflowX<.5?0:clamp(startPanX-2*dx/layout.overflowX,-1,1);
  state.panY=layout.overflowY<.5?0:clamp(startPanY-2*dy/layout.overflowY,-1,1);
  state.transformDirty=true; applyFraming();
}
function endPanDrag(e){
  if(!dragging)return;
  if(e&&dragPointer!==null&&e.pointerId!==undefined&&e.pointerId!==dragPointer)return;
  dragging=false; dragPointer=null; stage.classList.remove('dragging');
}
stage.addEventListener('pointerdown',startPanDrag);
stage.addEventListener('pointermove',movePanDrag,{passive:false});
stage.addEventListener('pointerup',endPanDrag);
stage.addEventListener('pointercancel',endPanDrag);

let padDragging=false,padPointer=null;
function updatePanFromPad(e){
  const layout=previewLayout();
  const r=panPad.getBoundingClientRect();
  const margin=Math.min(r.width,r.height)*0.12;
  const usableX=Math.max(1,r.width-2*margin), usableY=Math.max(1,r.height-2*margin);
  const fx=clamp((e.clientX-r.left-margin)/usableX,0,1);
  const fy=clamp((e.clientY-r.top-margin)/usableY,0,1);
  // Invert so dragging the control right/down moves the image right/down.
  state.panX=layout.overflowX<.5?0:1-2*fx;
  state.panY=layout.overflowY<.5?0:1-2*fy;
  state.transformDirty=true; applyFraming();
}
function startPadDrag(e){
  if(isUnframedMode()||fitInput.value==='contain'||e.button!==0)return;
  e.preventDefault(); e.stopPropagation();
  padDragging=true; padPointer=e.pointerId; panPad.classList.add('dragging');
  panPad.setPointerCapture?.(e.pointerId);
  updatePanFromPad(e);
}
function movePadDrag(e){
  if(!padDragging||e.pointerId!==padPointer)return;
  e.preventDefault(); e.stopPropagation(); updatePanFromPad(e);
}
function endPadDrag(e){
  if(!padDragging)return;
  if(e&&e.pointerId!==undefined&&e.pointerId!==padPointer)return;
  padDragging=false; padPointer=null; panPad.classList.remove('dragging');
}
panPad.addEventListener('pointerdown',startPadDrag);
panPad.addEventListener('pointermove',movePadDrag,{passive:false});
panPad.addEventListener('pointerup',endPadDrag);
panPad.addEventListener('pointercancel',endPadDrag);
panKnob.addEventListener('click',e=>e.preventDefault());

stage.addEventListener('wheel',e=>{if(isUnframedMode()||fitInput.value==='contain')return;e.preventDefault();const z=clamp(currentZoom()+(e.deltaY<0?.06:-.06),1,3);zoomInput.value=z.toFixed(2);zoomValue.textContent=`${z.toFixed(2)}×`;state.transformDirty=true;applyFraming();},{passive:false});

let seamPreviewActive=false, seamPhase='tail', previewClock=null, loopBlendActive=false;
function loopBlendSeconds(s,e){
  if(!smoothLoopInput.checked||!isVideo())return 0;
  const rate=Math.min(50,Math.max(1,Number(fpsInput.value||state.fps||24)));
  const seconds=clamp(Number(loopBlendInput.value)||.25,.05,1);
  return Math.max(1,Math.round(seconds*rate))/rate;
}
function hideLoopBlend(){
  loopBlendActive=false; loopHeadPreview.pause(); loopHeadPreview.classList.add('hidden');
}
function updateLoopBlend(s,e){
  const d=loopBlendSeconds(s,e), t=videoPreview.currentTime;
  if(!d||d*2>=e-s||t<e-d){if(!videoPreview.seeking)hideLoopBlend();return;}
  if(!loopBlendActive){
    loopBlendActive=true; loopHeadPreview.currentTime=s+Math.max(0,t-(e-d));
    loopHeadPreview.style.opacity='0'; loopHeadPreview.classList.remove('hidden');
    loopHeadPreview.play().catch(()=>{});
  }
  loopHeadPreview.style.opacity=String(clamp((t-(e-d))/d,0,1));
}
[smoothLoopInput,loopBlendInput].forEach(el=>el.addEventListener('change',()=>{
  stopSeamPreview(); hideLoopBlend();
}));
videoPreview.addEventListener('seeked',()=>{
  const s=Number(startInput.value||0), e=Number(endInput.value||state.duration);
  if(videoPreview.currentTime<e-loopBlendSeconds(s,e))hideLoopBlend();
});
function seamWindow(s,e){ return Math.max(.08,loopBlendSeconds(s,e)+.08,Math.min(.65,(e-s)*.45)); }
function setSeamPreview(active){
  seamPreviewActive=active;
  seamPreviewButton.classList.toggle('active',active);
  seamPreviewButton.setAttribute('aria-pressed',active?'true':'false');
  seamPreviewButton.textContent=active?'Stop Seam':'Preview Seam';
}
function stopSeamPreview(pause=true){
  setSeamPreview(false);
  if(pause&&isVideo()){videoPreview.pause();hideLoopBlend();}
}
function startSeamPreview(){
  if(!isVideo())return;
  const {s,e}=sanitizeClip(), w=seamWindow(s,e);
  if(loopBlendSeconds(s,e)*2>=e-s){loopInfo.textContent="Shorten the transition: it must be less than half the clip.";return;}
  seamPhase='tail'; setSeamPreview(true); videoPreview.currentTime=Math.max(s,e-w);
  updateSeek(); videoPreview.play().catch(()=>{});
}
function advanceSeamPreview(s,e){
  if(!seamPreviewActive||videoPreview.seeking)return;
  const w=seamWindow(s,e), t=Number(videoPreview.currentTime||0);
  if(seamPhase==='tail'&&t>=e-.02){
    seamPhase='head'; videoPreview.currentTime=s+loopBlendSeconds(s,e); updateSeek();
  } else if(seamPhase==='head'&&t>=Math.min(e,s+loopBlendSeconds(s,e)+w)-.02){
    seamPhase='tail'; videoPreview.currentTime=Math.max(s,e-w); updateSeek();
  }
}

function sanitizeClip(changed){
  const duration=Math.max(0,Number(state.duration)||0), gap=Math.min(.1,duration);
  let s=Number(startInput.value), e=Number(endInput.value);
  s=clamp(Number.isFinite(s)?s:0,0,duration);
  e=clamp(Number.isFinite(e)?e:duration,0,duration);
  if(e<s+gap){
    if(changed==='start')s=Math.max(0,e-gap);
    else {e=Math.min(duration,s+gap);s=Math.min(s,Math.max(0,e-gap));}
  }
  // Keep exported values identical to the hundredth-second editor selection.
  s=Math.floor((s+1e-9)*100)/100; e=Math.floor((e+1e-9)*100)/100;
  startInput.value=s.toFixed(2); endInput.value=e.toFixed(2); syncTrim(); return {s,e};
}
function syncTrim(){
  const duration=state.duration||0, s=Number(startInput.value)||0, e=Number(endInput.value)||0;
  trimStart.max=trimEnd.max=String(duration); trimStart.value=String(s); trimEnd.value=String(e);
  trimStart.setAttribute('aria-valuetext',`${s.toFixed(2)} seconds`); trimEnd.setAttribute('aria-valuetext',`${e.toFixed(2)} seconds`);
  clipTimeline.style.setProperty('--clip-start',`${duration?s/duration*100:0}%`);
  clipTimeline.style.setProperty('--clip-end',`${duration?e/duration*100:100}%`);
  clipDuration.textContent=`Selected: ${Math.max(0,e-s).toFixed(2)}s`;
}
function editClipBoundary(boundary,value){
  if(!isVideo())return;
  stopSeamPreview(); (boundary==='start'?startInput:endInput).value=String(value);
  const {s,e}=sanitizeClip(boundary);
  videoPreview.currentTime=boundary==='start'?s:Math.max(s,e-.001); updateSeek();
}
startInput.addEventListener('change',()=>editClipBoundary('start',startInput.value));
endInput.addEventListener('change',()=>editClipBoundary('end',endInput.value));
trimStart.addEventListener('input',()=>editClipBoundary('start',trimStart.value));
trimEnd.addEventListener('input',()=>editClipBoundary('end',trimEnd.value));
function updateSeek(){if(!isVideo())return;const t=clamp(Number(videoPreview.currentTime||0),0,state.duration||0);seekInput.value=String(t);seekTime.textContent=`${t.toFixed(2)} / ${state.duration.toFixed(2)}s`;}
seekInput.addEventListener('input',()=>{if(!isVideo())return;stopSeamPreview();videoPreview.currentTime=clamp(Number(seekInput.value||0),0,state.duration||0);updateSeek();});
videoPreview.addEventListener('loadedmetadata',updateSeek);
function stopPreviewClock(){
  if(previewClock!==null) cancelAnimationFrame(previewClock);
  previewClock=null;
}
function tickPreviewClock(){
  previewClock=null;
  if(!isVideo()||videoPreview.paused)return;
  const s=Number(startInput.value||0), e=Number(endInput.value||state.duration);
  if(!videoPreview.seeking){
    updateLoopBlend(s,e);
    if(seamPreviewActive) advanceSeamPreview(s,e);
    else if(videoPreview.currentTime>=e-.02) videoPreview.currentTime=s+loopBlendSeconds(s,e);
  }
  updateSeek();
  if(previewClock===null&&!videoPreview.paused) previewClock=requestAnimationFrame(tickPreviewClock);
}
videoPreview.addEventListener('playing',()=>{stopPreviewClock();previewClock=requestAnimationFrame(tickPreviewClock);});
videoPreview.addEventListener('pause',stopPreviewClock);
videoPreview.addEventListener('emptied',stopPreviewClock);
videoPreview.addEventListener('timeupdate',updateSeek);
videoPreview.addEventListener('ended',()=>{
  if(!isVideo())return;
  const {s,e}=sanitizeClip();
  if(seamPreviewActive) seamPhase='head';
  videoPreview.currentTime=s+loopBlendSeconds(s,e); updateSeek(); videoPreview.play().catch(()=>{});
});
playPauseButton.addEventListener('click',()=>{
  if(!isVideo()) return;
  stopSeamPreview(false);
  const {s,e}=sanitizeClip();
  if(loopBlendSeconds(s,e)*2>=e-s){loopInfo.textContent="Shorten the transition: it must be less than half the clip.";return;}
  if(videoPreview.currentTime<s+loopBlendSeconds(s,e)||videoPreview.currentTime>=e) videoPreview.currentTime=s+loopBlendSeconds(s,e);
  if(videoPreview.paused) videoPreview.play().catch(()=>{}); else {videoPreview.pause();hideLoopBlend();}
});
seamPreviewButton.addEventListener('click',()=>{if(seamPreviewActive)stopSeamPreview();else startSeamPreview();});
function applyLoopCandidate(candidate, button){
  stopSeamPreview();
  const ls=Number(candidate.start), le=Number(candidate.end);
  startInput.value=ls.toFixed(2); endInput.value=le.toFixed(2); videoPreview.currentTime=ls; updateSeek();
  syncTrim();
  loopInfo.querySelectorAll('.loop-chip').forEach(el=>el.classList.toggle('active',el===button));
}
function renderLoopCandidates(data){
  const candidates=Array.isArray(data.candidates)&&data.candidates.length?data.candidates:[data];
  loopInfo.replaceChildren();
  const summary=document.createElement('span'); summary.className='loop-summary';
  summary.textContent=data.match_found===false?'No repeating-motion match found. Adjust the trim or try Smooth loop transition.':candidates.length===1?'Best distinct loop found.':'Best distinct loops found — click one to apply, then use Preview Seam.';
  const row=document.createElement('div'); row.className='loop-results';
  candidates.forEach((candidate,index)=>{
    const button=document.createElement('button'); button.type='button'; button.className='secondary compact loop-chip';
    const ls=Number(candidate.start), le=Number(candidate.end);
    button.textContent=`${data.match_found===false?'Selected range':index===0?'Best':`Alt ${index}`} · ${ls.toFixed(2)}–${le.toFixed(2)}s · ${(le-ls).toFixed(2)}s`;
    button.title=data.match_found===false?'No repeating-motion match found; this is the selected range.':`Seam score ${Number(candidate.difference).toFixed(1)} — lower is better`;
    button.addEventListener('click',()=>applyLoopCandidate(candidate,button)); row.append(button);
  });
  loopInfo.append(summary,row);
  applyLoopCandidate(candidates[0],row.firstElementChild);
}
bestLoopButton.addEventListener('click',async()=>{
  if(!isVideo()||!state.ready)return; const {s,e}=sanitizeClip(), file=state.file, generation=state.generation;
  const current=()=>generation===state.generation&&Number(startInput.value)===s&&Number(endInput.value)===e;
  let applied=false;
  bestLoopButton.disabled=true; loopInfo.textContent='Searching the selected range for useful repeating motion…';
  try{const res=await postFile('/api/best-loop',{start:s,end:e},file);const data=await res.json();if(!current())return;if(!res.ok)throw new Error(data.error||'Loop analysis failed.');renderLoopCandidates(data);applied=true;}
  catch(err){if(current())loopInfo.textContent=err.message;} finally{if(generation===state.generation){bestLoopButton.disabled=false;if(!applied&&!current())loopInfo.textContent='Selection changed; search again for this range.';}}
});

processButton.addEventListener('click',async()=>{
  if(!state.file||!state.ready||state.exporting)return;
  if(!heightInput.checkValidity()){heightInput.reportValidity();return;}
  const file=state.file, mode=state.mode;
  const label=`${file.name} · ${$('#previewTitle').textContent.split(' preview')[0]}`;
  state.exporting=true; processButton.disabled=true; resultEl.classList.add('hidden');
  const params={mode:state.mode,tint_color:tintColor.value,tint_strength:tintStrength.value,delivery:$('#zipOutput').checked?'zip':'folder'};
  if(usesLegacyGif()){params.engine='legacy';}
  else {
    params.engine=isImage()?'image':'media'; params.height=['artwork','workshop','single'].includes(state.mode)?frameHeight():0; params.fit=fitInput.value; params.zoom=currentZoom(); params.panx=state.panX.toFixed(5); params.pany=state.panY.toFixed(5);
    if(isVideo()){const {s,e}=sanitizeClip();params.start=s;params.end=e;params.fps=Math.min(50,Math.max(1,Number(fpsInput.value||state.fps||24)));params.adaptive=adaptiveFpsInput.checked?'1':'0';params.loop_blend=loopBlendSeconds(s,e);}
  }
  const runMessage=params.engine==='legacy'?'Optimizing GIF…':params.engine==='image'?'Processing image…':isGif()?'Framing and optimizing GIF…':'Encoding video…';
  exportStatusEl.textContent=`${label} · ${runMessage}`;
  try{
    const res=await postFile('/api/process',params,file); if(!res.ok){let msg=`Processing failed (${res.status}).`;try{msg=(await res.json()).error||msg;}catch{}throw new Error(msg);}
    let meta,completion;
    if(params.delivery==='folder'){
      const saved=await res.json();meta=saved.meta;
      completion=`Saved to ${saved.folder}${saved.folder_opened?'':' (open this folder manually).'}`;
    }else{
      const blob=await res.blob(); const metaHeader=res.headers.get('X-Crop-Meta'); meta=metaHeader?JSON.parse(decodeURIComponent(metaHeader)):null;
      const disposition=res.headers.get('Content-Disposition')||''; const downloadName=disposition.match(/filename="([^"]+)"/i)?.[1]||`${file.name.replace(/\.[^.]+$/,'')}_${mode}.zip`;
      const link=document.createElement('a');link.href=URL.createObjectURL(blob);link.download=downloadName;document.body.appendChild(link);link.click();link.remove();setTimeout(()=>URL.revokeObjectURL(link.href),3000);
      completion='Done. ZIP downloaded.';
    }
    exportStatusEl.textContent=`${label} · ${completion}`;
    if(meta){const names=meta.output_names||meta.sizes.map((_,i)=>`${i+1}.gif`);const details=[meta.engine?`Engine: <strong>${meta.engine}</strong>`:'',meta.working_dimensions?`Size: <strong>${meta.working_dimensions[0]}×${meta.working_dimensions[1]}</strong>`:'',meta.fps?`FPS: <strong>${Number(meta.fps).toFixed(2)}</strong>${meta.fps_adjusted?` (optimizer requested ${Number(meta.requested_fps).toFixed(2)})`:''}${meta.fps_capped_for_gif?` (GIF-safe cap from ${Number(meta.user_requested_fps).toFixed(2)})`:''}`:'',meta.duration?`Clip: <strong>${Number(meta.duration).toFixed(2)}s</strong>`:'',meta.colors?`Palette: <strong>${meta.colors} colors</strong>`:'',meta.passes?`Passes: <strong>${meta.passes}</strong>`:''].filter(Boolean).join(' · ');resultEl.innerHTML=`<strong>${meta.quality_mode}</strong>${details?`<div class="result-details">${details}</div>`:''}<div class="result-grid">${meta.sizes.map((s,i)=>`<div class="result-pill">${names[i]}<br><strong>${formatBytes(s)}</strong></div>`).join('')}</div>`;resultEl.classList.remove('hidden');}
  }catch(err){exportStatusEl.textContent=`${label} · ${err.message}`;}
  finally{state.exporting=false;processButton.disabled=!state.ready;}
});

renderMode();

$('#updateLater').addEventListener('click',()=>{$('#updateNotice').hidden=true;});
if(location.protocol==='http:'||location.protocol==='https:'){
  fetch('/api/update',{signal:AbortSignal.timeout(5000)}).then(res=>res.ok?res.json():null).then(data=>{
    if(!data?.update)return;
    $('#updateText').textContent=`Version ${data.update.version} is available`;
    $('#updateLink').href=data.update.url;
    $('#updateNotice').hidden=false;
  }).catch(()=>{});
}

for(const id of ['tintPanel','extraOptions']) $('#'+id).addEventListener('toggle',()=>{
  applyFraming();
  if($('#'+id).open&&state.file) $('#previewEditor').scrollIntoView({block:'start'});
});
window.addEventListener('resize',applyFraming);
