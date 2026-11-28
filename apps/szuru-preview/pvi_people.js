"use strict";
const {element,button,select,get}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");
const {choose}=require("./pvi_people_import.js");

function portrait(id){
    return element("img","",{src:"/api/pvi/portrait/"+id,alt:"",loading:"lazy"});
}
function title(g){return g.name||(g.saved?"匿名暂存 ":"候选组 ")+g.key.slice(0,8);}
function render(layout,rail,panel,theme){
    layout.classList.add("people-layout");
    const center=element("section","",{class:"people-center","aria-label":"全部人脸"});
    const right=element("aside","",{class:"people-right","aria-label":"选中组的整图"});
    const dialog=element("dialog","",{class:"people-dialog"});
    const wall=element("div","",{class:"people-wall",tabindex:"0","aria-label":"人脸墙"});
    const orbits=element("div","",{class:"people-orbits",tabindex:"0","aria-label":"全部人脸的聚类分布"});
    const header=element("header"), heading=element("h1","全部人脸"), status=element("p","",{role:"status"});
    const tree=element("div","",{class:"people-tree"});
    const branch=text=>{
        const d=element("details"),label=element("summary",text),list=element("div");
        d.open=true;d.append(label,list);tree.append(d);return list;
    };
    const saved=branch("已保存的人物组"),pending=branch("待整理聚类组");
    const controls=element("div","",{class:"people-controls"});
    const algo=select("聚类算法",{tree:"完全链接",hdb:"HDBSCAN"},"tree");
    const level=element("input","",{type:"range",min:"0",step:"1","aria-label":"聚类粒度"});
    const grain=element("label","聚类粒度 "),stepText=element("span");grain.append(stepText,level);
    const msg=e=>{status.textContent=e.message;};
    let state,mode="standard",lastTree="standard",selected=null,sequence=0,timer;
    let spatial=false,orbitKey="",appliedMode="standard",gridScroll=0,dragTimer;
    let after=-1;
    const pageHistory=[];
    const nodes=new Map(), assets=new Map();
    let picked=new Set(), anchor=null, menu=null, selectionEvents=null, pickViews=[];
    const paintPicks=()=>pickViews.forEach(fn=>fn());
    function contextMenu(event, opener, actions){
        if(event.type==="keydown" && event.key!=="ContextMenu" && !(event.shiftKey&&event.key==="F10"))return;
        event.preventDefault();event.stopPropagation();
        if(menu)menu();
        const box=opener.getBoundingClientRect();
        const popup=element("div","",{class:"people-context","aria-label":"人物组操作"});
        const close=restore=>{
            popup.remove();menu=null;
            document.removeEventListener("pointerdown",outside,true);
            document.removeEventListener("keydown",escape,true);
            window.removeEventListener("scroll",dismiss,true);
            if(restore&&opener.isConnected)opener.focus();
        };
        const outside=e=>{if(!popup.contains(e.target))close(false);};
        const dismiss=()=>close(false);
        const escape=e=>{
            if(e.key==="Escape"){e.preventDefault();close(true);}
        };
        for(const [label,action] of actions)popup.append(button(label,()=>{close(true);action();}));
        layout.append(popup);
        popup.style.left=Math.max(4,Math.min(event.type==="keydown"?box.left:event.clientX,innerWidth-popup.offsetWidth-4))+"px";
        popup.style.top=Math.max(4,Math.min(event.type==="keydown"?box.bottom:event.clientY,innerHeight-popup.offsetHeight-4))+"px";
        document.addEventListener("pointerdown",outside,true);
        document.addEventListener("keydown",escape,true);
        window.addEventListener("scroll",dismiss,true);
        menu=dismiss;popup.firstElementChild.focus();
    }
    function groupMenu(event, node, g){
        contextMenu(event,node,[
            ["重命名聚类组",()=>nameGroup(g)],
            ["按聚类组移动文件",()=>moveFiles(g,null).catch(msg)],
        ]);
    }
    async function moveFiles(g, ids){
        const version=state.version;
        const libraries=(await call("libraries")).items.filter(l=>l.enabled);
        if(!layout.isConnected)return;
        if(!libraries.length)throw Error("没有启用的本地合集。");
        const choices=element("select","",{"aria-label":"目标合集"});
        for(const l of libraries)choices.add(new Option(l.display_name+" · "+l.root,l.library_id));
        const directory=element("input","",{"aria-label":"合集内目标目录",placeholder:"合集根目录"});
        const create=element("input","",{type:"checkbox"});
        const createLabel=element("label");createLabel.append(create," 新建填写的目标文件夹");
        const folders=element("div","",{class:"people-move-folders"}),note=element("p","",{role:"status"});
        const heading=element("h2","按聚类组移动文件");
        const form=element("div","",{class:"people-move-form"});
        const actions=element("div","",{class:"people-move-actions"});
        const cancel=button("取消",()=>dialog.close());
        let browsing="",browseVersion=0;
        async function list(path){
            const revision=++browseVersion;
            browsing=path;directory.value=path;create.checked=false;
            note.textContent="正在读取目录…";
            try{
                const data=await call("people_move_dirs",null,{library_id:choices.value,directory:path});
                if(!dialog.open||revision!==browseVersion)return;
                const help=element("p",path||"合集根目录");
                folders.replaceChildren(help);
                if(path)folders.append(button("上一级",()=>list(path.split("/").slice(0,-1).join("/"))));
                for(const name of data.directories)folders.append(button(name,()=>list(path?path+"/"+name:name)));
                note.textContent="";
            }catch(e){if(revision===browseVersion)note.textContent=e.message;}
        }
        choices.onchange=()=>list("");
        const review=button("预览移动",async()=>{
            const selection={library_id:choices.value,directory:directory.value.trim(),create:create.checked,
                group:g.key,version,assets:ids};
            review.disabled=true;
            note.textContent="正在核对原图和目标…";
            try{
                const plan=await call("people_move_preview",null,selection);
                if(!dialog.open)return;
                const key=crypto.randomUUID();
                const result=element("p",plan.directory+" · 选中 "+plan.files+" 张，实际移动 "+plan.moves+" 张");
                const files=element("ul");
                for(const filename of plan.sample)files.append(element("li",filename));
                const confirm=button("确认移动",async()=>{
                    confirm.disabled=true;cancel.disabled=true;
                    note.textContent="正在移动原图…";
                    try{
                        const done=await call("people_move_confirm",null,Object.assign({},selection,{preview:plan.preview}),{},key);
                        dialog.close();
                        await refresh();
                        status.textContent="已移动 "+done.moved+" 张原图至 "+done.directory;
                    }catch(e){
                        note.textContent=e.message;
                        confirm.disabled=false;cancel.disabled=false;
                    }
                });
                actions.replaceChildren(button("返回修改",()=>{form.hidden=false;summary.remove();
                    actions.replaceChildren(review,cancel);note.textContent="";}),confirm,cancel);
                const summary=element("section");summary.append(result,files);
                form.hidden=true;form.after(summary);note.textContent="";
            }catch(e){note.textContent=e.message;}finally{review.disabled=false;}
        });
        const location=element("label","合集内目标目录");location.append(directory);
        form.append(choices,location,createLabel,folders);
        actions.append(review,cancel);
        dialog.setAttribute("aria-label","按聚类组移动文件");
        dialog.replaceChildren(heading,element("p",title(g)+(ids?" · 已选 "+ids.length+" 张":" · 整组")),form,note,actions);
        dialog.addEventListener("close",()=>dialog.removeAttribute("aria-label"),{once:true});
        dialog.addEventListener("cancel",e=>{if(cancel.disabled)e.preventDefault();});
        dialog.showModal();
        await list(browsing);
    }
    function selectOriginals(photos, g, faces=false){
        const selector=faces?"button:not([hidden])":"a";
        const items=Array.from(photos.querySelectorAll(selector));
        const viewportNode=faces?photos:right;
        const on=(name,handler,capture=false)=>photos.addEventListener(name,handler,{capture,signal:selectionEvents.signal});
        const selectedCount=faces?null:element("small","",{role:"status",class:"people-selection-count"});
        if(selectedCount)right.insertBefore(selectedCount,photos);
        pickViews.push(()=>{
            for(const a of items)a.classList.toggle("is-picked",picked.has(a.dataset.asset));
            if(selectedCount)selectedCount.textContent=picked.size?"已选 "+picked.size+" 张":"Shift 连选 · Ctrl 挑选 · 拖动框选";
        });
        const move=event=>{
            const a=event.target.closest(selector), aid=a&&a.dataset.asset;
            if(event.type==="keydown" && event.key!=="ContextMenu" && !(event.shiftKey&&event.key==="F10"))return;
            if(aid&&!picked.has(aid)){picked=new Set([aid]);anchor=aid;paintPicks();}
            if(picked.size)contextMenu(event,a||items[0],[
                ["按聚类组移动文件",()=>moveFiles(g,Array.from(picked)).catch(msg)],
            ]);
        };
        on("contextmenu",move);on("keydown",move);
        let drag=null, suppress=false;
        on("click",e=>{
            const a=e.target.closest(selector);
            if(!a)return;
            if(e.detail===0)return;
            e.preventDefault();e.stopImmediatePropagation();
            if(suppress)return;
            const id=a.dataset.asset, key=e.ctrlKey||e.metaKey;
            if(e.shiftKey&&anchor){
                const start=items.findIndex(item=>item.dataset.asset===anchor), end=items.indexOf(a);
                if(!key)picked.clear();
                for(const item of items.slice(Math.min(start,end),Math.max(start,end)+1))picked.add(item.dataset.asset);
            }else{
                if(!key)picked.clear();
                if(picked.has(id))picked.delete(id);else picked.add(id);
                anchor=id;
            }
            paintPicks();
        },true);
        on("dblclick",e=>{
            const a=e.target.closest(selector);
            if(a&&!suppress&&!e.shiftKey&&!e.ctrlKey){
                if(faces)openFace(a.dataset.face).catch(msg);else window.location.assign(a.href);
            }
        });
        on("dragstart",e=>e.preventDefault());
        on("pointerdown",e=>{
            if(e.button!==0||e.pointerType==="touch")return;
            drag={id:e.pointerId,x:e.clientX,y:e.clientY,base:e.ctrlKey?new Set(picked):new Set()};
        });
        on("pointermove",e=>{
            if(!drag||drag.id!==e.pointerId||!(e.buttons&1))return;
            if(!drag.box&&Math.hypot(e.clientX-drag.x,e.clientY-drag.y)<6)return;
            if(!drag.box){
                photos.setPointerCapture(e.pointerId);
                drag.box=element("div","",{class:"people-selection-box","aria-hidden":"true"});
                layout.append(drag.box);suppress=true;
            }
            const left=Math.min(e.clientX,drag.x),rightEdge=Math.max(e.clientX,drag.x);
            const top=Math.min(e.clientY,drag.y),bottom=Math.max(e.clientY,drag.y);
            Object.assign(drag.box.style,{left:left+"px",top:top+"px",width:(rightEdge-left)+"px",height:(bottom-top)+"px"});
            picked=new Set(drag.base);
            const viewport=viewportNode.getBoundingClientRect();
            for(const a of items){
                const b=a.getBoundingClientRect();
                if(b.right>Math.max(left,viewport.left)&&b.left<Math.min(rightEdge,viewport.right)&&
                   b.bottom>Math.max(top,viewport.top)&&b.top<Math.min(bottom,viewport.bottom))picked.add(a.dataset.asset);
            }
            paintPicks();
        });
        function finish(){
            if(drag&&drag.box){drag.box.remove();anchor=Array.from(picked)[0]||null;setTimeout(()=>{suppress=false;},0);}
            drag=null;
        }
        on("pointerup",finish);
        on("pointercancel",finish);
        selectionEvents.signal.addEventListener("abort",finish,{once:true});
        paintPicks();
    }
    async function refresh(pageAfter=after){
        const request=++sequence,requestedMode=mode;
        const data=await get("pvi/people",{mode:requestedMode,after:pageAfter,page_version:state?state.version:""});
        if(request!==sequence||!layout.isConnected)return;
        const prior=state&&state.faces;
        state=data;appliedMode=requestedMode;
        // A group selection never rebuilds the wall. Even a grain/algorithm request
        // only changes it when the ordered visible observations actually changed.
        if(!prior||prior.length!==data.faces.length||prior.some((f,i)=>f.id!==data.faces[i].id)){
            const top=wall.scrollTop,frag=document.createDocumentFragment();
            nodes.clear();assets.clear();orbitKey="";
            for(const f of data.faces){
                assets.set(f.id,f.asset);
                const b=button("",()=>openFace(f.id).catch(msg),"查看人物 "+f.id);
                b.dataset.face=f.id;b.dataset.asset=f.asset;b.append(portrait(f.id));frag.append(b);nodes.set(f.id,b);
            }
            wall.replaceChildren(frag);wall.scrollTop=top;
        }
        pager.hidden=!data.indexed_page;
        tree.hidden=Boolean(data.indexed_page);algo.wrapper.hidden=Boolean(data.indexed_page);
        batchButton.hidden=Boolean(data.indexed_page);
        if(data.indexed_page){
            if(data.after!==pageAfter)pageHistory.length=0;
            if(data.after!==after)wall.scrollTop=0;
            after=data.after;
            previousPage.disabled=pageHistory.length===0;
            nextPage.disabled=data.next_after===null;
            heading.textContent="人物邻域 · "+data.faces.length+" 人";
            display.hidden=true;back.hidden=true;orbits.hidden=true;wall.hidden=false;
            right.replaceChildren();
        }else{
            saved.replaceChildren();pending.replaceChildren();
            for(const g of data.groups){
                const b=button("",()=>pick(selected===g.key?null:g),title(g));b.dataset.group=g.key;
                b.append(portrait(g.rep),element("span",title(g)),element("small",String(g.items.length)));
                if(g.saved&&g.name){
                    b.addEventListener("contextmenu",e=>groupMenu(e,b,g));
                    b.addEventListener("keydown",e=>groupMenu(e,b,g));
                }
                (g.saved?saved:pending).append(b);
            }
            if(!saved.children.length)saved.append(element("small","尚无保存组"));
            if(!pending.children.length)pending.append(element("small","没有待整理组"));
            show(data.groups.find(g=>g.key===selected));
            level.max=data.steps;
            if(requestedMode===mode)level.value=data.step;
            stepText.textContent=level.value+" / "+data.steps;
        }
        grain.hidden=Boolean(data.indexed_page)||algo.input.value==="hdb";
        level.disabled=grain.hidden||!data.steps;
        undo.disabled=!data.canUndo;
        const job=data.job,ingest=data.ingest;
        const importing=ingest&&["QUEUED","RUNNING"].includes(ingest.state);
        const running=job&&["QUEUED","RUNNING"].includes(job.state);
        clearTimeout(timer);
        if(importing||running){
            status.textContent=importing?"正在入库…":"正在扫描人物… 已处理 "+(job.counts.scanned||0)+" 张";
            timer=setTimeout(()=>{if(layout.isConnected)refresh().catch(msg);},800);
        }else if(ingest&&["FAILED","PARTIAL","CANCELLED"].includes(ingest.state)){
            status.textContent="入库"+ingest.state+"，请到 Tags 查看批次。";
        }else if(job){
            status.textContent=job.state==="SUCCEEDED"?"最近扫描 "+(job.counts.scanned||0)+" 张 · 新增 "+(job.counts.faces||0)+" 个人物 · 复用 "+(job.counts.reused||0)+" 张":
                (job.error&&job.error.message)||("扫描 "+job.state);
        }else status.textContent=data.faces.length?"":"从「新图入组」选择原图，或扫描已入库图片。";
        batchButton.disabled=Boolean(importing||running)||!data.pending.length;
    }
    function drawOrbits(){
        const key=state.version+"/"+appliedMode;
        if(key===orbitKey)return;
        const fragment=document.createDocumentFragment();
        for(const g of state.groups){
            const plot=require("./pvi_people_orbits.js").pack(g);
            const card=element("section","",{class:"people-cluster","aria-label":title(g)});
            const label=button(title(g)+" · "+g.items.length,()=>pick(g));
            const viewport=element("div","",{class:"orbit-viewport"});
            const plane=element("div","",{class:"orbit-plane"});
            plane.style.width=plot.side+"px";
            for(const p of plot.points){
                const rep=p.id===g.rep;
                const tip=(rep?"代表头像":"距代表 "+p.d.toFixed(4))+" · "+p.id;
                const b=button("",()=>openFace(p.id).catch(msg),tip);
                b.className=rep?"orbit-face is-center":"orbit-face";
                b.dataset.face=p.id;b.dataset.distance=String(p.d);
                const percent=v=>(100*v/plot.side)+"%";
                Object.assign(b.style,{left:percent(plot.side/2+p.x-p.size/2),top:percent(plot.side/2+p.y-p.size/2),
                    width:percent(p.size),height:percent(p.size)});
                b.append(portrait(p.id));plane.append(b);
            }
            viewport.append(plane);card.append(label,viewport);fragment.append(card);
        }
        orbits.replaceChildren(fragment);orbitKey=key;orbits.dataset.mode=appliedMode;
    }
    function pick(g){
        if(!selected&&!spatial)gridScroll=wall.scrollTop;
        show(g);
        if(g)wall.scrollTop=0;else if(!spatial)wall.scrollTop=gridScroll;
    }
    function show(g){
        if(selectionEvents)selectionEvents.abort();
        pickViews=[];
        for(const b of nodes.values())b.classList.remove("is-picked");
        if(selected!==(g?g.key:null)){picked.clear();anchor=null;}
        selected=g?g.key:null;
        for(const b of tree.querySelectorAll("button"))b.setAttribute("aria-pressed",String(b.dataset.group===selected));
        const members=g?new Set(g.items):null;
        for(const [id,b] of nodes)b.hidden=Boolean(members&&!members.has(id));
        const distribution=spatial&&!g;
        wall.hidden=distribution;orbits.hidden=!distribution;
        if(distribution)drawOrbits();
        heading.textContent=g?"组内人脸 · "+g.items.length:"全部人脸 · "+state.faces.length;
        back.hidden=!g;display.hidden=Boolean(g);
        display.textContent=spatial?"平铺浏览":"聚类分布";
        right.replaceChildren(element("h2",g?title(g):"组内原图"));
        if(!g){
            right.append(element("p","选择左栏的人物组，查看成员原图。"));
            return;
        }
        const byAsset=new Map();
        for(const id of g.items){const a=assets.get(id);byAsset.set(a,(byAsset.get(a)||0)+1);}
        right.append(element("p",g.items.length+" 个人物 · "+byAsset.size+" 张原图"),
            button(g.saved?"修改组名":"命名并保存",()=>nameGroup(g)));
        const photos=element("div","",{class:"people-originals"});
        for(const [asset,count] of byAsset){
            const a=element("a","",{href:"/post/"+asset,"aria-label":"打开组内原图，含 "+count+" 个成员"});
            a.dataset.asset=asset;
            a.append(element("img","",{src:"/media/"+asset+"/thumbnail",alt:"组内整图缩略图",loading:"lazy"}));
            if(count>1)a.append(element("small","本组 "+count+" 人"));
            photos.append(a);
        }
        right.append(photos);
        if(g.saved&&g.name&&byAsset.size){
            picked=new Set(Array.from(picked).filter(a=>byAsset.has(a)));
            if(!byAsset.has(anchor))anchor=null;
            selectionEvents=new AbortController();
            selectOriginals(photos,g);
            selectOriginals(wall,g,true);
        }
    }
    async function edit(action,args,version){
        try{
            const result=await call("people_edit",null,Object.assign({action,version,mode},args));
            if(result.group)selected=result.group;
        }finally{
            if(dialog.open)dialog.close();
            await refresh();
        }
    }
    function nameGroup(g){
        const input=element("input","",{"aria-label":"组名",maxlength:"120"});input.value=g.name;
        const v=state.version;
        dialog.replaceChildren(element("h2",g.saved&&g.name?"重命名聚类组":"保存整理组"),input,button("保存",()=>{
            if(input.value.trim())edit("save-group",{group:g.key,name:input.value.trim()},v).catch(dialogError);
        }),button("取消",()=>dialog.close()));
        dialog.showModal();input.focus();
    }
    function dialogError(e){
        if(dialog.open)dialog.append(element("p",e.message,{role:"alert"}));else msg(e);
    }
    function candidateNeighborhood(id, editable){
        const section=element("details"),statusText=element("p","",{role:"status"}),body=element("section");
        const version=state.version;
        section.append(element("summary","候选邻域"),statusText,body);
        let requested=false;
        section.addEventListener("toggle",async()=>{
            if(!section.open||requested)return;
            requested=true;
            body.setAttribute("aria-busy","true");
            statusText.textContent="正在检索候选…";
            try{
                const result=await get("pvi/people-neighbors",{face:id,limit:32});
                if(!section.isConnected||!dialog.open)return;
                const scope=result.radius_complete?"半径范围已覆盖":"候选范围近似";
                statusText.textContent=scope+(result.truncated?" · 候选已截断":"");
                if(!result.items.length){
                    body.replaceChildren(element("p","候选中没有达到阈值的邻居。"));
                    return;
                }
                const list=element("div");
                const byId=new Map(result.items.map(row=>[row.face_id,row]));
                const tree=result.local_tree;
                const slider=element("input","",{type:"range",min:"0",max:String(tree.merges.length),
                    value:String(tree.merges.length),"aria-label":"局部树合并步数"});
                const label=element("label","局部树合并步数 ");label.append(slider);
                let selectedMembers=[];
                const groupName=element("input","",{"aria-label":"候选组名",maxlength:"120"});
                const saveGroup=button("保存为人物组",()=>edit("save-candidates",{
                    face:id,name:groupName.value.trim(),members:selectedMembers,
                },version).catch(dialogError));
                const updateSave=()=>{saveGroup.disabled=!selectedMembers.length||!groupName.value.trim();};
                groupName.addEventListener("input",updateSave);
                function draw(){
                    const groups=new Map(tree.faces.map((face,i)=>[i,[face]]));
                    tree.merges.slice(0,Number(slider.value)).forEach(([a,b],i)=>{
                        const joined=groups.get(a).concat(groups.get(b));
                        groups.delete(a);groups.delete(b);groups.set(tree.faces.length+i,joined);
                    });
                    list.replaceChildren();
                    for(const group of groups.values()){
                        if(group.includes(id))selectedMembers=group;
                        const row=element("article");
                        for(const face of group){
                            const item=byId.get(face);
                            const link=element("a","",{href:"/post/"+(item?item.asset_id:assets.get(id))});
                            link.append(portrait(face),element("span",item?"距离 "+item.distance.toFixed(4):"当前人物"));
                            row.append(link);
                        }
                        list.append(row);
                    }
                    updateSave();
                }
                slider.addEventListener("input",draw);
                body.replaceChildren(label,list);
                if(editable)body.append(groupName,saveGroup);
                draw();
            }catch(e){
                statusText.textContent=e.message;
                requested=false;
            }finally{
                body.removeAttribute("aria-busy");
            }
        });
        return section;
    }
    async function openFace(id){
        const data=await get("pvi/people",{face:id});
        if(!layout.isConnected)return;
        if(data.version!==state.version){await refresh();return;}
        const faceLink=(i,label)=>{
            const a=element("a","",{href:"/post/"+assets.get(i),title:"打开整图"});
            a.append(portrait(i),element("span",label));return a;
        };
        const actionable=state.pending.includes(id);
        dialog.replaceChildren(element("h2","人物比较"),faceLink(id,"当前人物"));
        if(data.saved_group){
            const g=Object.assign({saved:true},data.saved_group);
            dialog.append(element("p",title(g)+" · "+g.size+" 人"),button("修改组名",()=>{
                dialog.close();nameGroup(g);
            }));
        }
        for(const g of data.choices){
            const row=element("article");
            row.append(element("h3",title(Object.assign({saved:true},g))+" · "+g.size+" 人"),
                faceLink(g.closest,"最近成员"),faceLink(g.rep,"组代表"),element("p","最近距离 "+g.distance.toFixed(4)));
            if(actionable)row.append(button("并入该组",()=>edit("merge",{face:id,group:g.key},data.version).catch(dialogError)));
            dialog.append(row);
        }
        if(actionable){
            if(!data.choices.length)dialog.append(element("p","暂无已有组可推荐，可先匿名暂存。"));
            dialog.append(button("匿名暂存",()=>edit("stash",{face:id},data.version).catch(dialogError)),
                button("跳过",()=>edit("skip",{face:id},data.version).catch(dialogError)));
        }
        if(data.candidate_index_available)dialog.append(candidateNeighborhood(id, Boolean(state.indexed_page&&!data.saved_group)));
        dialog.append(button("关闭",()=>dialog.close()));
        if(!dialog.open)dialog.showModal();
    }
    function batchList(){
        dialog.replaceChildren(element("h2","待整理人物"));
        const grid=element("div","",{class:"people-batch"});
        const ordered=Array.from(new Set(state.batch.concat(state.pending)));
        for(const id of ordered){
            const b=button("",()=>openFace(id).catch(dialogError),"比较 "+id);
            b.append(portrait(id),element("small",state.skipped.includes(id)?"已跳过":state.batch.includes(id)?"本批新人":"待整理"));
            grid.append(b);
        }
        dialog.append(grid,button("关闭",()=>dialog.close()));dialog.showModal();
    }
    const back=button("全部人脸",()=>pick(null));back.hidden=true;
    const display=button("聚类分布",()=>{if(state){spatial=!spatial;show(null);}},"切换平铺与聚类分布");
    const batchButton=button("整理新人",batchList);
    const undo=button("撤销",()=>edit("undo",{},state.version).catch(msg));
    const add=button("新图入组",()=>require("./pvi_people_import.js").choose(dialog,refresh).catch(msg));
    const pager=element("nav","",{"aria-label":"人物分页"});pager.hidden=true;
    async function switchPage(target, direction){
        const previous=after;
        previousPage.disabled=nextPage.disabled=true;
        if(direction>0)pageHistory.push(previous);
        try{
            await refresh(target);
            if(direction<0&&after===target)pageHistory.pop();
        }catch(e){
            if(direction>0)pageHistory.pop();
            msg(e);
        }finally{
            previousPage.disabled=pageHistory.length===0;
            nextPage.disabled=state.next_after===null;
        }
    }
    const previousPage=button("上一页",()=>switchPage(pageHistory[pageHistory.length-1],-1));
    const nextPage=button("下一页",()=>switchPage(state.next_after,1));
    pager.append(previousPage,nextPage);
    function setPartition(value,drag){
        clearTimeout(timer);
        const enter=selected||!spatial;
        spatial=true;mode=value;
        if(enter&&state)pick(null);
        if(value!=="hdb")lastTree=value;
        const update=()=>{
            dragTimer=null;
            const attempted=mode;
            refresh().catch(e=>{
                if(mode!==attempted)return;
                mode=appliedMode;algo.input.value=mode==="hdb"?"hdb":"tree";level.value=state.step;msg(e);
            });
        };
        if(drag){
            if(!dragTimer)dragTimer=setTimeout(update,65);
        }else{clearTimeout(dragTimer);update();}
    }
    level.oninput=()=>{
        stepText.textContent=level.value+" / "+level.max;
        setPartition("step-"+level.value,true);
    };
    level.onchange=()=>setPartition("step-"+level.value,false);
    algo.input.onchange=()=>setPartition(algo.input.value==="hdb"?"hdb":lastTree,false);
    undo.disabled=true;batchButton.disabled=true;level.disabled=true;
    const scanPanel=element("details","",{class:"tag-scan-scope people-scan"});scanPanel.open=true;
    const albums=require("./pvi_album_scope.js").albumScope("pvi-people-albums",status,true);
    const scan=button("扫描人脸",async()=>{
        scan.disabled=true;
        try{
            const scopes=[];
            for(const {lib,paths} of albums.selected())for(const directory of paths)scopes.push({library:lib.library_id,directory});
            if(!scopes.length)throw Error("请选择扫描相册。");
            const request={scopes};
            if(limit.input.value||(state&&state.indexed_page))request.max_new=Number(limit.input.value||50);
            await call("people_scan",null,request);await refresh();
        }catch(e){msg(e);}finally{scan.disabled=false;}
    });
    const config=element("div"),limit=select("每次新扫描",{"":"全部未扫描原图",50:"最多 50 张",200:"最多 200 张",500:"最多 500 张"},
        sessionStorage.getItem("pvi-people-scan-limit")||"");
    limit.input.onchange=()=>sessionStorage.setItem("pvi-people-scan-limit",limit.input.value);
    config.append(limit.wrapper);config.hidden=true;
    const scopeTab=button("扫描范围",()=>tabs(false)),configTab=button("设置",()=>tabs(true));
    function tabs(settings){
        albums.host.hidden=settings;config.hidden=!settings;
        scopeTab.setAttribute("aria-pressed",String(!settings));configTab.setAttribute("aria-pressed",String(settings));
    }
    tabs(false);
    scanPanel.append(element("summary","扫描人脸"),scopeTab,configTab,albums.host,config,scan);
    albums.load().catch(msg);
    controls.append(algo.wrapper,grain,scanPanel);panel.append(tree,controls);
    header.append(heading,back,display,add,batchButton,undo,theme);center.append(header,status,pager,wall,orbits);
    layout.append(rail,panel,center,right,dialog);
    document.getElementById("content-holder").replaceChildren(layout);
    refresh().catch(msg);
}
module.exports={render};
