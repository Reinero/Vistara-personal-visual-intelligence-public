"use strict";
const {element,button,select,get,homeUrl}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");
const nav=require("./models/top_navigation.js");
const wait=ms=>new Promise(resolve=>setTimeout(resolve,ms));
function safe(label,fn,status){
    const b=button(label,async()=>{
        b.disabled=true;
        try{await fn();}catch(e){status.textContent=e.message;}finally{b.disabled=false;}
    });
    return b;
}
function popup(title){
    const d=element("dialog","",{class:"pvi-tag-dialog"}),body=element("section"),status=element("p","",{role:"status"});
    d.append(element("h2",title),body,status,button("关闭",()=>d.close()));
    document.body.append(d);d.onclose=()=>d.remove();d.showModal();return {d,body,status};
}
function setting(){
    nav.activate("tags");nav.setTitle("Setting");
    const page=element("main","",{class:"pvi-collections"}),list=element("div"),status=element("p","",{role:"status"});
    status.className="collection-status";
    const history=element("section","",{"aria-label":"最近合集操作"});
    const input=element("input","",{placeholder:"本机文件夹绝对路径","aria-label":"合集目录"});
    const pendingName="pvi-pending-collection";
    const titles={remove:"移除合集",takeover:"接管子合集",add:"添加合集",restore:"重新启用合集",
        inside:"属于现有合集",exists:"目录已登记",rescan:"重新扫描合集"};
    const states={QUEUED:"排队中",RUNNING:"进行中",SUCCEEDED:"已完成",PARTIAL:"部分成功",FAILED:"失败",CANCELLED:"已取消"};
    let busy=false,lastReceipts="";

    async function refresh(){
        const libs=(await call("libraries")).items;
        list.replaceChildren(...libs.map(l=>{
            const rowStatus=element("p","",{role:"status",class:"collection-status"});
            const line=element("div","",{class:"collection-row"});
            const controls=element("div","",{class:"collection-actions"});
            if(!l.enabled)controls.append(safe("重新启用",()=>showPreview({action:"add",root:l.root}),status));
            else controls.append(safe("重新扫描",()=>showPreview({action:"rescan",library_id:l.library_id}),status));
            controls.append(safe("移除",()=>showPreview({action:"remove",library_id:l.library_id}),rowStatus));
            line.append(element("strong",l.display_name+(l.enabled?"":"（已停用）")),element("span",l.root),controls);
            return line;
        }));
        if(!libs.length)list.append(element("p","尚未添加本地合集。"));
    }
    async function readReceipts(){
        const {items}=await call("collection_receipts");
        if(!page.isConnected)return false;
        const active=items.some(r=>[r.scan,r.projection].some(job=>job&&["QUEUED","RUNNING"].includes(job.state)));
        const view=JSON.stringify(items);
        if(view===lastReceipts)return active;
        lastReceipts=view;
        history.replaceChildren();
        if(items.length)history.append(element("h2","最近合集操作"));
        for(const r of items){
            const line=element("div","",{class:"collection-row"});
            const detail=element("div");
            detail.append(element("strong",titles[r.kind]+"已提交"),element("p",r.root));
            if(r.scan){
                const checkpoint=r.scan.checkpoint;
                detail.append(element("p","入库"+states[r.scan.state]+" · 成功 "+(checkpoint.succeeded||0)+
                    " · 跳过 "+(checkpoint.skipped||0)+" · 失败 "+(checkpoint.failed||0)));
                if(r.scan.error)detail.append(element("p",r.scan.error.message||r.scan.error.code||"入库中断"));
                if(["FAILED","PARTIAL","CANCELLED"].includes(r.scan.state) && !items.some(
                    newer=>newer.libraries.some(lib=>lib.library_id===r.library_id) &&
                    ["remove","takeover"].includes(newer.kind)
                )){
                    line.append(safe("重试入库",async()=>{
                        await call("collection_retry",r.operation_id,{job_id:r.job_id});
                        window.dispatchEvent(new Event("pvi-collection-scan"));
                    },status));
                }
            }
            if(r.projection){
                detail.append(element("p","标签索引更新"+states[r.projection.state]));
                if(["FAILED","PARTIAL","CANCELLED"].includes(r.projection.state)){
                    line.append(safe("重试标签索引更新",()=>call("collection_retry",r.operation_id,{job_id:r.projection_job}),status));
                }
            }
            line.prepend(detail);history.append(line);
        }
        return active;
    }
    async function showPreview(selection){
        if(busy)return;
        busy=true;
        try{
            let p;
            try{p=await call("collection_preview",null,selection);}
            catch(e){
                if(e.status===405||e.message.includes("未知工作站操作")||e.message.includes("Method Not Allowed")){
                    throw new Error("当前连接的是旧版图库服务。请从 PVI.pyw 重新打开项目，按提示完成备份升级后再移除。");
                }
                throw e;
            }
            if(!page.isConnected)return;
            const opener=document.activeElement;
            const d=element("dialog","",{class:"pvi-tag-dialog","aria-label":titles[p.kind]});
            const message=element("p","",{role:"status"});
            const cancel=button(p.blockers.length?"关闭":"取消",()=>d.close());
            const counts=p.counts;
            d.append(element("h2",titles[p.kind]),element("p",p.root));
            d.append(element("p","登记 "+counts.roots+" 个 · 副本 "+counts.files+" 份 · 资产 "+counts.assets+
                " 张（独占 "+counts.exclusive+" 张，共享 "+counts.shared+" 张）"));
            if(p.libraries.length){
                const roots=element("ul");
                for(const lib of p.libraries)roots.append(element("li",lib.root+"（"+(lib.enabled?"已启用":"已停用")+
                    "，"+lib.file_count+" 份副本，共享 "+lib.shared_count+" 张）"));
                d.append(roots);
            }
            if(p.kind==="remove"){
                const details=Object.entries(counts).filter(([key])=>!["roots","files","assets","exclusive","shared"].includes(key));
                d.append(element("p","确认后释放根目录，清理独占资产的当前数据。磁盘原图保留，其他登记的共享结果保留。历史回执、历史工件和已有备份可供查证。"));
                const effects=element("ul");
                for(const [key,n] of details)effects.append(element("li",key+" "+n+" 条"));
                d.append(effects,element("p","如需扩大范围，可取消后直接添加父目录，保留原来的标签和人物整理。"));
            }
            if(p.kind==="takeover")d.append(element("p","子根并入父合集，已停用的内容经重新核验后纳入。保留已有资产、标签和人物关系，只执行目录入库。"));
            if(p.kind==="rescan")d.append(element("p","按内容识别新位置，完整扫描后更新缺失路径。只执行入库。"));
            for(const issue of p.blockers)d.append(element("p",issue));
            const actions=element("div","",{class:"collection-actions"});
            actions.append(cancel);
            if(p.home_scope){
                const link=element("a","在 Home 查看",{href:homeUrl(Object.assign({tab:"folders"},p.home_scope))});
                link.addEventListener("click",()=>d.close());
                actions.append(link);
            }
            let sending=false;
            if(!p.blockers.length){
                const key=crypto.randomUUID(),body=Object.assign({},selection,{preview:p.preview});
                const confirm=button("确认"+titles[p.kind],async()=>{
                    if(sending)return;
                    sending=true;confirm.disabled=true;cancel.disabled=true;
                    localStorage.setItem(pendingName,JSON.stringify({key,body}));
                    message.textContent="正在提交…";
                    try{
                        try{await call("collection_confirm",null,body,{},key);}
                        catch(e){
                            if(e.status && e.status<500)throw e;
                            await call("collection_receipt",key).catch(()=>{throw e;});
                        }
                        localStorage.removeItem(pendingName);
                        d.close();input.value="";
                        status.textContent=titles[p.kind]+"已提交。";
                        window.dispatchEvent(new Event("pvi-collection-scan"));
                        await refresh();
                    }catch(e){
                        message.textContent=e.message;
                        if(e.status && e.status<500){
                            localStorage.removeItem(pendingName);
                            confirm.disabled=true;
                            message.textContent+=" 关闭后可重新预览。";
                        }else{
                            confirm.disabled=false;
                            confirm.textContent="核对并重试提交";
                        }
                    }finally{sending=false;cancel.disabled=false;}
                });
                actions.append(confirm);
            }
            d.append(message,actions);
            d.addEventListener("cancel",e=>{if(sending)e.preventDefault();});
            d.addEventListener("close",()=>{d.remove();if(opener&&opener.isConnected)opener.focus();else input.focus();});
            document.body.append(d);d.showModal();cancel.focus();
        }finally{busy=false;}
    }
    const add=safe("添加合集",async()=>{
        const root=input.value.trim()||(await call("pick_folder")).folder;
        if(root)await showPreview({action:"add",root});
    },status);
    const actions=element("div","",{class:"collection-actions"});
    actions.append(input,add,status);
    page.append(element("h1","Setting"),element("h2","本地合集"),list,actions,history);
    document.getElementById("content-holder").replaceChildren(page);
    (async()=>{
        const pending=JSON.parse(localStorage.getItem(pendingName)||"null");
        if(pending){
            try{await call("collection_receipt",pending.key);}
            catch(e){
                if(e.status!==404)throw e;
                await call("collection_confirm",null,pending.body,{},pending.key);
            }
            localStorage.removeItem(pendingName);
        }
    })().catch(e=>{
        status.textContent=e.message;
        if(e.status&&e.status<500)localStorage.removeItem(pendingName);
    }).finally(()=>refresh().catch(e=>status.textContent=e.message));
    (async()=>{
        while(page.isConnected){
            let active=false;
            try{active=await readReceipts();}catch(e){status.textContent=e.message;}
            await wait(active?800:2500);
        }
    })();
}
async function editCandidates(raw,model,row,anchor){
    const d=element("dialog","",{class:"pvi-tag-dialog candidate-popover","aria-label":raw+" 候选词"});
    const status=element("small","",{role:"status"}),editor=element("div"),picker=element("select","",{"aria-label":"候选词模型"});
    const heading=element("header");
    const dismiss=button("×",()=>close(),"关闭候选词");
    heading.append(element("strong",raw),dismiss);
    d.append(heading,picker,editor,status);document.body.append(d);d.showModal();
    let box=anchor.getBoundingClientRect();
    function position(){
        if(anchor.isConnected)box=anchor.getBoundingClientRect();
        const margin=8;
        d.style.left=Math.max(margin,Math.min(box.left,window.innerWidth-d.offsetWidth-margin))+"px";
        d.style.top=Math.max(margin,Math.min(box.bottom+3,window.innerHeight-d.offsetHeight-margin))+"px";
    }
    position();d.onclose=()=>{
        d.remove();
        if(anchor.isConnected)anchor.focus({preventScroll:true});
    };
    let flush=async()=>true;
    async function close(){if(await flush()&&d.open)d.close();}
    d.oncancel=e=>{e.preventDefault();close();};
    d.onclick=e=>{
        if(e.target!==d)return;
        const b=d.getBoundingClientRect();
        if(e.clientX<b.left||e.clientX>b.right||e.clientY<b.top||e.clientY>b.bottom)close();
    };
    try{
        const models=model?[model]:(await get("pvi/models",{})).items,choices=[];
        for(const m of models){
            const words=row?[row]:(await get("pvi/catalogue",{model:m.fingerprint,q:raw,limit:100,exact:true})).items;
            const word=words.find(x=>x.raw_tag===raw);if(word)choices.push([m,word]);
        }
        if(!d.open)return;
        if(!choices.length){status.textContent="当前模型未登记此词。";picker.hidden=true;return;}
        choices.forEach(([m],i)=>picker.add(new Option(m.key||m.tagger_id,i)));
        picker.hidden=choices.length<2;
        async function load(index){
            editor.replaceChildren();picker.disabled=true;
            const [m,w]=choices[index],ref={fp:m.fingerprint,label:String(w.label_id)};
            let data=await call("candidates",null,{},ref),timer,serial=Promise.resolve(true),composing=false;
            if(!d.open)return;
            const lines=element("div"),plus=button("＋",()=>append("").focus(),"添加候选词");
            function names(){return Array.from(new Set(Array.from(lines.querySelectorAll("input"),i=>i.value.trim()).filter(Boolean)));}
            function persist(){
                clearTimeout(timer);
                serial=serial.then(async()=>{
                    const proposed=names();
                    if(JSON.stringify(proposed)===JSON.stringify(data.names))return true;
                    try{
                        const result=await call("save_candidates",null,{names:proposed,expected_revision:data.revision},ref);
                        data={names:result.names,revision:result.revision};status.textContent="";
                        const home=document.querySelector(".pvi-library");
                        if(home)home.dispatchEvent(new Event("pvi-words-changed"));
                        return true;
                    }catch(e){
                        status.textContent=e.message;
                        try{data=await call("candidates",null,{},ref);lines.replaceChildren();data.names.forEach(append);}catch(ignore){}
                        return false;
                    }
                });
                return serial;
            }
            function append(value){
                const line=element("div","",{class:"candidate-line"}),input=element("input","",{"aria-label":"候选词",placeholder:"输入候选词"});input.value=value;
                input.oncompositionstart=()=>{composing=true;clearTimeout(timer);};
                const schedule=()=>{clearTimeout(timer);if(!composing)timer=setTimeout(persist,400);};
                input.oncompositionend=()=>{composing=false;schedule();};input.oninput=schedule;
                input.onchange=()=>{if(!composing)persist();};
                input.onkeydown=e=>{if(e.key==="Enter"&&!e.isComposing){e.preventDefault();persist();}};
                const minus=button("−",()=>{line.remove();persist();position();},"删除候选词");
                line.append(input,minus);lines.append(line);position();return input;
            }
            flush=persist;data.names.forEach(append);editor.append(lines,plus);picker.disabled=false;position();
            picker.onchange=async()=>{
                const next=Number(picker.value);picker.disabled=true;
                if(await persist())await load(next);else{picker.value=index;picker.disabled=false;}
            };
        }
        await load(0);
    }catch(e){status.textContent=e.message;}
}
function candidateMenu(node,raw,model,row){
    function open(e){
        e.preventDefault();
        editCandidates(raw,model,row,node);
    }
    node.oncontextmenu=open;
    node.addEventListener("keydown",e=>{
        if(!e.repeat&&(e.key==="ContextMenu"||(e.shiftKey&&e.key==="F10")))open(e);
    });
}
async function dictionary(){
    const {body,status}=popup("模型词表");
    try{
        const models=(await get("pvi/models",{})).items,model=element("select","",{"aria-label":"词表模型"});
        models.forEach(m=>model.add(new Option(m.key||m.tagger_id,m.fingerprint)));
        const input=element("input","",{"aria-label":"搜索词表",placeholder:"模型原词、中文名或别名"});
        const list=element("div","",{class:"pvi-word-list"});let cursor=null;
        async function load(more){
            if(!more){cursor=null;list.replaceChildren();}
            if(!model.value){status.textContent="暂无已登记模型。";return;}
            const params={model:model.value,q:input.value.trim(),limit:80};if(cursor)params.cursor=cursor;
            const data=await get("pvi/catalogue",params);
            const current=models.find(m=>m.fingerprint===model.value);
            data.items.forEach(w=>{
                const item=button(w.raw_tag+"　"+(w.names||[]).join("、"),()=>editCandidates(w.raw_tag,current,w,item));
                candidateMenu(item,w.raw_tag,current,w);list.append(item);
            });
            cursor=data.next_cursor;next.hidden=!cursor;
        }
        const search=safe("查找",()=>load(false),status),next=safe("更多",()=>load(true),status);
        input.onkeydown=e=>{if(e.key==="Enter")search.click();};model.onchange=()=>search.click();
        body.append(model,input,search,list,next);await load(false);
    }catch(e){status.textContent=e.message;}
}
function attach(layout,panel,state,go){
    layout.classList.add("tag-home");
    const presence=select("标签状态",{"":"全部","no_tags":"无标签","has_tags":"有标签"},state.presence||"");
    presence.input.onchange=()=>go({presence:presence.input.value});panel.prepend(presence.wrapper,button("查看词表",dictionary));
    const right=element("aside","",{class:"tag-attributes"}),format=select("文件格式",{"":"全部",JPEG:"JPEG",PNG:"PNG",WEBP:"WebP"},state.file_format||"");
    const width=element("input","",{type:"number",min:"0",placeholder:"不限","aria-label":"最小宽度"}),size=element("input","",{type:"number",min:"0",placeholder:"不限","aria-label":"最小字节数"});
    width.value=state.min_width||"";size.value=state.min_bytes||"";
    const people=element("select","",{"aria-label":"人物聚类筛选"});people.add(new Option("全部人物",""));
    let version=state.people_version;
    get("pvi/people",{}).then(r=>{version=r.version;r.groups.forEach(g=>people.add(new Option((g.name||g.key)+" · "+g.items.length,g.key)));people.value=state.people_group||"";}).catch(e=>status.textContent=e.message);
    const update=()=>go({file_format:format.input.value,min_width:width.value?Number(width.value):null,min_bytes:size.value?Number(size.value):null,people_group:people.value||null,people_version:people.value?version:null});
    const wl=element("label","最小宽度（像素）"),sl=element("label","最小文件大小（字节）");wl.append(width);sl.append(size);
    right.append(element("h2","文件属性"),format.wrapper,wl,sl,element("h2","人物聚类"),people,button("应用筛选",update));
    layout.append(right);
    const scope=element("details","",{class:"tag-scan-scope"});scope.open=true;
    const status=element("p","",{role:"status"}),modelBox=element("div");
    const albums=require("./pvi_album_scope.js").albumScope("pvi-tag-albums",status,false);
    const tree=albums.host;
    const scopeTab=button("扫描范围",()=>tab(false)),modelsTab=button("设置",()=>tab(true));
    function tab(settings){
        tree.hidden=settings;modelBox.hidden=!settings;
        scopeTab.setAttribute("aria-pressed",String(!settings));modelsTab.setAttribute("aria-pressed",String(settings));
    }
    tab(false);
    const models=new Map(),libraryNames=new Map();let starting=false;
    let previous={};try{previous=JSON.parse(sessionStorage.getItem("pvi-tag-scan-options")||"{}");}catch(e){}
    const remember=()=>sessionStorage.setItem("pvi-tag-scan-options",JSON.stringify({
        sourceIds:Array.from(models).filter(pair=>pair[1].checked).map(pair=>pair[0])
    }));
    async function init(){
        (await albums.load()).forEach(l=>libraryNames.set(l.library_id,l.display_name));
        const opts=await call("options");
        Object.entries(opts.source_names||{}).forEach(([id,name])=>{
            const ck=element("input","",{type:"checkbox"});ck.checked=!previous.sourceIds||previous.sourceIds.includes(id);
            ck.onchange=remember;models.set(id,ck);
            const short=/pixai/i.test(name)?"PixAI":/wd[-_]/i.test(name)?"WD":name;
            const label=element("label","",{title:name});label.append(ck,short);modelBox.append(label);
        });
        if(!models.size){
            modelBox.append(element("p",opts.installed_models_available?"暂无活动模型":"当前配置未启用本机模型资源。"));
            if(opts.installed_models_available)modelBox.append(safe("启用本机已安装模型",async()=>{
                await call("installed_models");status.textContent="正在建立模型词表…";
                for(let i=0;i<120;i++){
                    await wait(500);if(!layout.isConnected)return;
                    if(Object.keys((await call("options")).source_names||{}).length){go({offset:state.offset});return;}
                }
                throw Error("词表仍在准备，稍后刷新。");
            },status));
        }

    }
    async function scan(){
        if(starting)return;
        const ids=Array.from(models).filter(pair=>pair[1].checked).map(pair=>pair[0]);
        const selected=albums.selected();
        if(!selected.length||!ids.length)throw Error("请选择扫描目录和至少一个模型。");
        starting=true;
        try{
            for(const {lib,paths} of selected){
                status.textContent="预检 "+lib.display_name+"…";
                const prep=await call("prepare",null,{library_id:lib.library_id,expected_library_revision:lib.revision,selection:{include:paths.map(d=>({kind:"DIRECTORY",relative_path:d,recursive:true}))}});
                let ready;
                do{await wait(400);ready=await call("preparation",prep.preparation_id);}while(["QUEUED","RUNNING"].includes(ready.state));
                if(ready.state!=="READY")throw Error("预检 "+ready.state);
                const cost=await call("estimate",prep.preparation_id,{source_ids:ids});
                await call("queue",null,{preparation_id:prep.preparation_id,expected_revision:cost.revision,manifest_hash:cost.manifest_hash,mode:"IMPORT_AND_TAGS",publish_after_scan:true,expected_source_context:cost.context});
            }
            status.textContent="已提交扫描";if(scopeDialog.open)scopeDialog.close();await progress();
        }finally{starting=false;}
    }
    scope.append(element("summary","标签扫描"),scopeTab,modelsTab,tree,modelBox,safe("扫描标签",scan,status),status);panel.append(scope);
    const footer=element("section","",{class:"tag-scan-footer","aria-label":"扫描进度"}),tasks=element("div");
    const scopeDialog=element("dialog","",{class:"pvi-tag-dialog scan-scope-dialog","aria-label":"选择扫描相册范围"});
    const closeScope=button("完成选择",()=>scopeDialog.close());
    scopeDialog.onclose=()=>panel.append(scope);
    layout.append(scopeDialog);
    footer.append(button("扫描范围",()=>{
        scope.open=true;scopeTab.click();scopeDialog.replaceChildren(scope,closeScope);scopeDialog.showModal();albums.expand();
    }),tasks);right.append(footer);
    let timer,lastPublished=null,interval=1500;
    async function progress(){
        clearTimeout(timer);
        if(!layout.isConnected)return;
        try{
            const data=await call("recent");
            if(!layout.isConnected)return;
            interval=data.items.some(r=>r.state==="RUNNING"||r.scan_paused||r.publication_state==="PENDING")?1200:8000;
            const published=data.items.filter(r=>r.publication_state==="CURRENT").map(r=>r.batch_id);
            if(lastPublished&&published.some(id=>!lastPublished.has(id))){go({offset:state.offset});return;}
            lastPublished=new Set(published);
            tasks.replaceChildren();
            for(const row of data.items.filter((r,i)=>i===0||["QUEUED","RUNNING","WAITING_INGEST"].includes(r.tagging_state)||r.scan_paused)){
                const block=element("article","",{"data-batch-id":row.batch_id});tasks.append(block);
                const lib=libraryNames.get(row.library_id);
                block.append(element("small",(lib||"合集")+" / "+row.selection.include.map(x=>x.relative_path||"全部").join("、")));
                const bar=element("progress","",{"aria-label":"标签扫描任务进度"});
                const members=row.source_progress||[];
                const done=members.reduce((n,m)=>n+(m.succeeded_pairs||0)+(m.failed_pairs||0),0);
                const total=members.reduce((n,m)=>n+(m.total_pairs||0),0);
                if(total){bar.max=total;bar.value=done;}
                const labels={WAITING_INGEST:"等待入库",WAITING:"等待扫描",PLANNED:"准备扫描",RUNNING:"扫描中",QUEUED:"排队中",SUCCEEDED:"扫描完成",PARTIAL:"部分完成",FAILED:"失败",CANCELLED:"已取消"};
                block.append(element("span",(row.scan_held?"已暂停":row.scan_paused?"正在暂停":labels[row.tagging_state]||row.tagging_state)+" · "+done+"/"+total+(row.publication_state==="CURRENT"?" · 已发布":row.publication_state==="PENDING"?" · 发布中":"")),bar);
                if(!["SUCCEEDED","FAILED","PARTIAL","CANCELLED"].includes(row.tagging_state)){
                    block.append(safe(row.scan_paused?"继续":"暂停",async()=>{
                        await call("pause_scan",row.batch_id,{paused:!row.scan_paused});await progress();
                    },status));
                }
                if(row.available_actions.retry.allowed)block.append(safe("重试失败项",async()=>{
                    await call("retry",row.batch_id,{expected_revision:row.revision});await progress();
                },status));
            }
            if(!data.items.length)tasks.append(element("span","没有扫描任务"));
        }catch(e){status.textContent=e.message;}
        if(layout.isConnected)timer=setTimeout(progress,interval);
    }
    init().catch(e=>status.textContent=e.message);progress();
}
function watchIngest(){
    if(document.getElementById("collection-progress"))return;
    const dock=element("aside","",{id:"collection-progress","aria-label":"扫描入库进度",hidden:""});
    document.body.append(dock);let timer,seq=0;
    async function poll(){
        const id=++seq;clearTimeout(timer);
        try{
            const result=await get("pvi/collection-progress",{});
            if(id!==seq)return;
            dock.replaceChildren();dock.hidden=!result.items.length;
            for(const job of result.items){
                const cp=job.checkpoint,bar=element("progress","",{"aria-label":job.name+" 入库进度"});
                if(cp.total>0){bar.max=cp.total;bar.value=cp.processed||0;}
                dock.append(element("span",job.name+" · "+(cp.total?"已处理 "+bar.value+"/"+cp.total:"正在统计文件…")),bar);
            }
        }catch(e){if(id===seq&&!dock.hidden)dock.textContent="入库状态暂不可用，正在重试…";}
        if(id===seq)timer=setTimeout(poll,dock.hidden?5000:500);
    }
    window.addEventListener("pvi-collection-scan",poll);poll();
}
module.exports={attach,setting,candidateMenu,watchIngest};
