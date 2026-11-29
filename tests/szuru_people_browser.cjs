/* Run against a disposable desktop profile with the 16-file integration fixture. */
const {chromium,expect}=require(require.resolve("@playwright/test",{paths:[require("node:path").resolve(__dirname,"../apps/web")]}));
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const root=process.argv[2],{url,token}=JSON.parse(fs.readFileSync(path.join(root,"data/runtime/session.json")));
 const b=await chromium.launch();
 try{
 const p=await b.newPage({viewport:{width:1200,height:640}});
 p.setDefaultTimeout(18000);
 p.on("pageerror",e=>console.error("Client:",e.message));
 await p.goto(url+"/#token="+token);
 await p.getByRole("button",{name:"人物",exact:true}).click();
 const data=async()=> (await p.request.get(url+"/api/pvi/people")).json();
 async function importFiles(last){
   await p.getByRole("button",{name:"新图入组",exact:true}).click();
   const boxes=p.locator(".people-files label");
   await expect(boxes).toHaveCount(16);
   for(const label of await boxes.all()){
     if((await label.innerText()).includes("I0014")===last)await label.locator("input").check();
   }
   await p.getByRole("button",{name:"预检所选原图",exact:true}).click();
   const submit=p.getByRole("button",{name:"确认加入并扫描",exact:true});
   await expect(submit).toBeVisible({timeout:120000});
   const old=(await data()).job;
   await submit.click();
   for(let i=0;i<480;i++){
     const st=await data();
     if(st.job&&(!old||st.job.id!==old.id)){
       if(st.job.state==="SUCCEEDED")return st;
       if(["FAILED","PARTIAL","CANCELLED"].includes(st.job.state))throw Error(JSON.stringify(st.job));
     }
     if(st.ingest&&["FAILED","PARTIAL","CANCELLED"].includes(st.ingest.state))throw Error(JSON.stringify(st.ingest));
     await p.waitForTimeout(500);
   }
   throw Error("Import timeout");
 }
 let state=await importFiles(false);
 const wall=p.locator(".people-wall");
 await expect(wall.locator("button")).toHaveCount(state.faces.length);
 assert.ok(state.faces.length>10);
 await p.getByRole("button",{name:"人脸视图",exact:true}).click();
 const audit=async()=>wall.evaluate(e=>({order:Array.from(e.children,n=>n.dataset.face),top:e.scrollTop}));
 await wall.evaluate(e=>{e.style.height="140px";e.style.flex="none";e.scrollTop=100;e.firstChild.dataset.probe="same";});
 const initial=await audit();
 assert.ok(initial.top>0);
 const multi=state.groups.find(g=>g.items.length>1)||state.groups[0];
 await p.locator('[data-group="'+multi.key+'"]').click();
 assert.equal(await wall.locator("button").first().getAttribute("data-probe"),"same");
 assert.deepEqual((await audit()).order,initial.order);
 assert.deepEqual((await wall.locator("button:visible").evaluateAll(n=>n.map(x=>x.dataset.face))).sort(),multi.items.slice().sort());
 await p.locator('[data-group="'+multi.key+'"]').click();
 assert.deepEqual((await wall.locator("button:visible").evaluateAll(n=>n.map(x=>x.dataset.face))),initial.order);
 await p.locator('[data-group="'+multi.key+'"]').click();
 const byId=new Map(state.faces.map(f=>[f.id,f.asset]));
 assert.deepEqual((await p.locator(".people-originals a").evaluateAll(n=>n.map(x=>x.dataset.asset))).sort(),[...new Set(multi.items.map(i=>byId.get(i)))].sort());
 assert.ok(await p.locator(".people-originals img").first().evaluate(img=>getComputedStyle(img).objectFit==="contain"&&img.src.endsWith("/thumbnail")));
 await p.getByRole("button",{name:"命名并保存"}).click();
 await p.getByRole("textbox",{name:"组名"}).fill("演练保存组");
 await p.getByRole("button",{name:"保存",exact:true}).click();
 await expect(p.locator(".people-tree details").first().locator("button")).toHaveCount(1);
 const saved=(await data()).groups.find(g=>g.saved);
 await p.getByLabel("聚类算法").selectOption("hdb");
 await expect(p.getByLabel("聚类粒度")).toBeDisabled();await expect(p.locator(".people-orbits")).toBeVisible();
 await p.getByLabel("聚类算法").selectOption("tree");
 await p.getByLabel("聚类粒度").focus();await p.getByLabel("聚类粒度").press("Home");
 await p.locator('[data-group="'+saved.key+'"]').click();
 assert.deepEqual((await wall.locator("button:visible").evaluateAll(n=>n.map(x=>x.dataset.face))).sort(),saved.items.slice().sort());
 state=await importFiles(true);
 assert.ok(state.batch.length);
 await expect(wall.locator("button")).toHaveCount(state.faces.length,{timeout:15000});
 await p.getByRole("button",{name:"整理新人",exact:true}).click();
 await p.getByRole("button",{name:"比较 "+state.batch[0],exact:true}).click();
 await expect(p.getByRole("button",{name:"并入该组"})).toHaveCount(1);
 await p.getByRole("button",{name:"并入该组"}).click();
 await expect(p.locator(".people-dialog")).not.toBeVisible();
 const joined=(await data()).groups.find(g=>g.key===saved.key);
 assert.deepEqual(joined.items.slice().sort(),saved.items.concat(state.batch[0]).sort());
 await p.reload();await expect(wall.locator("button")).toHaveCount(state.faces.length);
 await p.getByRole("button",{name:"撤销",exact:true}).click();
 await expect.poll(async()=> (await data()).groups.find(g=>g.key===saved.key).items).toEqual(saved.items);
 const duplicate=await importFiles(true);
 assert.equal(duplicate.job.counts.scanned,0);
 assert.equal(duplicate.faces.length,state.faces.length);
 console.log(JSON.stringify({faces:state.faces.length,saved:saved.items.length,scroll:initial.top,oldFaces:initial.order.length,newPeople:state.batch.length,duplicate:duplicate.job.counts}));
 }finally{await b.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1});
