/* Isolated project: collection contains selected/nested (two real images) and inventory files. */
const {chromium,expect}=require(require.resolve("@playwright/test",{paths:[require("node:path").resolve(__dirname,"../apps/web")]}));
const path=require("node:path"),fs=require("node:fs"),assert=require("node:assert/strict");
(async()=>{
 const root=process.argv[2],name=process.argv[3],dir=path.join(root,name);
 const {url,token}=JSON.parse(fs.readFileSync(path.join(root,"data/runtime/session.json")));
 const browser=await chromium.launch();
 try{
 const p=await browser.newPage({viewport:{width:1320,height:800}});p.setDefaultTimeout(30000);
 p.on("pageerror",e=>console.log("client",e.message));
 const groups=async()=>(await (await p.request.get(url+"/api/pvi/libraries")).json()).items;
 const catalogue=async()=>(await (await p.request.get(url+"/api/pvi/people")).json());
 await p.goto(url+"/#token="+token);
 await p.getByRole("link",{name:"合集",exact:true}).click();
 const add=async()=>{
    await p.getByLabel("合集目录").fill(dir);
    await p.getByRole("button",{name:"添加合集",exact:true}).click();
    await p.getByRole("dialog",{name:"添加合集"}).getByRole("button",{name:"确认添加合集"}).click();
 };
 const remove=async()=>{
     await p.locator(".collection-row").filter({hasText:dir}).first().getByRole("button",{name:"移除",exact:true}).click();
     await p.getByRole("dialog",{name:"移除合集"}).getByRole("button",{name:"确认移除合集"}).click();
 };
 if((await groups()).some(l=>l.name===name)){
     await remove();
     await expect.poll(async()=>(await groups()).some(l=>l.name===name)).toBe(false);
 }
 await add();
 await expect(p.locator("#collection-progress progress")).toBeVisible();
 await p.getByRole("link",{name:"Vistara-pvi",exact:true}).click();
 await expect(p.locator("#collection-progress progress")).toBeVisible();
 await expect(p.locator("#collection-progress progress")).toHaveAttribute("max",/^[1-9]/);
 await expect(p.locator("#collection-progress")).toBeHidden({timeout:180000});
 const id=(await groups()).find(l=>l.name===name).id;
 await p.getByRole("link",{name:"合集",exact:true}).click();
 await remove();
 await expect.poll(async()=>(await groups()).some(l=>l.id===id)).toBe(false);
 assert.ok(fs.existsSync(path.join(dir,"selected/nested")));
 await add();await expect(p.getByRole("region",{name:"最近合集操作"})).toContainText("入库已完成",{timeout:180000});
 assert.notEqual((await groups()).find(l=>l.name===name).id,id);
 await p.getByRole("link",{name:"Vistara-pvi",exact:true}).click();await p.getByRole("button",{name:"人物",exact:true}).click();
 const pane=p.locator(".people-scan"),before=await catalogue();
 await expect(pane.locator(".album-picker")).toBeHidden();
 await pane.getByRole("button",{name:"选择相册",exact:true}).click();
 await pane.getByLabel("展开 "+name,{exact:true}).click();await pane.getByLabel("展开 selected",{exact:true}).click();
 await pane.getByLabel("nested",{exact:true}).check();
 await p.keyboard.press("Escape");
 await pane.getByRole("button",{name:"扫描人脸",exact:true}).click();
 await expect.poll(async()=>{const q=await catalogue();return q.job&&(!before.job||q.job.id!==before.job.id)&&q.job.state;},{timeout:180000}).toBe("SUCCEEDED");
 const after=await catalogue();assert.equal(after.job.counts.selected,2);
 assert.ok(after.job.counts.faces>0);
 await p.getByRole("button",{name:"标签",exact:true}).click();
 const panel=p.locator(".pvi-tag-panel"),row=panel.locator("[data-raw-tag]").first();
 await row.waitFor();assert.equal(await row.getByRole("button").count(),1);
 assert.match(await row.innerText(),/\([1-9][0-9]*\)/);assert.ok(!/普通|覆盖未知/.test(await row.innerText()));
 assert.ok((await row.locator("button").getAttribute("title")).length>0);
 assert.ok(await panel.locator(".pvi-panel-form").evaluate(e=>Boolean(e.previousElementSibling)));
 console.log(JSON.stringify({collectionReused:true,progress:true,faceScope:after.job.counts,compact:true}));
 }finally{await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1});
