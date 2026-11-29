/* Run with the isolated 10,001-asset desktop profile online. */
const {chromium}=require(require.resolve("@playwright/test",{paths:[require("node:path").resolve(__dirname,"../apps/web")]}));
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const [root,phase,repeats="8"]=process.argv.slice(2);
 const {url,token}=JSON.parse(fs.readFileSync(path.join(root,"data/runtime/session.json")));
 const browser=await chromium.launch();
 try{
  const page=await browser.newPage(), samples=[];
  const state={tab:"tags",offset:966,terms:JSON.stringify([{field:"raw_tag",value:"test_shape",group:"include"}])};
  const home="/?"+new URLSearchParams({state:JSON.stringify(state)});
  const response=page.waitForResponse(r=>r.url().includes("/api/pvi/library-items"),{timeout:45000});
  await page.goto(url+home+"#token="+token);
  const first=await response;
  const data=await first.json();
  if(first.ok()){
    await page.locator(".pvi-library-tile").first().waitFor();
    assert.deepEqual(await page.locator(".pvi-library-tile").evaluateAll(ns=>ns.map(n=>n.dataset.assetId)),data.items.map(x=>x.id));
  }
  const endpoint=new URL(first.url()).pathname+new URL(first.url()).search;
  for(let i=0;i<Number(repeats);i++){
    const start=performance.now();
    const reply=await page.request.get(url+endpoint,{timeout:45000});
    const value=await reply.json();samples.push({ms:performance.now()-start,status:reply.status(),body:value});
  }
  const evidence={first:{status:first.status(),body:data},samples};
  const save=()=>fs.writeFileSync(path.join(root,"deep-"+phase+".json"),JSON.stringify(evidence,null,2));
  save();
  if(phase==="after"){
   const crypto=require("node:crypto"),headers={Authorization:"Bearer "+token};
   const truth=JSON.parse(fs.readFileSync(path.join(root,"cli-truth.json")));
   const fixture=JSON.parse(fs.readFileSync(path.join(root,"fixture.json")));
   const compare=page.getByRole("button",{name:"继续加载图片",exact:true});
   const ordered={};
   for(const source of ["any","wd","pixai","all"]){
    let snapshot="",ids=[];
    for(let offset=0;;offset+=42){
      const req=await page.request.get(url+"/api/posts",{params:{query:"test_shape",source,offset,snapshot}});
      const batch=await req.json();assert.equal(req.status(),200,JSON.stringify(batch));snapshot=batch.snapshot;
      ids.push(...batch.results.map(x=>x.id));if(ids.length>=batch.total)break;
    }
    const sha=crypto.createHash("sha256").update(ids.join("\n")).digest("hex");
    assert.deepEqual({count:ids.length,ordered_sha256:sha},truth[source+"/test_shape"]);
    assert.equal(new Set(ids).size,ids.length);ordered[source]={count:ids.length,sha};
   }
   assert.ok(await compare.isHidden());
   const filterTerms=[{field:"raw_tag",value:"test_shape",group:"include"},{field:"raw_tag",value:"blue_sky",group:"exclude"}];
   const filterState={...state,terms:JSON.stringify(filterTerms),offset:0};
   const sourceWd={selection:"FIXED_SOURCES",source_ids:[fixture.members[0].source_id],support:"ANY"};
   const rule={filter_query:'raw_tag:"test_shape" AND NOT raw_tag:"blue_sky"',query_schema_version:3,
               label_scope:"EFFECTIVE",prediction_scope:sourceWd,limit:42};
   const baseline=await page.request.post(url+"/api/browse/query",{headers,data:rule});
   assert.equal(baseline.status(),200);
   const firstFiltered=await baseline.json();
   const filtered=await (await page.request.get(url+"/api/pvi/library-items",{params:{state:JSON.stringify({...filterState,source:"wd"})}})).json();
   assert.deepEqual(filtered.items.map(a=>a.id),firstFiltered.items.map(a=>a.asset_id));
   assert.equal(filtered.total_count,firstFiltered.total_count);
   evidence.ordered=ordered;evidence.filtered={count:filtered.total_count};save();
   const scan=await page.request.post(url+"/api/libraries/scan",{headers:{...headers,"Idempotency-Key":crypto.randomUUID()},
      data:{library_id:fixture.scan_library,force_verify:true}});
   assert.equal(scan.status(),202);
   const {job_id}=await scan.json(), busy=[];
   for(let i=0;i<24;i++){
     const job=await (await page.request.get(url+"/api/jobs/"+job_id,{headers})).json();
     if(!["QUEUED","RUNNING"].includes(job.state))break;
     const start=performance.now();const home=await page.request.get(url+endpoint);const reply=await home.json();
     const core=await page.request.post(url+"/api/browse/query",{headers,data:{...rule,page_offset:966}});
     const body=await core.json();
     busy.push({job:job.state,ms:performance.now()-start,home:home.status(),core:core.status(),
        homeError:home.ok()?null:reply.description,coreError:body.error?.code||null});
   }
   evidence.busy=busy;save();
  }
  console.log(JSON.stringify({phase,statuses:samples.map(x=>x.status),ms:samples.map(x=>Math.round(x.ms))}));
 }finally{await browser.close()}
})().catch(e=>{console.error(e.message.replace(/#token=[^ ]+/g,""));process.exitCode=1});
