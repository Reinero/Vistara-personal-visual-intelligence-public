/* Run on an isolated desktop fixture containing published weapon and multiple album directories. */
const {chromium,expect}=require(require.resolve("@playwright/test",{paths:[require("node:path").resolve(__dirname,"../apps/web")]}));
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
(async()=>{
 const root=process.argv[2],{url,token}=JSON.parse(fs.readFileSync(path.join(root,"data/runtime/session.json")));
 const browser=await chromium.launch();
 try{
 const p=await browser.newPage({viewport:{width:1280,height:800}});p.setDefaultTimeout(20000);
 p.on("pageerror",e=>console.error("client",e.message));
 await p.goto(url+"/#token="+token);await p.getByRole("button",{name:"标签",exact:true}).click();
 const panel=p.locator(".pvi-tag-panel");
 const search=async value=>{
   await panel.getByRole("textbox").fill(value);
   await panel.getByRole("button",{name:"查找",exact:true}).click();
   await panel.locator('[data-raw-tag="weapon"]').waitFor();
 };
 const ids=async(q,source)=>{
   let all=[],snapshot="";
   for(;;){
     const res=await p.request.get(url+"/api/posts",{params:{query:q,source,offset:all.length,snapshot}});
     const page=await res.json();assert.equal(res.status(),200,JSON.stringify(page));
     snapshot=page.snapshot;all.push(...page.results.map(r=>r.id));
     if(all.length>=page.total)return all;
   }
 };
 const gold=await ids("weapon","any");assert.ok(gold.length);
 await search("weapon");
 const word=panel.locator('[data-raw-tag="weapon"]'),edit=p.locator(".candidate-popover");
 async function openEditor(){
   await word.click({button:"right"});await edit.locator("select option").first().waitFor({state:"attached"});
   if(await edit.locator("select").isVisible())await edit.locator("select").selectOption({label:"wd"});
   await edit.getByRole("button",{name:"添加候选词"}).waitFor();
 }
 await openEditor();
 const values=()=>edit.getByRole("textbox").evaluateAll(ns=>ns.map(n=>n.value));
 const original=await values();assert.ok(!original.includes("武器"),"Use a fresh isolated fixture");
 await p.mouse.click(2,2);
 const state={tab:"tags",terms:JSON.stringify([{value:"武器",field:"tag",group:"include"}])};
 await p.goto(url+"/?"+new URLSearchParams({state:JSON.stringify(state)}));
 await expect(p.locator(".pvi-library-status")).toContainText("没有登记标签",{timeout:30000});
 await search("weapon");await openEditor();
 const save=()=>p.waitForResponse(r=>r.url().endsWith("/workstation")&&r.request().postDataJSON().action==="save_candidates");
 await edit.getByRole("button",{name:"添加候选词"}).click();
 let done=save();await edit.getByRole("textbox").last().fill("武器");await done;await p.mouse.click(2,2);
 await expect(p.locator(".pvi-library-status")).toContainText(gold.length+" 张匹配",{timeout:30000});
 assert.deepEqual(await ids("武器","any"),gold);
 assert.deepEqual(await ids("武器","wd"),await ids("weapon","wd"));
 assert.equal((await p.request.get(url+"/api/posts",{params:{query:"武器",source:"pixai"}})).status(),422);
 await search("武器");await openEditor();
 let pos=(await values()).indexOf("武器");assert.ok(pos>=0);
 done=save();await edit.getByRole("textbox").nth(pos).fill("临时兵器");await done;await p.mouse.click(2,2);
 await expect(p.locator(".pvi-library-status")).toContainText("没有登记标签",{timeout:30000});
 assert.deepEqual(await ids("临时兵器","any"),gold);
 await search("临时兵器");await openEditor();pos=(await values()).indexOf("临时兵器");
 done=save();await edit.getByRole("button",{name:"删除候选词"}).nth(pos).click();await done;await p.mouse.click(2,2);
 const removed=await p.request.get(url+"/api/posts",{params:{query:"临时兵器",source:"any"}});assert.equal(removed.status(),422);
 for(const tab of ["人物","标签"]){
   await p.getByRole("button",{name:tab,exact:true}).click();
   const control=p.locator(".pvi-library-panel .pvi-album-scope"),box=control.locator(".album-picker");
   const trigger=control.getByRole("button",{name:"选择相册",exact:true});
   await trigger.click();await expect(box).toBeVisible();
   const parent=box.getByRole("button",{name:"展开 compact-scope",exact:true});
   await parent.click();await box.getByRole("button",{name:"展开 selected",exact:true}).click();
   const a=box.getByLabel("nested",{exact:true}),b=box.getByLabel("collection2",{exact:true});
   await a.check();await b.check();await expect(a).toBeChecked();await expect(b).toBeChecked();
   assert.equal(await a.evaluate(el=>getComputedStyle(el).opacity),"1");
   const before=await control.evaluate(el=>el.getBoundingClientRect().height);
   await p.screenshot({path:path.join(root,tab+"-album-popup.png")});
   await p.keyboard.press("Escape");await expect(box).toBeHidden();await expect(trigger).toContainText("已选 2 项");
   assert.equal(await control.evaluate(el=>el.getBoundingClientRect().height),before);
   await trigger.click();await expect(a).toBeChecked();await expect(b).toBeChecked();
   await p.mouse.click(800,12);await expect(box).toBeHidden();
   await control.getByRole("button",{name:"清空相册选择"}).click();
 }
 console.log(JSON.stringify({alias:"武器",sameOrderedAssets:gold.length,liveEdit:true,multiselect:["人物","标签"]}));
 }finally{await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1});
