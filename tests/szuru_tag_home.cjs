/* Fresh isolated copy of the active two-model fixture, with collection/selected/nested. */
const {chromium,expect}=require(require.resolve("@playwright/test",{paths:[require("node:path").resolve(__dirname,"../apps/web")]}));
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const root=process.argv[2],collection=process.argv[3]||"collection",{url,token}=JSON.parse(fs.readFileSync(path.join(root,"data/runtime/session.json")));
 const both=process.argv[4]==="both",expected=Number(process.argv[5]||16);
 const browser=await chromium.launch();
 try{
 const p=await browser.newPage({viewport:{width:1440,height:900}});p.setDefaultTimeout(30000);
 p.on("pageerror",e=>console.log("client:",e.message));
 p.on("response",async r=>{if(r.url().endsWith("/workstation")&&r.status()>=400)console.log(r.request().postDataJSON().action,r.status(),(await r.json()).description);});
 await p.goto(url+"/#token="+token);
 await p.getByRole("link",{name:"合集",exact:true}).click();
 assert.equal(await p.getByRole("link",{name:"Tags",exact:true}).count(),0);
 const libs=await (await p.request.get(url+"/api/pvi/libraries")).json();
 if(!libs.items.some(l=>l.name===collection)){
   await p.getByLabel("合集目录").fill(path.join(root,collection));
   await p.getByRole("button",{name:"添加合集",exact:true}).click();
   await p.getByRole("dialog",{name:"添加合集"}).getByRole("button",{name:"确认添加合集"}).click();
   await expect(p.getByRole("region",{name:"最近合集操作"})).toContainText("入库已完成",{timeout:90000});
 }
 await p.getByRole("link",{name:"Vistara-pvi",exact:true}).click();
 await p.getByRole("button",{name:"标签",exact:true}).click();
 await p.locator(".tag-scan-scope").getByRole("button",{name:"选择相册",exact:true}).click();
 await p.getByRole("button",{name:"展开 "+collection,exact:true}).click();
 await p.getByRole("button",{name:"展开 selected",exact:true}).click();
 await p.getByLabel("nested",{exact:true}).check();
 await p.keyboard.press("Escape");
 await p.locator(".tag-scan-scope").getByRole("button",{name:"设置",exact:true}).click();
 const picks=p.locator(".tag-scan-scope input[type=checkbox]:visible");
 await expect(picks).toHaveCount(2);
 if(!both)for(const box of await picks.all()) if((await box.locator("..").innerText()).toLowerCase().includes("pixai"))await box.uncheck();
 const accepted=p.waitForResponse(r=>r.url().endsWith("/workstation")&&r.request().postDataJSON().action==="scan_request",{timeout:180000});
 await p.getByRole("button",{name:"扫描标签",exact:true}).click();
 const queued=await accepted,body=await queued.json();assert.equal(queued.status(),200,JSON.stringify(body));
 const receipt=body.requests[0]; assert.ok(receipt.job_id && receipt.preparation_id);
 let id;
 await expect.poll(async()=>{
   const prep=await (await p.request.post(url+"/api/pvi/workstation",{headers:{Origin:url},data:{action:"preparation",identity:receipt.preparation_id}})).json();
   id=prep.batch_id;return !!id;
 },{timeout:180000}).toBe(true);
 fs.writeFileSync(path.join(root,"tested-batch.txt"),id);
 await p.getByRole("button",{name:"暂停",exact:true}).first().click();
 await p.getByRole("button",{name:"继续",exact:true}).first().waitFor();
 const batch=async()=>(await p.request.post(url+"/api/pvi/workstation",{headers:{Origin:url},data:{action:"batch",identity:id}})).json();
 let row=await batch();assert.equal(row.scan_paused,true);
 for(let n=0;n<120&&!row.scan_held;n++){await p.waitForTimeout(500);row=await batch();}
 assert.ok(row.scan_held,"worker did not yield its lease at an image boundary");
 await p.screenshot({path:path.join(root,collection+"-paused.png")});
 const ledger=JSON.stringify(row.source_progress.map(m=>m.succeeded_pairs));
 await p.waitForTimeout(1500);assert.equal(JSON.stringify((await batch()).source_progress.map(m=>m.succeeded_pairs)),ledger);
 await p.reload();await p.getByRole("button",{name:"继续",exact:true}).first().click();
 for(let n=0;n<240;n++){row=await batch();if(["FAILED","PARTIAL","SUCCEEDED"].includes(row.tagging_state))break;await p.waitForTimeout(1000);}
 assert.equal(row.tagging_state,"SUCCEEDED",JSON.stringify([row.tagging_state,row.tag_error_code,row.source_progress]));
 assert.equal(row.source_progress.length,both?2:1);assert.ok(row.source_progress.every(m=>m.total_pairs===expected&&m.succeeded_pairs===expected));
 for(let n=0;n<240 && row.publication_state!=="CURRENT";n++){await p.waitForTimeout(500);row=await batch();}
 assert.equal(row.publication_state,"CURRENT");
 await p.getByRole("button",{name:"查看词表",exact:true}).click();
 await p.getByRole("textbox",{name:"搜索词表",exact:true}).fill("red_eyes");await p.getByRole("button",{name:"查找",exact:true}).last().click();
 const word=p.locator(".pvi-word-list button").filter({hasText:"red_eyes"}).first();await word.click({button:"right"});
 const editor=p.locator(".candidate-popover");
 await expect(editor.getByRole("button",{name:"添加候选词"})).toBeVisible();
 const firstName=collection+"候选",nextName=collection+"修改";
 const saved=()=>p.waitForResponse(r=>r.url().endsWith("/workstation")&&r.request().postDataJSON().action==="save_candidates");
 const fields=editor.getByRole("textbox",{name:"候选词",exact:true});
 const indexOf=async value=>(await fields.evaluateAll(xs=>xs.map(x=>x.value))).indexOf(value);
 await editor.getByRole("button",{name:"添加候选词"}).click();
 let saving=saved();await fields.last().fill(firstName);assert.equal((await saving).status(),200);
 saving=saved();await fields.nth(await indexOf(firstName)).fill(nextName);assert.equal((await saving).status(),200);
 await p.mouse.click(2,2);await expect(editor).toHaveCount(0);
 await word.click({button:"right"});await expect(editor.getByRole("button",{name:"添加候选词"})).toBeVisible();
 const at=await indexOf(nextName);assert.ok(at>=0);
 saving=saved();await editor.getByRole("button",{name:"删除候选词"}).nth(at).click();assert.equal((await saving).status(),200);
 await p.mouse.click(2,2);await word.click({button:"right"});await expect(editor.getByRole("button",{name:"添加候选词"})).toBeVisible();
 assert.equal(await indexOf(nextName),-1);
 assert.equal(await p.getByRole("button",{name:"发布扫描结果"}).count(),0);
 console.log(JSON.stringify({scope:"selected/nested",paused:true,resumed:true,sourceProgress:row.source_progress.map(m=>[m.succeeded_pairs,m.total_pairs]),candidates:true}));
 } finally {await browser.close();}
})().catch(e=>{console.error(e.message);process.exitCode=1});
