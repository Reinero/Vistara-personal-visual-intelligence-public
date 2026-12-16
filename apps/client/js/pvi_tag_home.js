"use strict";
const {element,button,select,get,homeUrl}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");
const nav=require("./models/top_navigation.js");
const router=require("./router.js");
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
function frame(dialog,title,body,actions){
    dialog.className="collections-v2";
    const header=element("div","",{class:"overlay-head"}),foot=element("div","",{class:"overlay-foot"});
    header.append(element("h2",title));
    body.classList.add("overlay-body");
    foot.append(...actions);
    dialog.replaceChildren(header,body,foot);
    return foot;
}
function collectionPopup(title){
    const d=element("dialog","",{"aria-label":title}),body=element("section"),status=element("p","",{role:"status"});
    const close=button("关闭",()=>d.close());
    const content=element("div");
    content.append(body,status);
    const foot=frame(d,title,content,[close]);
    document.body.append(d);d.onclose=()=>d.remove();d.showModal();return {d,body,status,foot,close};
}
const number=new Intl.NumberFormat("zh-CN",{maximumFractionDigits:2});
function format(bytes){
    const units=["B","KiB","MiB","GiB","TiB"];
    let unit=0;
    while(bytes>=1024 && unit<units.length-1){bytes/=1024;unit++;}
    return number.format(bytes)+" "+units[unit];
}
function cleanupActions(libraryId,status,onSuccess){
    const all=libraryId==="all";
    const identity=all?null:libraryId;
    const action=all?"collection_cleanup_all_":"collection_cleanup_";
    async function confirmCleanup(kind,title,opener){
        status.textContent="正在核对清理范围…";
        let selection;
        try{selection=await call(action+"preview",identity,{kind});}
        finally{status.textContent="";}
        if(!opener.isConnected){status.textContent="合集信息已更新，请重新核对。";return;}
        const {d,body,status:message,foot,close}=collectionPopup(title);
        d.setAttribute("aria-label",title);
        body.append(element("strong",all?selection.library+" · "+selection.collection_count+" 个":selection.library));
        if(kind==="tags"){
            body.append(element("p","清除 "+selection.tagged_assets+" 张图片的当前预测。可删除预测 "+
                selection.removable_results+" 条，保留历史预测 "+selection.retained_results+
                " 条。清理后的索引更新只移除已清理的标签，重新打标需要手动扫描。"));
            if(selection.index_pending)body.append(element("p","上次清理后的索引尚未发布，可以重新提交索引更新。"));
            if(selection.legacy_files)body.append(element("p","现有 "+selection.legacy_files+" 个旧版明文预测文件，占 "+
                format(selection.legacy_bytes)+"。清理时会无损压缩其中需要保留的历史预测。"));
        }else if(kind==="missing"){
            body.append(element("p","确认缺失 "+selection.missing_files+" 个图片路径，涉及 "+
                selection.retired_assets+" 张没有其他登记副本的图片。"+
                (selection.shared_assets?"另有 "+selection.shared_assets+" 张图片保留共享数据。":"")));
            if(selection.cache_files)body.append(element("p","预计可清理 "+selection.cache_files+
                " 个缓存文件，约 "+format(selection.cache_bytes)+"。"));
            if(selection.unknown_files)body.append(element("p","有 "+selection.unknown_files+
                " 个路径无法确认，已跳过。"));
        }else if(kind==="previews"){
            body.append(element("p","可清理 "+selection.preview_entries+" 项预览，共 "+format(selection.preview_bytes)+"。"));
        }else{
            body.append(element("p","移除 "+selection.scanned_assets+" 张独占图片的扫描记录及 "+
                selection.face_count+" 个人脸框，并更新涉及的分组。"));
        }
        body.append(element("p",kind==="previews"
            ?(all?"原图、缩略图和扫描结果会保留。":"共享图片的预览、原图、缩略图和扫描结果会保留。")+"再次查看时可重建预览。"
            :kind==="missing"
                ?"清理图库登记和独占缩略图、预览缓存。磁盘上的原图和历史标签记录保留。"
                :(all?"":"范围外仍在使用的共享数据会保留。")+"原图、缩略图和预览缓存保留。"));
        const affected={previews:selection.preview_entries,tags:selection.tagged_assets+selection.legacy_files+selection.removable_results+Number(selection.index_pending),
            people:selection.scanned_assets,missing:selection.missing_files+selection.cache_files}[kind];
        if(selection.blocked){message.textContent="相关任务仍在排队或运行。任务完成后可重新预览。";}
        else if(!affected){message.textContent={
            previews:"没有可清理的独占预览缓存。",missing:"没有确认缺失的图片或待清理缓存。",
        }[kind]||"没有可清理的独占扫描结果。";}
        else{
            const key=crypto.randomUUID();
            const word=kind==="tags"?"RESET-TAGS":kind==="people"?"RESET-FACES":"";
            const confirm=safe("确认"+title,async()=>{
                if(word&&body.querySelector("input").value.trim()!==word)throw new Error("请重新输入确认词。");
                close.disabled=true;
                if(kind==="tags")message.textContent="正在清理标签预测和压缩旧文件…";
                if(kind==="missing")message.textContent="正在提交后台清理…";
                try{
                    const result=await call(action+"confirm",identity,{kind,preview:selection.preview,background:kind==="missing"},{},key);
                    confirm.remove();
                    if(kind==="missing" && result.job_id){
                        message.textContent="已提交后台清理，进度与结果见系统日志。";
                        return;
                    }
                    await onSuccess();
                    message.textContent=kind==="previews"
                        ?"已清理预览缓存，释放 "+format(result.released_bytes)+"。"
                        :kind==="missing"
                        ?"已清理 "+result.missing_files+" 个缺失图片登记，删除 "+result.removed_cache_files+
                         " 个缓存文件，释放 "+format(result.released_bytes)+"。详情见系统日志。"+
                         (result.pending_cache_files?"还有 "+result.pending_cache_files+" 个缓存文件待清理，可稍后重试。":"")+
                         (result.projection_job?"正在更新标签索引。":"")
                        :kind==="people"
                        ?"已清理人脸记录。已释放的数据库页可供图库复用。"
                        :"已清除 "+result.tagged_assets+" 张图片的当前预测，净释放 "+format(result.released_bytes)+"。"+
                        (result.compacted_files?"已压缩 "+result.compacted_files+" 个旧文件。":"")+
                        (result.legacy_files>result.compacted_files
                            ?"保留未能安全压缩的 "+(result.legacy_files-result.compacted_files)+" 个旧文件。":"")+
                        (result.pending_reclaim_bytes?"仍有 "+format(result.pending_reclaim_bytes)+" 等待释放，请稍后重试清理。":"")+
                        (result.projection_job?"正在移除搜索索引中的对应标签。":"");
                }finally{close.disabled=false;}
            },message);
            d.addEventListener("cancel",e=>{if(close.disabled)e.preventDefault();});

            if(word){
                const warning=element("div","重置识别结果可能需要重新计算，并影响分组或索引。",{class:"notice-box red"});
                body.prepend(warning);
                const input=element("input","",{type:"text",placeholder:word,"aria-label":"确认词"});
                const label=element("label","输入 "+word+" 确认意图 ");
                label.append(input);body.append(label);
                input.oninput=()=>{confirm.disabled=input.value.trim()!==word;};
                input.oninput();
            }
            confirm.className="btn-danger-solid";
            foot.append(confirm);
        }
        d.addEventListener("close",()=>{if(opener.isConnected)opener.focus();});
    }
    const actions=element("div","",{class:"collection-actions"});
    for(const [kind,title] of [["previews","清理预览缓存"],["missing","清理缺失图片"],["tags","清理标签预测"],["people","清理人脸数据"]]){
        const label=all?title+"（所有合集）":title;
        const opener=safe(label,()=>confirmCleanup(kind,label,opener),status);
        opener.dataset.cleanup=kind;
        opener.setAttribute("aria-label",label);
        actions.append(opener);
    }
    return actions;
}
function digikamSettings(panel){
    const name="digiKam 缩略图";
    const summary=element("span","正在读取…",{role:"status",class:"tiny muted"});
    panel.querySelector(".card-head").append(summary);
    function show(state){
        summary.textContent=!state.enabled?"未启用":
            !state.decoder_available?"已启用，解码器不可用":
            state.database_ready?"已启用。后台分批核对已有图片，入库时优先复用。":"已启用，缩略图库目前不可用";
    }
    async function open(){
        const state=await call("digikam_settings");
        if(!panel.isConnected)return;
        show(state);
        const opener=document.activeElement;
        const dialog=element("dialog","",{class:"pvi-tag-dialog digikam-settings","aria-label":name});
        const path=element("input","",{type:"text",placeholder:"thumbnails-digikam.db 的绝对路径",maxlength:"2048"});
        const enabled=element("input","",{type:"checkbox"});
        const pathLabel=element("label","缩略图库路径");
        const enabledLabel=element("label","",{class:"digikam-reuse-option"});
        const enabledText=element("span","在当前图库复用 digiKam 缩略图");
        const enabledStatus=element("span","",{class:"digikam-reuse-state","aria-hidden":"true"});
        const status=element("p","",{role:"status"});
        path.value=state.thumbnail_database;
        enabled.checked=state.enabled;
        pathLabel.append(path);
        enabledLabel.append(enabled,enabledText,enabledStatus);
        const showEnabled=()=>{enabledStatus.textContent=enabled.checked?"已开启":"已关闭";};
        enabled.addEventListener("change",showEnabled);
        showEnabled();
        const detect=button("自动检测",()=>run(find));
        const save=button("保存",()=>run(async()=>{
            const updated=await call("digikam_save",null,{enabled:enabled.checked,thumbnail_database:path.value});
            show(updated);
            dialog.close();
        }));
        const cancel=button("取消",()=>dialog.close());
        let running=false;
        async function find(){
            status.textContent="正在检测本机 digiKam 配置…";
            const result=await call("digikam_detect");
            if(result.thumbnail_database)path.value=result.thumbnail_database;
            status.textContent=result.database_ready?"已找到缩略图库。勾选复用后保存。":
                result.source==="unsupported"?"检测到 digiKam 使用其他数据库类型。可手动指定本地 SQLite 缩略图库。":
                "未找到可读取的 SQLite 缩略图库。可以手动输入路径。";
            if(!state.decoder_available)status.textContent+=" 本机尚未找到 PGF 解码器。";
        }
        async function run(fn){
            if(running)return;
            running=true;
            for(const control of [path,enabled,detect,save,cancel])control.disabled=true;
            try{await fn();}catch(error){status.textContent=error.message;}
            finally{
                running=false;
                for(const control of [path,enabled,detect,save,cancel])control.disabled=false;
                if(dialog.open)path.focus();
            }
        }
        if(!state.decoder_available)status.textContent="本机尚未找到 PGF 解码器。";

        const form=element("div","",{class:"field"});
        form.append(pathLabel,enabledLabel,status);save.className="btn-primary";
        frame(dialog,name,form,[detect,cancel,save]);
        dialog.addEventListener("cancel",event=>{if(running)event.preventDefault();});
        dialog.addEventListener("close",()=>{
            dialog.remove();
            if(opener&&opener.isConnected)opener.focus();
        });
        document.body.append(dialog);
        dialog.showModal();
        if(!path.value)void run(find);
    }

    const controls=panel.querySelector(".pad");
    function tool(title,description,control){
        const row=element("div","",{class:"tool-row"}),copy=element("div");
        copy.append(element("strong",title,{class:"small"}),element("div",description,{class:"tiny muted"}));
        control.className="btn-sm";row.append(copy,control);controls.append(row);
    }
    tool("缩略图复用配置","入库时优先复用 digiKam 已有缩略图",safe("设置 digiKam",open,summary));
    tool("导入 digiKam 合集","预览相册、清单与标签的导入范围",safe("导入合集",async()=>{
        const result=await call("digikam_import_preview");
        const view=collectionPopup("导入 digiKam 合集");
        if(result.unmapped.length) view.body.append(element("p","仅 PVI 中有的合集 · "+result.unmapped.join("、")));
        const labels={add:"新增合集",update:"覆盖配置",offline:"离线",conflict:"路径冲突"};
        for(const row of result.choices){
            const group=element("section");
            group.append(element("p",[labels[row.mode],row.label,row.root].filter(Boolean).join(" · ")));
            if(["add","update"].includes(row.mode)){
                group.append(safe("确认"+labels[row.mode],async()=>{
                    const job=await call("digikam_import_confirm",null,{
                        preview:result.preview,root_id:row.root_id,library_id:row.library_id,
                    });
                    view.body.replaceChildren(element("p","已排入清单和标签导入。"));
                    view.body.append(element("a","查看导入日志",{href:"/system?q="+encodeURIComponent(job.job_id)}));
                },view.status));
            }
            view.body.append(group);
        }
    },summary));
    tool("digiKam 标签关联","随清单合并至匹配资产，保留外部标签来源",safe("查找标签",async()=>{
        const view=collectionPopup("digiKam 标签");
        const q=element("input","",{type:"search","aria-label":"筛选已导入标签"});
        const results=element("ul");
        async function search(){
            const data=await call("digikam_import_labels",null,{}, {q:q.value});
            results.replaceChildren(...data.items.map(row=>{
                const item=element("li");
                item.append(element("a",row.label,{href:homeUrl({tab:"tags",terms:JSON.stringify(
                    [{field:"digikam",value:row.tag_key,label:row.label.slice(0,1024),group:"include"}]
                )})}));
                return item;
            }));
            view.status.textContent=data.items.length?"":"暂无匹配的导入标签。";
        }
        view.body.append(q,safe("查找",search,view.status),results);
        await search();
    },summary));

    call("digikam_settings").then(show).catch(error=>{summary.textContent=error.message;});
    return panel;
}
function browseDigikam(library){
    const title="合集图片 · "+library.display_name;
    const {d,body,status}=collectionPopup(title);
    d.classList.add("digikam-catalog");
    d.setAttribute("aria-label",title);
    const grid=element("div","",{class:"digikam-catalog-grid"});
    let after="";
    const next=safe("下一页",()=>load(after),status);
    const first=safe("返回首页",()=>load(""),status);
    body.append(grid,element("div","",{class:"collection-actions"}));
    body.lastChild.append(first,next);
    async function load(cursor){
        const page=await call("digikam_catalog_items",library.library_id,{}, {after:cursor});
        if(!d.open)return;
        after=page.next;
        next.hidden=!after;
        grid.replaceChildren(...page.items.map(item=>{
            const path=item.asset_id?"/media/"+item.asset_id+"/thumbnail":
                "/media/digikam/"+library.library_id+"?"+new URLSearchParams({path:item.path});
            const tile=element(item.asset_id?"a":"figure","",item.asset_id?{href:"/post/"+item.asset_id}:{});
            const image=element("img","",{src:path,alt:item.name,loading:"lazy",decoding:"async"});
            image.addEventListener("error",()=>image.hidden=true,{once:true});
            tile.append(image,element("span",item.name,{title:item.name}));
            if(!item.asset_id && library.digikamImported) tile.append(safe("登记此图片",async()=>{
                await call("digikam_import_picture",library.library_id,{path:item.path});
                status.textContent="已安排定向登记，可在日志查看进度。";
            },status));
            return tile;
        }));
        status.textContent=!page.ready?"正在读取 digiKam 清单…":page.items.length?"":"这一页没有可用图片。";
        if(!page.ready)setTimeout(()=>{if(d.open)load("").catch(error=>status.textContent=error.message);},1200);
    }
    next.hidden=true;
    load("").catch(error=>status.textContent=error.message);
}

function dataLocation(panel,showFootprint){
    const paths=element("div");
    const summary=element("span","",{class:"mono tiny truncate"});
    const row=element("div","",{class:"row between",style:"margin-bottom:10px"});
    const details=element("details");
    details.append(element("summary","展开全部 5 个内部存储路径",{class:"small muted"}),paths);
    const status=element("div","正在读取…",{role:"status",class:"small muted"});
    const open=button("迁移数据目录",show);
    open.disabled=true;
    const estimateStatus=element("div","",{role:"status",class:"small muted"});
    const estimate=safe("估算搬迁空间",async()=>{
        estimate.disabled=true;
        try{
            const data=await call("data_footprint");
            showFootprint(format(data.total_bytes));
            estimateStatus.textContent="预计复制 "+format(data.migration_bytes)+"，当前数据共 "+format(data.total_bytes)+
                (data.unverified_entries?"；含未核验条目，实际搬迁时将重新检查。":"。");
        }finally{estimate.disabled=false;}
    },estimateStatus);

    estimate.className=open.className="btn-sm";
    row.append(summary,estimate,open);
    panel.append(row,status,estimateStatus,details);
    function show(){
        const dialog=element("dialog","",{class:"pvi-tag-dialog","aria-label":"迁移图库数据目录"});
        const input=element("input","",{type:"text","aria-label":"新数据目录",placeholder:"新数据目录的绝对路径"});
        const feedback=element("p","",{role:"status"});
        const pick=safe("选择父目录",async()=>{
            const result=await call("pick_folder");
            if(result.folder) input.value=result.folder.replace(/[\\/]$/,"")+(result.folder.includes("\\")?"\\":"/")+"Vistara-pvi-data";
        },feedback);
        const cancel=button("取消",()=>dialog.close());
        const confirm=button("确认迁移并重启",async()=>{
            if(!input.value.trim()){feedback.textContent="请输入新数据目录。";input.focus();return;}
            confirm.disabled=cancel.disabled=pick.disabled=input.disabled=true;
            try{
                await call("data_relocate",null,{destination:input.value.trim()});
                feedback.textContent="正在关闭图库并迁移，请等待新版页面自动打开。";
            }catch(error){
                feedback.textContent=error.message;
                confirm.disabled=cancel.disabled=pick.disabled=input.disabled=false;
            }
        });

        const body=element("div","",{class:"field"});
        body.append(element("div","仅迁移内部数据。数据库、缓存和暂存将复制到尚不存在的新目录。校验后切换配置并重启，原数据作为回退副本。请先暂停后台并等待运行项停下。",{class:"notice-box amber"}),
            element("label","当前数据目录"),element("p",summary.textContent,{class:"mono"}),
            element("label","目标数据目录"),input,pick,feedback);
        confirm.className="btn-primary";
        frame(dialog,"迁移图库数据目录",body,[cancel,confirm]);dialog.classList.add("side");
        dialog.addEventListener("cancel",event=>{if(confirm.disabled)event.preventDefault();});
        dialog.addEventListener("close",()=>{dialog.remove();open.focus();},{once:true});
        document.body.append(dialog);dialog.showModal();input.focus();
    }
    call("data_location").then(data=>{
        for(const [key,label] of [["root","数据目录"],["database","数据库"],["cache","缩略图缓存"],["previews","预览缓存"],["staging","暂存目录"]]){
            const line=element("div","",{class:"path-kv"});
            const copy=safe("复制",()=>navigator.clipboard.writeText(data[key]),status);
            copy.className="btn-quiet btn-sm";
            line.append(element("span",label,{class:"muted"}),element("span",data[key],{class:"mono truncate",title:data[key]}),copy);
            paths.append(line);
            if(key==="root")summary.textContent=data[key];
        }
        open.disabled=!data.can_relocate;
        status.textContent=data.last_relocation && data.last_relocation.state==="FAILED"
            ? data.last_relocation.message : data.can_relocate ? "" : "请通过 Vistara-pvi 项目入口启动后迁移。";
    }).catch(error=>{status.textContent=error.message;});
    return panel;
}
const statistics=new Map();
function readStatistic(action){
    let entry=statistics.get(action);
    if(!entry){entry={};statistics.set(action,entry);}
    if(!entry.pending)entry.pending=call(action).then(data=>{
        entry.data=data;entry.time=new Date().toLocaleTimeString();return data;
    }).finally(()=>{entry.pending=null;});
    return entry.pending;
}
function setting(){
    require("./vistara_shell.js").activate("setting");
    nav.activate("tags");nav.setTitle("本地合集");

    const status=element("p","",{role:"status"});
    const history=element("section","",{role:"region","aria-label":"最近合集操作"});
    const historyBody=element("div","",{class:"activity-list"});
    const historyCount=element("span","—",{class:"chip"});
    const historyTitle=element("div","",{class:"card-head"});
    const caption=element("div","",{class:"row"});
    caption.append(element("h3","最近合集操作"),historyCount);
    const logs=button("前往系统日志查看技术诊断 ↗",()=>router.show("/system?module=library"));
    logs.className="btn-quiet btn-sm";
    historyTitle.append(caption,logs);
    const filters=element("div","",{class:"collection-history-filters",role:"group","aria-label":"操作类型"});
    let historyFilter="all";
    for(const [value,label] of [["all","全部"],["add","添加合集"],["rescan","重新扫描"],["remove","移除合集"],["warn","需关注"]]){
        const filter=button(label,()=>{
            historyFilter=value;
            for(const item of filters.children)item.setAttribute("aria-pressed",String(item===filter));
            void readReceipts().catch(error=>{status.textContent=error.message;});
        });
        filter.className="filter-pill";
        filter.setAttribute("aria-pressed",String(value==="all"));
        filters.append(filter);
    }

    const toolbar=element("div","",{class:"list-toolbar"});
    toolbar.append(filters);
    const historyFoot=element("div","",{class:"pad history-foot"});
    let expanded=false;
    const more=button("展开全部",()=>{
        expanded=!expanded;
        limitHistory();
    });
    function limitHistory(){
        historyFoot.hidden=historyBody.children.length<=5;
        more.textContent=expanded?"收起历史记录":"展开全部 "+historyBody.children.length+" 条记录";
        Array.from(historyBody.children).forEach((node,i)=>{node.hidden=!expanded&&i>=5;});
    }
    more.className="btn-quiet btn-sm";
    historyFoot.hidden=true;historyFoot.append(more);
    history.append(historyTitle,toolbar,historyBody,historyFoot);
    async function startScan(library,kind,status){
        if(kind==="faces"){
            await call("people_scan",null,{library:library.library_id});
        }else{
            const r=await call("precise_start",library.library_id,{auto_publish:true});
            status.textContent="精准补扫已受理。";
            require("./pvi_tag_operation.js").showTagOperation(r.operation_id);
            return;
        }
        status.textContent="任务已受理，可在系统日志查看进度。";
    }
    function showSystem(filter, severity) {
        router.show("/system?" + new URLSearchParams({module: filter, level: severity}));
    }
    const pendingName="pvi-pending-collection";
    const titles={remove:"移除合集",takeover:"接管子合集",add:"添加合集",restore:"重新启用合集",
        inside:"属于现有合集",exists:"目录已登记",rescan:"重新扫描合集"};
    const states={QUEUED:"排队中",RUNNING:"进行中",SUCCEEDED:"已完成",PARTIAL:"部分成功",FAILED:"失败",CANCELLED:"已取消"};
    let busy=false,lastReceipts="";

    const {page,refresh}=require("./vistara_collections.js").collections({
        history,status,showPreview,cleanup:cleanupActions,digikam:digikamSettings,location:dataLocation,
        scan:startScan,readStatistic,statistics,format,
        async historyFor(l){
            const r=await call("precise_latest",l.id);
            if(r.operation_id)require("./pvi_tag_operation.js").showTagOperation(r.operation_id);
            else status.textContent="此合集暂无精准补扫记录。";
        },
        async catalog(l,browse){
            l.digikamImported=l.imported;
            if(browse)return browseDigikam(l);
            if(l.imported){
                const view=collectionPopup("撤销 digiKam 导入");
                view.body.append(element("p","恢复导入前的清单设置，并移除该合集的 digiKam 标签关联。"));
                view.body.append(safe("确认撤销",async()=>{
                    await call("digikam_import_remove",l.id);
                    view.d.close();
                    await refresh();
                },view.status));
            }else{
                await call("digikam_catalog_mode",l.id,{enabled:!l.catalog});
                await refresh();
                if(!l.catalog)browseDigikam(l);
            }
        }
    });
    async function readReceipts(){
        const {items}=await call("collection_receipts");
        if(!page.isConnected)return false;
        const active=items.some(r=>[r.scan,r.projection].some(job=>job&&["QUEUED","RUNNING"].includes(job.state)));
        const view=JSON.stringify([historyFilter,items]);
        if(view===lastReceipts)return active;
        lastReceipts=view;
        const opened=new Set(Array.from(historyBody.querySelectorAll("details[open]"),e=>e.dataset.operation));
        historyBody.replaceChildren();
        const filtered=items.filter(r=>historyFilter==="all" || r.kind===historyFilter ||
            historyFilter==="warn"&&[r.scan,r.projection].some(j=>["FAILED","PARTIAL","CANCELLED"].includes((j||{}).state)) ||
            historyFilter==="add" && ["takeover","restore"].includes(r.kind));
        historyCount.textContent=number.format(filtered.length);
        if(!filtered.length)historyBody.append(element("p","暂无相关操作。",{class:"pad small muted"}));
        for(const r of filtered){
            const line=element("article","",{class:"activity-item"});
            const detail=element("details","",{"data-operation":r.operation_id});
            detail.open=opened.has(r.operation_id);
            const heading=element("div","",{class:"row between"});
            const job=r.scan||r.projection;
            const label=(!r.scan&&r.projection?"索引":r.kind==="remove"?"移除":"入库")+(job?states[job.state]||"状态未知":"已提交");
            const title=element("div","",{class:"row"});
            title.append(element("strong",titles[r.kind]||"合集操作"),element("span",label,
                {class:"chip "+(!job?"":job.state==="SUCCEEDED"?"green":["FAILED","PARTIAL"].includes(job.state)?"red":"blue")}));
            heading.append(title);
            if(r.created_at)heading.append(element("time",new Date(r.created_at).toLocaleString(),{datetime:r.created_at,class:"tiny muted"}));
            const path=element("div","",{class:"row between"});
            path.append(element("span",r.root,{class:"mono tiny muted truncate",title:r.root,style:"max-width:72%"}));
            line.append(heading,path);
            if(r.scan){
                const checkpoint=r.scan.checkpoint||{};
                const count=n=>Number.isInteger(n)?number.format(n):"—";
                detail.append(element("summary","成功 "+count(checkpoint.succeeded)+
                    " · 跳过 "+count(checkpoint.skipped)+" · 失败 "+count(checkpoint.failed)+" · 展开结果明细"));
                if(r.job_id)detail.append(button("查看任务日志",()=>router.show("/system?"+new URLSearchParams({q:r.job_id}))));
                if (Number.isInteger(r.scan.retryable_count)) {
                    const reasons = Object.entries(r.scan.retry_blocked || {}).map(([label,n]) => label+" "+n);
                    detail.append(element("p", ["当前可重试 "+r.scan.retryable_count+" 项"].concat(reasons).join(" · ")));
                }
                const issues = r.scan.current_issues;
                if (issues && issues.resolved) {
                    detail.append(element("p", (issues.failed || issues.skipped ? "部分已解决" : "已解决") +
                        " " + issues.resolved + " 项 · 当前失败 " + issues.failed + " · 待处理跳过 " + issues.skipped +
                        (issues.ignored ? " · 非导入格式 " + issues.ignored : "")));
                }
                if (Number.isInteger(checkpoint.retry_attempted)) {
                    detail.append(element("p", "沿用 " + checkpoint.retry_reused + " 项 · 本次处理 " + checkpoint.retry_attempted + " 项"));
                }
                const oversized = (r.scan.failure_counts || {}).PIXEL_LIMIT_EXCEEDED;
                if (oversized) detail.append(element("p", oversized + " 张图片超过入库像素上限。"));
                if(r.scan.error)detail.append(element("p",r.scan.error.message||r.scan.error.code||"入库中断"));
                if (r.kind!=="remove" && (r.scan.state === "FAILED" || r.scan.state === "PARTIAL") &&
                    !(issues && issues.resolved && !issues.failed && !issues.skipped)) {
                    detail.append(button("查看入库日志", () => showSystem("library", r.scan.state === "FAILED" ? "ERROR" : "WARNING")));
                }
                if(r.kind!=="remove" && r.scan.retryable_count !== 0 && ["FAILED","PARTIAL","CANCELLED"].includes(r.scan.state) && !items.some(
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
                path.append(element("span","标签索引更新"+(states[r.projection.state]||"状态未知"),{class:"tiny muted"}));
                if(["FAILED","PARTIAL","CANCELLED"].includes(r.projection.state)){
                    path.append(safe("重试标签索引更新",()=>call("collection_retry",r.operation_id,{job_id:r.projection_job}),status));
                }
            }
            if(detail.childElementCount)line.append(detail);
            historyBody.append(line);
        }
        limitHistory();
        return active;
    }
    async function showPreview(selection,addDialog){
        if(busy)return;
        busy=true;
        if(selection.action==="remove")status.textContent="正在核对移除范围…";
        try{
            let p;
            try{p=await call("collection_preview",null,selection);}
            catch(e){
                if(e.status===405||e.message.includes("未知工作站操作")||e.message.includes("Method Not Allowed")){
                    throw new Error("当前连接的是旧版图库服务。请从 Vistara-pvi.pyw 重新打开项目，按提示完成备份升级后再移除。");
                }
                throw e;
            }
            if(!page.isConnected||addDialog&&!addDialog.open)return;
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
                if(p.wait_for_tasks)d.append(element("p","移除可先排队，相关任务完成后执行。"));
                const details=Object.entries(counts).filter(([key])=>!["roots","files","assets","exclusive","shared"].includes(key));
                d.append(element("p","确认后释放根目录，清理独占资产的当前数据。磁盘原图保留，其他登记的共享结果保留。历史回执、历史工件和已有备份可供查证。"));
                const effects=element("ul");
                for(const [key,n] of details)effects.append(element("li",key+" "+n+" 条"));
                d.append(effects,element("p","如需扩大范围，可取消后直接添加父目录，保留原来的标签和人物整理。"));
            }
            if(p.kind==="takeover")d.append(element("p","子根并入父合集，保留已有资产、标签和人物关系。父合集的自动处理选项可单独设置。"));
            if(p.kind==="rescan")d.append(element("p","按内容识别新位置，更新缺失路径，并按本合集设置执行自动处理。"));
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
                        let result;
                        try{result=await call("collection_confirm",null,body,{},key);}
                        catch(e){
                            if(e.status && e.status<500)throw e;
                            await call("collection_receipt",key).catch(()=>{throw e;});
                        }
                        localStorage.removeItem(pendingName);
                        d.close();if(addDialog)addDialog.close();
                        status.textContent=titles[p.kind]+"已提交。";
                        window.dispatchEvent(new Event("pvi-collection-scan"));
                        await refresh();
                        if(body.digikam_catalog && result && result.library_id && ["add","restore","takeover"].includes(p.kind)){
                            browseDigikam({library_id:result.library_id,display_name:p.root});
                        }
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
            const body=element("div");
            d.firstElementChild.remove();
            body.append(...d.childNodes,message);
            if(!p.blockers.length)actions.lastElementChild.className=p.kind==="remove"?"btn-danger-solid":"btn-primary";
            frame(d,titles[p.kind],body,[...actions.children]);
            d.addEventListener("cancel",e=>{if(sending)e.preventDefault();});
            d.addEventListener("close",()=>{d.remove();if(opener&&opener.isConnected)opener.focus();});
            document.body.append(d);d.showModal();cancel.focus();
        }finally{busy=false;}
    }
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
    }).finally(async()=>{
        while(page.isConnected){
            if(document.hidden){await wait(4000);continue;}
            const reading=refresh();
            let active=false;
            try{
                active=await readReceipts();
            }catch(e){historyCount.textContent="记录读取失败";lastReceipts="";}
            await reading;
            await wait(active?4000:10000);
        }
    });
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
    const heading=panel.querySelector(".vistara-sidebar-header");
    heading.insertBefore(button("查看词表",dictionary),heading.lastElementChild);
    heading.insertBefore(button("预测历史",predictionHistory),heading.lastElementChild);
    const scope=element("section","",{class:"tag-scan-scope"});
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
    let sourceContext;
    async function init(){
        (await albums.load()).forEach(l=>libraryNames.set(l.library_id,l.display_name));
        const opts=await call("options");
        sourceContext=opts.source_context;
        Object.entries(opts.source_names||{}).forEach(([id,name])=>{
            const ck=element("input","",{type:"checkbox"});ck.checked=!previous.sourceIds||previous.sourceIds.includes(id);
            ck.onchange=remember;models.set(id,ck);
            const short=/pixai/i.test(name)?"PixAI":/wd[-_]/i.test(name)?"WD":name;
            const label=element("label","",{title:name});label.append(ck,short);modelBox.append(label);
        });
        if(opts.installed_pixai_action==="upgraded"){
            modelBox.append(element("p","PixAI 已兼容升级 · 保留历史预测和搜索结果"));
        }else if(opts.installed_pixai_action==="upgrade"){
            modelBox.append(safe("兼容升级 PixAI",async()=>{
                if(!window.confirm("请先暂停后台并等待当前步骤结束。新任务将使用新版 PixAI。已排队的任务仍使用原配方，请保留旧环境。现有搜索、待审核结果和补扫检查点将保留。继续？"))return;
                await call("installed_pixai",null,{expected_projection:opts.installed_pixai_projection,upgrade_runtime:true});
                status.textContent="已兼容升级。新推理将使用新版 PixAI，后台继续保持暂停。";
            },status));
        }else if(opts.installed_pixai_action && opts.installed_pixai_projection){
            const replacing=opts.installed_pixai_action==="replace";
            modelBox.append(safe(replacing?"切换到新版 PixAI":"启用已安装的 PixAI",async()=>{
                const prompt=replacing?
                    "保留旧 PixAI 预测记录。切换后旧 PixAI 标签不再参与当前搜索，直到你按需生成新版预测。WD 已发布成果保留。确认切换？":
                    "将 PixAI 加为第二个搜索来源，并保留 WD 已发布成果。此操作不会开始重新打标。继续？";
                if(!window.confirm(prompt))return;
                await call("installed_pixai",null,{expected_projection:opts.installed_pixai_projection,replace_legacy:replacing});
                status.textContent="已排队建立 PixAI 来源。后台完成后请刷新模型列表。";
            },status));
        }
        else if(opts.installed_pixai_ready && !Object.values(opts.source_names||{}).some(name=>/pixai/i.test(name)))
            modelBox.append(element("p","PixAI 已安装。若刚安装完成，请从托盘安全退出后重新打开 PVI。"));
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
            const body={scopes:selected.map(({lib,paths})=>({
                library_id:lib.library_id,expected_library_revision:lib.revision,
                selection:{include:paths.map(relative_path=>({kind:"DIRECTORY",relative_path,recursive:true}))},
            })),expected_source_context:Object.assign({},sourceContext,{review_sources:ids.sort()})};
            const digest=await crypto.subtle.digest("SHA-256",new TextEncoder().encode(JSON.stringify(body)));
            const signature=Array.from(new Uint8Array(digest),b=>b.toString(16).padStart(2,"0")).join("");
            const storageKey="pvi-tag-scan-request";
            let prior;
            try{prior=JSON.parse(sessionStorage.getItem(storageKey));}catch(_){}
            const key=prior && prior.signature===signature ? prior.key : crypto.randomUUID();
            try{sessionStorage.setItem(storageKey,JSON.stringify({signature,key}));}catch(_){}
            status.textContent="正在提交扫描…";
            let receipt;
            try{
                receipt=await call("scan_request",null,body,{},key);
            }catch(error){
                if(error.status>=400 && error.status<500 && ![408,429].includes(error.status)){
                    try{sessionStorage.removeItem(storageKey);}catch(_){}
                }
                throw error;
            }
            try{sessionStorage.removeItem(storageKey);}catch(_){}
            status.textContent="扫描已受理";
            liveStatus.textContent="扫描已受理 · 等待后台预检";
            if(scopeDialog.open)scopeDialog.close();
            await loadActivity();
        }finally{starting=false;}
    }
    scope.append(scopeTab,modelsTab,tree,modelBox,safe("扫描标签",scan,status),status);
    const footer=element("section","",{class:"tag-scan-footer vistara-tag-scan","aria-label":"扫描进度"}),tasks=element("div");
    const scopeDialog=element("dialog","",{class:"pvi-tag-dialog scan-scope-dialog","aria-label":"标签扫描控制台"});
    const closeScope=button("关闭",()=>scopeDialog.close());
    const scanHeading=element("header");
    scanHeading.append(element("h3","标签扫描"),button("扫描范围",()=>{
        scopeTab.click();scopeDialog.showModal();
        if(!initializing)initializing=init().catch(e=>{initializing=null;status.textContent=e.message;});
        initializing.then(()=>{if(scopeDialog.open)albums.expand();});
    }));
    scopeDialog.append(element("h2","标签扫描控制台"),scope,closeScope);
    layout.append(scopeDialog);
    const liveStatus=element("p","",{role:"status"});
    const details=element("details");
    details.append(element("summary","扫描批次与操作"),button("刷新批次",()=>progress()),tasks);
    details.ontoggle=()=>{if(details.open)progress();};
    footer.append(scanHeading,liveStatus,details);
    panel.append(footer);
    let initializing,lastPublished=null,lastProgress,inFlight=false,activityTimer,activityRequest;
    function stopActivity(){
        clearTimeout(activityTimer);
        if(activityRequest)activityRequest.abort();
        activityRequest=null;
    }
    async function loadActivity(){
        stopActivity();
        if(document.hidden||!layout.isConnected)return;
        const request=new AbortController();
        activityRequest=request;
        try{
            const data=await call("system_activity",null,{},{},undefined,request.signal);
            if(request.signal.aborted||!layout.isConnected||document.hidden)return;
            const jobs=data.items.filter(row=>row.action.indexOf("workflows.tags.")===0||
                row.action==="assets.scope_prepare"||row.action==="workflows.scoped_ingest");
            const message=jobs.map(row=>{
                const p=row.progress;
                return row.title+" · "+(row.phase||row.status)+(p?" "+p.done+(p.total?"/"+p.total:""):"");
            }).join("，")||"当前没有标签扫描任务";
            if(liveStatus.textContent!==message)liveStatus.textContent=message;
        }catch(_){if(!request.signal.aborted&&layout.isConnected&&!document.hidden)liveStatus.textContent="暂时无法读取标签任务";}
        finally{
            if(activityRequest===request){
                activityRequest=null;
                if(layout.isConnected&&!document.hidden)activityTimer=setTimeout(loadActivity,5000);
            }
        }
    }
    document.addEventListener("visibilitychange",loadActivity);
    require("./util/views.js").monitorNodeRemoval(layout,()=>{
        stopActivity();document.removeEventListener("visibilitychange",loadActivity);
    });
    async function progress(){
        if(!layout.isConnected||inFlight||!details.open)return;
        inFlight=true;
        try{
            const data=await call("recent");
            if(!layout.isConnected)return;

            const signature=JSON.stringify(data);
            if(signature===lastProgress)return;
            lastProgress=signature;
            const published=data.items.filter(r=>r.publication_state==="CURRENT").map(r=>r.batch_id);
            if(lastPublished&&published.some(id=>!lastPublished.has(id))) status.textContent="标签索引已更新";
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
            for(const req of data.requests||[]){
                const label={RUNNING:"正在后台预检",QUEUED:"已排队",FAILED:"预检失败",CANCELLED:"已取消"}[req.state]||req.state;
                const detail=req.error ? " · "+req.error.message+" ("+req.error.code+")" : "";
                tasks.append(element("span",(libraryNames.get(req.library_id)||"合集")+" · "+label+detail,{"data-job-id":req.job_id}));

            }
            if(!data.items.length&&!(data.requests||[]).length)tasks.append(element("span","没有扫描任务"));
        }catch(e){status.textContent=e.message;}
        finally{inFlight=false;}
    }
    loadActivity();
}

function predictionHistory(){
    const view=popup("标签预测历史");
    const rows=element("ul"), states={QUEUED:"排队中",RUNNING:"运行中",SUCCEEDED:"已完成",
        PARTIAL:"部分完成",FAILED:"失败",CANCELLED:"已取消"};
    const published={PUBLISHED:"已发布",PENDING:"等待发布",SOURCE_CHANGED:"来源已切换"};
    let cursor;
    const more=safe("加载更多",load,view.status);
    more.hidden=true;
    view.body.append(rows,more);
    async function load(){
        view.status.textContent="正在加载预测记录…";
        const page=await call("tag_prediction_runs",null,{},cursor?{cursor}:{});
        if(!view.d.open)return;
        for(const r of page.items){
            const item=element("li");
            const action=r.kind==="workflows.tags.predict"?"模型打标":"导入已有标签";
            const state=[action,states[r.state]||r.state,r.asset_count+" 张",
                r.search_updated?"已发布":published[r.publication]].filter(Boolean);
            item.append(element("span",state.join(" · ")),
                element("time"," "+new Date(r.created_at).toLocaleString(),{datetime:r.created_at}),
                element("a"," 查看任务日志",{href:"/system?q="+encodeURIComponent(r.job_id)}));
            rows.append(item);
        }
        cursor=page.next_cursor;more.hidden=!cursor;
        view.status.textContent=rows.childElementCount?"":"暂无预测记录。";
    }
    void load().catch(error=>{view.status.textContent=error.message;});
}
function watchIngest(){
    if(document.getElementById("collection-progress"))return;
    const dock=element("aside","",{id:"collection-progress","aria-label":"扫描入库进度",hidden:""});
    document.body.append(dock);let timer,inFlight=false,lastView;
    async function poll(){
        if(inFlight)return;
        inFlight=true;clearTimeout(timer);
        try{
            if(document.hidden)return;
            const result=await get("pvi/collection-progress",{},{noProgress:true});

            const view=JSON.stringify(result);
            if(view===lastView)return;
            lastView=view;
            dock.replaceChildren();dock.hidden=!result.items.length;
            for(const job of result.items){
                const cp=job.checkpoint;
                const running=job.state==="RUNNING";
                const phase=result.background_paused
                    ? (running?"正在暂停，等待当前步骤完成":"已暂停，等待继续")
                    : !running?"等待执行":cp.total?"已处理 "+(cp.processed||0)+"/"+cp.total
                    : cp.processed?"已处理 "+cp.processed+" 项":"正在统计文件…";
                dock.append(element("span",job.name+" · "+phase));
                if(running&&!result.background_paused){
                    const bar=element("progress","",{"aria-label":job.name+" 入库进度"});
                    if(cp.total>0){bar.max=cp.total;bar.value=cp.processed||0;}
                    dock.append(bar);
                }
            }
        }catch(e){if(!dock.hidden){lastView=null;dock.textContent="入库状态暂不可用，正在重试…";}}
        finally{inFlight=false;if(!document.hidden)timer=setTimeout(poll,5000);}
    }
    window.addEventListener("pvi-collection-scan",poll);
    document.addEventListener("visibilitychange",()=>{if(!document.hidden)poll();});poll();
}
module.exports={attach,setting,candidateMenu,watchIngest};
