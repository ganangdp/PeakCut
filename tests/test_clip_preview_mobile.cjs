/* Signed-in editor regression with synthetic media, no API writes.
 * PLAYWRIGHT_MODULE=playwright node tests/test_clip_preview_mobile.cjs web/index.html sample.webm
 */
const assert=require("node:assert/strict"), fs=require("node:fs");
const {chromium,devices}=require(process.env.PLAYWRIGHT_MODULE||"playwright");
const source=fs.readFileSync(process.argv[2],"utf8"), media=fs.readFileSync(process.argv[3]);
function extract(from,to){const a=source.indexOf(from),b=source.indexOf(to,a);assert(a>=0&&b>a);return source.slice(a,b)}
const css=[...source.matchAll(/<style>([\s\S]*?)<\/style>/g)].map(m=>m[1]).join("\n");
const code=[
'const $=(s,p=document)=>p.querySelector(s);',
'const D={},S={creators:[{id:"tc",name:"Test creator"}],accounts:[{id:"a",name:"Test YouTube",platform:"youtube"}],schAdd:null};',
'const c={id:"clip1",status:"done",version:1,start:0,end:4,file:"sample.webm",cover:"poster.png",title:"Test clip",description:"Synthetic preview.",hashtags:["gaming"]};',
'const jobOf=()=>({id:"job1",creator:"tc",clips:[c]});',
'const fmt=x=>String(Math.floor(x||0)); const esc=x=>String(x||""); const campOf=()=>null; const schMonth=()=>0; const postSoon=()=>false; const tplOf=()=>null; const tplChip=()=>"";',
'const ic=()=>""; const schPlat=()=>""; const cdCal=()=>{}; const schTp=()=>{}; const cdLabel=()=>{}; const put=(el,html)=>{if(el)el.innerHTML=html}; const clipWhere=()=>"";',
extract("function openClip(jid, cid)","// The clip as it will look"),
extract("const VP = ","function cdCal()"),
'document.querySelector("#entry").addEventListener("click",()=>openClip("job1","clip1"));',
'document.addEventListener("click",e=>{if(e.target.closest("[data-act=closedlg]")) $("#clipdlg").close()});'
].join("\n");
(async()=>{
 const browser=await chromium.launch({headless:true,executablePath:process.env.CHROMIUM_PATH,args:["--no-sandbox","--autoplay-policy=no-user-gesture-required"]});
 try{
  for(const [name,opts] of [
   ["390x844 touch",{...devices["Pixel 7"],viewport:{width:390,height:844}}],
   ["360x640 touch",{...devices["Pixel 7"],viewport:{width:360,height:640}}],
   ["720x390 touch",{...devices["Pixel 7"],viewport:{width:720,height:390}}],
   ["desktop",{viewport:{width:1280,height:800}}]]){
   const page=await browser.newPage(opts), failures=[]; page.on("pageerror",e=>failures.push(e.message));
   await page.route("https://peakcut-test.invalid/**",route=>{
    const url=new URL(route.request().url());
    if(url.pathname.endsWith("sample.webm"))return route.fulfill({contentType:"video/webm",body:media});
    if(url.pathname!=="/")return route.fulfill({status:404,body:""});
    return route.fulfill({contentType:"text/html",body:'<!doctype html><meta name="viewport" content="width=device-width,initial-scale=1"><style>'+css+'</style><button id="entry">Open clip</button><dialog id="clipdlg"></dialog><script>'+code+'<\/script>'});
   });
   await page.goto("https://peakcut-test.invalid/");await page.locator("#entry").click();
   await page.waitForFunction(()=>document.querySelector("video")?.currentTime>.15,null,{timeout:10000});
   const m=await page.evaluate(()=>{
    const v=document.querySelector("video"),p=v.getBoundingClientRect(),d=document.querySelector("dialog").getBoundingClientRect();
    return [p.width,p.height,p.top,p.bottom,d.width,innerWidth,innerHeight,v.videoWidth,v.videoHeight,getComputedStyle(document.querySelector(".vp-bar")).opacity];
   });
   console.log(name,m);
   assert(m[0]>=140&&m[1]>=220,name+": playing video has collapsed CSS box "+m[0]+"x"+m[1]);
   assert(m[2]>=0&&m[2]<m[6]-150&&m[4]<=m[5],name+": video outside viewport");
   assert(m[7]===180&&m[8]===320,"decoded video dimensions absent");
   if(opts.hasTouch)assert(+m[9]>=.95,"touch controls hidden");
   await page.locator(".vp-pp").click();
   assert(await page.locator("video").evaluate(v=>v.paused),"pause failed");
   await page.locator(".vp-big").click();
   assert(!await page.locator("video").evaluate(v=>v.paused),"play failed");
   await page.locator("[data-tx=title]").fill("Metadata still editable");
   assert.equal(await page.locator("[data-tx=title]").inputValue(),"Metadata still editable");
   await page.locator("[data-act=closedlg]").click();
   assert.equal(await page.locator("dialog").evaluate(d=>d.open),false);
   assert.deepEqual(failures,[]);await page.close();
  }
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
