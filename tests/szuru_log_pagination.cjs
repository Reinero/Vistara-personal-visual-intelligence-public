const fs=require('node:fs'), path=require('node:path'),assert=require('node:assert/strict');
const {chromium,expect}=require(require.resolve('@playwright/test',{paths:[path.resolve(__dirname,'../apps/web')]}));
(async()=>{
 const {url,root}=JSON.parse(fs.readFileSync(0,'utf8'));
 const browser=await chromium.launch({channel:'msedge'});
 try{
 const page=await browser.newPage({acceptDownloads:true});
 let max=100;
 let errorDelay=0;
 await page.route('**/api/pvi/workstation',async route=>{
    const request=route.request().postDataJSON();
    if(request.action!=='system_logs')return route.continue();
    const params=request.query||{};
    let top=params.before?Number(params.before)-1:max;
    const matches=[];
    while(top>=1 && matches.length<(params.limit||40)){
       const n=top--;
       const level=n===max?'ERROR':'INFO';
       if(params.level && params.level!=='all'&&params.level!==level)continue;
       matches.push({key:'fixture-'+n,id:String(n),title:'Test event '+n,module:'library',at:'2026-12-01T03:00:00Z',level,action:'worker.state',errors:[]});
    }
    if(params.level==='ERROR'&&errorDelay)await new Promise(r=>setTimeout(r,errorDelay));
    return route.fulfill({json:{items:matches,next:params.level==='ERROR'?null:top>0?String(top+1):null}});
 });
 await page.goto(url);
 await page.getByRole('link',{name:'日志',exact:true}).click();
 const list=page.locator('.pvi-system-log-list');
 await expect(list.locator('li')).toHaveCount(40);
 await page.getByRole('button',{name:'加载更早的日志'}).click();
 await expect(list.locator('li')).toHaveCount(80);
 max=105;
 await expect(list.getByText('Test event 105',{exact:true})).toBeVisible({timeout:10000});
 await expect(list.locator('li')).toHaveCount(85);
 max=160;
 await expect(list.getByText('Test event 160',{exact:true})).toBeVisible({timeout:10000});
 const older=page.getByRole('button',{name:'加载更早的日志'});
 for(let start=40;start<max;start+=40){
    await older.click();
    await expect(list.locator('li')).toHaveCount(start+40);
 }
 await expect(page.getByRole('button',{name:'加载更早的日志'})).toBeHidden();
 async function exported(file){
    const d=page.waitForEvent('download');
    await page.getByRole('button',{name:/导出当前筛选中已加载/}).click();
    const download=await d;
    const target=path.join(root,file);
    await download.saveAs(target);
    return JSON.parse(fs.readFileSync(target,'utf8'));
 }
 const final=await exported('burst.json');
 const missing=Array.from({length:max},(_,i)=>i+1).filter(i=>!final.some(row=>Number(row.id)===i));
 assert.equal(final.length,max);
 assert.deepEqual(missing,[]);
 assert.deepEqual(final.map(item=>Number(item.id)),Array.from({length:max},(_,i)=>max-i));
 errorDelay=1500;
 await page.getByRole('group',{name:'日志等级筛选'}).getByRole('button',{name:'错误',exact:true}).click();
 const exportButton=page.getByRole('button',{name:/导出当前筛选中已加载/});
 await expect(exportButton).toBeDisabled();
 await expect(list.locator('li')).toHaveCount(1);
 const filtered=await exported('switch-filter.json');
 assert.deepEqual(filtered.map(row=>[row.id,row.level]),[['160','ERROR']]);
 console.log('160 ordered log records with no gaps; export requires the current filter.');
 }finally{await browser.close();}
})().catch(error=>{console.error(error);process.exitCode=1;});
