const assert=require('node:assert/strict');
const fs=require('node:fs');
const path=require('node:path');
const vm=require('node:vm');
const code=fs.readFileSync(path.join(__dirname,'../runtime/web/app.js'),'utf8');
const frames=[],seeks=[];
const canvas={getContext:()=>({fillRect(){},drawImage(video){frames.push(video.currentTime);}})};
let released=0;
class Video {
  duration=30;videoWidth=1920;videoHeight=1080;
  set src(value){queueMicrotask(()=>this.onloadedmetadata?.());}
  set currentTime(value){this.time=value;seeks.push(value);queueMicrotask(()=>this.onseeked?.());}
  get currentTime(){return this.time;}
  removeAttribute(){released++;} load(){}
}
const context=vm.createContext({document:{createElement:()=>new Video()},$:()=>canvas,clipTimeline:{clientWidth:5000},
  state:{duration:30,generation:1},clamp:(v,a,b)=>Math.max(a,Math.min(b,v)),setTimeout,clearTimeout,Error});
vm.runInContext(code.slice(code.indexOf('let timelineVideo='),code.indexOf('async function postFile(')),context);
(async()=>{
  await context.buildTimeline('blob:local',1);
  assert.equal(frames.length,12,'Thumbnail work stays bounded on wide windows');
  assert.ok(frames[0]<.01);assert.ok(frames.at(-1)>29.9,'The overview covers the whole video');
  assert.ok(seeks.every((time,index)=>index===0||time>seeks[index-1]));
  assert.ok(released>0,'Release the extra decoder after building thumbnails');
  frames.length=0;
  await context.buildTimeline('blob:stale',0);
  assert.equal(frames.length,0,'An old video cannot paint over the current timeline');
  console.log('Timeline overview: full-duration sampling, twelve-frame cap, decoder cleanup, and stale-video guard passed');
})().catch(error=>{console.error(error);process.exitCode=1;});
