/* Formal-client observations. Output deliberately excludes session credentials. */
const {chromium}=require(require.resolve("@playwright/test",{paths:[require("node:path").resolve(__dirname,"../apps/web")]}));
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const [root,phase,repeats]=process.argv.slice(2), fixture=JSON.parse(fs.readFileSync(path.join(root,"fixture.json")));
 const session=JSON.parse(fs.readFileSync(path.join(root,"data/runtime/session.json")));
 const {url,token}=session, browser=await chromium.launch(), samples=[], browserRequests=[];
 const out=path.join(root,phase+".json");
 try{
 const page=await browser.newPage({viewport:{width:1280,height:800}});
 page.on("requestfinished",async req=>{
   const u=new URL(req.url());
   if(!u.pathname.startsWith("/api/pvi/"))return;
   const res=await req.response();
   const record={path:u.pathname,query:u.search,status:res.status(),ms:req.timing().responseEnd};
   browserRequests.push(record);
   if(res.status()>=400)record.body=await res.text().catch(()=>null);
 });
 async function sample(condition,name,work){
   const start=performance.now();let status=0,error;
   try{status=await work();}catch(e){error=e.message.replace(/#token=[^ ]+/g,"");}
   samples.push({condition,name,ms:performance.now()-start,status,error});
 }
 const hint=q=>"/api/pvi/tag-index?"+new URLSearchParams({source:"any",q});
 const cases={home:"/api/pvi/library-items",english:hint("test_shape"),chinese:hint("边界哨兵"),
   filters:"/api/posts?"+new URLSearchParams({query:"test_shape",terms:JSON.stringify([{field:"raw_tag",value:"test_shape",group:"include"},{field:"raw_tag",value:"blue_sky",group:"exclude"}])}),
   deep:"/api/posts?query=test_shape&offset=84"};
 await sample("cold","browser-home",async()=>{
   const response=page.waitForResponse(r=>r.url().includes("/api/pvi/library-items"),{timeout:30000});
   await page.goto(url+"/#token="+token);
   const first=await response;
   if(first.ok())await page.locator(".pvi-library-tile").first().waitFor({timeout:30000});
   return first.status();
 });
 async function request(endpoint){return page.request.get(url+endpoint,{timeout:30000});}
 for(const [name,end] of Object.entries(cases))await sample("cold",name,async()=> (await request(end)).status());
 await page.getByRole("button",{name:"标签",exact:true}).click();
 const search=page.locator(".pvi-lib-search input");
 await search.fill("边界哨兵");
 await page.waitForTimeout(650);
 await page.screenshot({path:path.join(root,phase+"-suggestion.png")});
 const suggestion=(await page.locator("#pvi-home-suggestions").innerText()).trim();
 async function many(condition,n){
   for(let i=0;i<n;i++)for(const [name,end] of Object.entries(cases))
     await sample(condition,name,async()=> (await request(end)).status());
 }
 const coldResult=await request(cases.chinese);
 const raw={status:coldResult.status(),body:await coldResult.json()};
 const direct=await page.request.get(url+"/api/browse/tag-index?"+new URLSearchParams({projection_id:fixture.projection,source:"any",q:"边界哨兵"}),{headers:{Authorization:"Bearer "+token}});
 const backend={status:direct.status(),body:await direct.json()};
 const checkpoint=()=>fs.writeFileSync(out,JSON.stringify({samples,browserRequests,suggestion,raw,backend}));
 checkpoint();
 for(let i=0;i<Number(repeats);i+=10){await many("idle",Math.min(10,Number(repeats)-i));checkpoint();}
 const queued=await page.request.post(url+"/api/libraries/scan",{headers:{Authorization:"Bearer "+token,"Idempotency-Key":require("node:crypto").randomUUID()},data:{library_id:fixture.scan_library,force_verify:true}});
 const job=await queued.json();assert.equal(queued.status(),202);
 for(let i=0;i<Number(repeats);i++){
   const r=await page.request.get(url+"/api/jobs/"+job.job_id,{headers:{Authorization:"Bearer "+token}});
   const status=await r.json();
   if(!["RUNNING","QUEUED"].includes(status.state))break;
   if(status.state==="RUNNING")await many("busy",1);else await page.waitForTimeout(50);
 }
 if(phase==="after"){
   const commonCount=Math.floor((fixture.visible+9)/10)+(fixture.visible%10===1?0:1);
   const last=Math.floor((commonCount-1)/42)*42;
   if(last!==84)await sample("idle-extra","last-page",async()=>(await request("/api/posts?query=test_shape&offset="+last)).status());
 }
 const scoped={};
 for(const source of ["any","wd","pixai","all"]){
   const r=await request("/api/pvi/tag-index?"+new URLSearchParams({q:"test_shape",source}));
   scoped[source]={status:r.status(),data:await r.json()};
   if(phase==="after"){
     const total=fixture.visible;
     const expected=Math.floor((total+9)/10)+((total%10!==1&&(source==="wd"||source==="any"||total%2))?1:0);
     assert.equal(scoped[source].data.items.find(x=>x.raw_tag==="test_shape").count,expected);
   }
 }
 if(phase==="after"&&fixture.visible===10001){
   const label=page.locator("#pvi-home-suggestions").getByText("blue_sky",{exact:true});
   await search.fill("");await search.fill("边界哨兵");await label.click();
   await page.locator(".pvi-lib-search button[type=submit]").click();
   const tile=page.locator(".pvi-library-tile");
   await tile.first().waitFor();
   assert.deepEqual(await tile.evaluateAll(nodes=>nodes.map(n=>n.dataset.assetId)),["00000000-0000-0000-0000-000000002711"]);
   await page.screenshot({path:path.join(root,"after-boundary-click.png")});
 }
 fs.writeFileSync(out,JSON.stringify({samples,browserRequests,suggestion,raw,backend,scoped}));
 console.log(phase,fixture.visible,raw.status,samples.length);
 }finally{await browser.close();}
})().catch(e=>{console.error(e.message);process.exitCode=1});
