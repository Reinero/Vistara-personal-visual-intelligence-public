/* Read-only browser geometry checks on a real, populated PVI desktop profile. */
const {chromium,expect}=require(require.resolve("@playwright/test",{paths:[require("node:path").resolve(__dirname,"../apps/web")]}));
const fs=require("node:fs"),path=require("node:path"),assert=require("node:assert/strict");
const {pack}=require("../apps/szuru-preview/pvi_people_orbits.js");
function geometry(points){
 const rep=points.find(p=>p.center);
 assert.ok(rep && Math.hypot(rep.x,rep.y)<1);
 for(const p of points.filter(p=>!p.center)){
   assert.ok(p.size<rep.size && Math.hypot(p.x,p.y)>0);
   for(const q of points.filter(q=>!q.center && q.d>p.d)){
     assert.ok(Math.hypot(p.x,p.y)<Math.hypot(q.x,q.y));
     assert.ok(p.size>q.size);
   }
 }
 for(let i=0;i<points.length;i++)for(const q of points.slice(i+1)){
   const p=points[i];assert.ok(Math.hypot(p.x-q.x,p.y-q.y)+1>=(p.size+q.size)/2);
 }
}
for(const distances of [[0],[0,0,0,0],[0,.02,.02,.05,.09],Array.from({length:80},(_,i)=>i/100)]){
 const items=distances.map((_,i)=>String(i)),plot=pack({items,rep:"0",distances});
 geometry(plot.points.map(p=>Object.assign({center:p.id==="0"},p)));
}
(async()=>{
 const root=process.argv[2],{url,token}=JSON.parse(fs.readFileSync(path.join(root,"data/runtime/session.json")));
 const browser=await chromium.launch();
 try{
 const p=await browser.newPage({viewport:{width:1440,height:880}});
 await p.goto(url+"/#token="+token);
 await p.getByRole("button",{name:"人物",exact:true}).click();
 const data=async mode=>(await p.request.get(url+"/api/pvi/people?mode="+mode)).json();
 const start=await data("standard"),wall=p.locator(".people-wall"),orbits=p.locator(".people-orbits");
 const visible=()=>wall.locator("button:visible").evaluateAll(a=>a.map(b=>b.dataset.face));
 await expect(wall.locator("button:visible")).toHaveCount(start.faces.length);
 const all=await visible(),g=start.groups.find(g=>g.saved);
 await p.locator('[data-group="'+g.key+'"]').click();assert.deepEqual((await visible()).sort(),g.items.slice().sort());
 await p.getByRole("button",{name:"人脸视图",exact:true}).click();assert.deepEqual(await visible(),all);
 const level=p.getByLabel("聚类粒度");
 const last=Number(await level.getAttribute("max"));
 await level.evaluate((e,n)=>{for(const v of [1,2,n]){e.value=v;e.dispatchEvent(new Event("input",{bubbles:true}));}},last);
 await expect(orbits).toHaveAttribute("data-mode","step-"+last);
 const current=await data("step-"+last);
 const tiles=await orbits.locator(".people-cluster").evaluateAll(cards=>cards.map(card=>{
    const box=card.querySelector(".orbit-plane").getBoundingClientRect();
    return Array.from(card.querySelectorAll(".orbit-face"),b=>{
      const r=b.getBoundingClientRect();return {id:b.dataset.face,d:Number(b.dataset.distance),center:b.classList.contains("is-center"),
        size:r.width,x:r.left+r.width/2-box.left-box.width/2,y:r.top+r.height/2-box.top-box.height/2};
    });
 }));
 assert.equal(tiles.length,current.groups.length);
 tiles.forEach((points,i)=>{
   const group=current.groups[i];
   assert.equal(points.find(p=>p.center).id,group.rep);
   assert.deepEqual(points.map(p=>p.id).sort(),group.items.slice().sort());
   for(const node of points)assert.equal(node.d,group.distances[group.items.indexOf(node.id)]);
   geometry(points);
 });
 assert.deepEqual(tiles.flat().map(n=>n.id).sort(),all.slice().sort());
 await p.screenshot({path:path.join(root,"people-clusters.png")});
 await p.locator('[data-group="'+g.key+'"]').click();await expect(orbits).toBeHidden();
 assert.equal(await p.locator(".people-originals a").count(),new Set(start.faces.filter(f=>g.items.includes(f.id)).map(f=>f.asset)).size);
 await p.locator('[data-group="'+g.key+'"]').click();await expect(orbits).toBeVisible();
 await p.getByRole("button",{name:"切换平铺与聚类分布"}).click();assert.deepEqual(await visible(),all);
 await p.getByLabel("聚类算法").selectOption("hdb");await expect(orbits).toHaveAttribute("data-mode","hdb");
 await expect(level).toBeHidden();
 await p.getByLabel("聚类算法").selectOption("tree");
 await expect(orbits).toHaveAttribute("data-mode","step-"+last);
 await expect(level).toHaveValue(String(last));
 for(const label of ["细","标准","粗"])await expect(p.getByRole("button",{name:label,exact:true})).toHaveCount(0);
 assert.equal((await data("hdb")).version,start.version);
 console.log(JSON.stringify({faces:all.length,clusters:tiles.map(x=>x.length),revision:start.version,filters:true,geometry:true}));
 }finally{await browser.close()}
})().catch(e=>{console.error(e.message);process.exitCode=1});
