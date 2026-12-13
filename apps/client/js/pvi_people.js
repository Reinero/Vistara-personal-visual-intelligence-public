"use strict";
const {element,button,select,get,homeUrl}=require("./pvi_browse.js");
const router=require("./router.js");
const {call}=require("./pvi_workstation.js");
const uri=require("./util/uri.js");
const {monitorNodeRemoval}=require("./util/views.js");
const {galleryControls,watchContinuation}=require("./vistara_gallery_controls.js");
const {choose}=require("./pvi_people_import.js");
const {installHomeSearch}=require("./pvi_home_search.js");

function portrait(id){
    return element("img","",{src:"/api/pvi/portrait/"+id,alt:"",loading:"lazy"});
}
function title(g){return g.name||(g.saved?"匿名暂存 ":"候选组 ")+g.key.slice(0,8);}
function render(layout,panel,expand,ctx,galleryState){
    layout.classList.add("people-layout");
    const pendingPortraits=new Map();
    const portraits=new IntersectionObserver(entries=>{
        for(const {target,isIntersecting} of entries){
            if(!isIntersecting||!target.isConnected)continue;
            const entry=pendingPortraits.get(target);
            if(!entry)continue;
            entry.image.src="/api/pvi/portrait/"+entry.face;
            portraits.unobserve(target);
            pendingPortraits.delete(target);
        }
    },{rootMargin:"160px"});
    function observePortrait(tile,face){
        const image=tile.querySelector("img");
        if(!image||image.hasAttribute("src")||pendingPortraits.has(tile))return;
        pendingPortraits.set(tile,{image,face});
        portraits.observe(tile);
    }
    function discardDetachedPortraits(){
        for(const tile of pendingPortraits.keys()){
            if(tile.isConnected)continue;
            portraits.unobserve(tile);
            pendingPortraits.delete(tile);
        }
    }
    const center=element("section","",{class:"people-center","aria-label":"人物浏览"});
    const right=element("aside","",{class:"people-right","aria-label":"选中组的整图"});
    const dialog=element("dialog","",{class:"people-dialog"});
    const photoWall=element("div","",{class:"people-photo-wall","aria-label":"人物图库"});
    const photoControls=element("div","",{class:"people-photo-controls"});
    const {modes,sizeLabel}=galleryControls(photoWall,{scrollRoot:photoWall,tileSelector:".people-photo-tile"});
    const {folderScopes,mountFolderScope,galleryOrdering,gallerySections}=require("./pvi_library.js");
    const fileStatus=element("small","",{role:"status"});
    const fileTransfer=require("./pvi_file_transfer.js");
    fileTransfer.attach(photoWall,()=>folderScopes(galleryState),fileStatus,
        ()=>galleryState.folder_scope_empty,true);
    photoControls.append(fileStatus);
    const orderHost=element("div","",{class:"people-photo-order"});
    photoControls.append(orderHost,modes,sizeLabel);
    function installOrder(resume){
        orderHost.replaceChildren();
        galleryOrdering(orderHost,galleryState,(change,focus)=>{
            Object.assign(galleryState,change);
            installOrder(focus&&focus.galleryOrderFocus);
            photoKey="";
            if(state)show(state.groups.find(g=>g.key===selected));
        },resume);
    }
    const filtered=()=>Boolean(galleryState.presence||galleryState.folder_scope_empty||folderScopes(galleryState).length||
        (galleryState.terms&&galleryState.terms!=="[]"));
    const ordered=()=>Boolean(filtered()||(galleryState.sort_keys||[]).length||
        galleryState.group_by&&galleryState.group_by!=="none");

    const wall=element("div","",{class:"people-wall",tabindex:"0","aria-label":"人脸墙"});
    const groupSuggestions=element("datalist","",{id:"people-group-suggestions"});
    const hoverCard=element("div","",{class:"people-face-hover",hidden:true});
    const hoverMedia=element("div","",{class:"people-face-hover-media"});
    const hoverThumb=element("button","",{type:"button",class:"people-face-thumb","aria-label":"查看人物比较"});
    const hoverImg=element("img","",{alt:""});
    const hoverExt=element("span","",{class:"people-face-ext",hidden:true});
    hoverThumb.append(hoverImg,hoverExt);
    const hoverAdd=element("button","+",{type:"button",class:"people-face-add","aria-label":"加入或对比人物组",title:"加入或对比人物组"});
    const hoverRemove=element("button","×",{type:"button",class:"people-face-remove","aria-label":"移出人物组或关闭",title:"移出人物组或关闭"});
    hoverMedia.append(hoverAdd,hoverRemove,hoverThumb);
    const hoverForm=element("form","",{class:"people-face-hover-form"});
    const hoverScope=element("small","",{class:"people-hover-scope",hidden:true});
    const hoverInput=element("input","",{type:"text",class:"people-face-input",placeholder:"这是谁?",maxlength:"120",list:"people-group-suggestions","aria-label":"这是谁？输入人物名称以归类人物组"});
    const hoverActions=element("div","",{class:"people-face-hover-actions"});
    const hoverConfirm=element("button","✓",{type:"submit",class:"people-face-confirm","aria-label":"确认归类",title:"确认归类"});
    const hoverSkip=element("button","⊘",{type:"button",class:"people-face-skip","aria-label":"跳过或忽略此人像",title:"跳过 / 忽略"});
    hoverActions.append(hoverConfirm,hoverSkip);
    hoverForm.append(hoverScope,hoverInput,hoverActions);
    hoverCard.append(hoverMedia,hoverForm);
    const orbits=element("div","",{class:"people-orbits",tabindex:"0","aria-label":"全部人脸的聚类分布"});
    const header=element("header"), heading=element("h1","人物图库"), status=element("p","",{role:"status"});
    const saveSelected=button("命名并保存",()=>{
        const group=state&&state.groups.find(item=>item.key===selected);
        if(group)nameGroup(group);
    });
    saveSelected.hidden=true;
    const tree=element("div","",{class:"people-tree"});
    const branch=text=>{
        const d=element("details"),label=element("summary",text),list=element("div");
        const icon=element("i","",{class:"fa fa-eye","aria-hidden":"true"});
        label.className="people-visibility";
        label.prepend(icon);
        label.title="隐藏"+text;
        d.open=true;
        d.append(label,list);tree.append(d);
        d.addEventListener("toggle",()=>{
            icon.className=d.open?"fa fa-eye":"fa fa-eye-slash";
            label.title=(d.open?"隐藏":"显示")+text;
            if(state&&view==="distribution"&&!orbits.hidden)show(state.groups.find(g=>g.key===selected));
        });
        return list;
    };
    const saved=branch("已保存的人物组"),pending=branch("待整理聚类组");
    const controls=element("div","",{class:"people-controls"});
    const algo=select("聚类算法",{tree:"完全链接",hdb:"HDBSCAN"},"tree");
    const level=element("input","",{type:"range",min:"0",step:"1","aria-label":"聚类粒度"});
    const grain=element("label","聚类粒度 "),stepText=element("span");grain.append(stepText,level);
    const msg=e=>{status.textContent=e.message;};
    const restored=ctx.state.peopleBrowse||{};
    const search=element("div","",{class:"pvi-library-search"});
    const form=element("form","",{class:"pvi-lib-search"});
    const draft=element("input","",{type:"text"});
    const conditions=element("div","",{class:"pvi-library-result-bar"});
    const scope=element("div","",{class:"pvi-library-scope"});
    function applyFilters(change){
        const next=Object.assign({},galleryState,change,{person:undefined,offset:0});
        router.show(homeUrl(next),{peopleBrowse:browseState()});
    }
    mountFolderScope(scope,galleryState,applyFilters,status);
    form.append(expand,scope,draft,element("button","搜索",{type:"submit"}));
    search.append(form,conditions);
    installHomeSearch(search,form,draft,galleryState,applyFilters,()=>null,conditions,null);
    form.prepend(expand,scope);
    let mode=/^(standard|hdb|step-\d+)$/.test(restored.mode)?restored.mode:"standard";
    let view=["faces","distribution"].includes(restored.view)?restored.view:"originals";
    let state,lastTree=mode==="hdb"?"standard":mode,selected=restored.group||null,sequence=0;
    let orbitKey="",appliedMode="standard",dragTimer;
    let returnAsset=ctx.state.selectedAsset;
    let photoKey="",photoGrid=null,loadedIndexedGroup=null,lastFaceGroup=null;
    const photoBatchSize=42;
    let after=-1;
    const pageHistory=[];
    const nodes=new Map(), assets=new Map(), faceMeta=new Map();
    let hoverGroup=null, hoverFace=null, hoverAnchor=null, hoverTimer=null, hoverBusy=false, dismissedTile=null, pointerSuppressed=false;
    function setHoverBusy(busy){
        hoverBusy=busy;
        hoverInput.disabled=busy;
        hoverConfirm.disabled=busy||!hoverInput.value.trim();
        hoverSkip.disabled=busy;
        hoverAdd.disabled=busy;
        hoverRemove.disabled=busy;
    }
    function hideHover(force=false){
        clearTimeout(hoverTimer);
        if(!force&&(hoverBusy||hoverCard.contains(document.activeElement)))return;
        if(force&&hoverAnchor){
            dismissedTile=hoverAnchor;
            pointerSuppressed=true;
        }
        hoverCard.hidden=true;
        if(hoverAnchor)hoverAnchor.setAttribute("aria-expanded","false");
        hoverFace=null;
        hoverGroup=null;
        hoverAnchor=null;
    }
    function positionHover(){
        if(!hoverAnchor||!hoverAnchor.isConnected||hoverAnchor.hidden
            ||(orbits.contains(hoverAnchor)?orbits.hidden:wall.hidden)){hideHover(true);return;}
        const rect=hoverAnchor.getBoundingClientRect();
        const cardW=Math.min(Math.max(rect.width+8,168),innerWidth-16);
        const left=Math.max(8,Math.min(rect.left-4,innerWidth-cardW-8));
        const imgBox=hoverAnchor.querySelector("img");
        const imgH=imgBox?Math.max(80,imgBox.getBoundingClientRect().height):Math.max(80,rect.height);
        hoverCard.style.width=cardW+"px";
        hoverCard.style.left=left+"px";
        hoverCard.style.top=Math.max(8,rect.top-4)+"px";
        hoverImg.style.height=imgH+"px";
        hoverCard.hidden=false;
        const cardRect=hoverCard.getBoundingClientRect();
        if(cardRect.bottom>innerHeight-8){
            hoverCard.style.top=Math.max(8,innerHeight-cardRect.height-8)+"px";
        }
    }
    function openHover(tile){
        const id=tile&&tile.dataset.face;
        if(!id||hoverBusy)return;
        clearTimeout(hoverTimer);
        if(hoverFace===id&&!hoverCard.hidden){positionHover();return;}
        const meta=faceMeta.get(id)||{format:"",groupName:"",saved:false,skipped:false};
        if(hoverAnchor&&hoverAnchor!==tile)hoverAnchor.setAttribute("aria-expanded","false");
        hoverFace=id;
        hoverAnchor=tile;
        hoverGroup=tile.dataset.orbitGroup && state.groups.find(group=>group.key===tile.dataset.orbitGroup);
        hoverScope.hidden=!hoverGroup;
        hoverScope.textContent=hoverGroup ? "标记整组 · "+hoverGroup.items.length+" 张人脸" : "";
        hoverAdd.hidden=hoverSkip.hidden=!!hoverGroup;
        hoverInput.placeholder=hoverGroup?"输入整组的人物名称":"这是谁?";
        hoverInput.setAttribute("aria-label",hoverGroup?"输入整组的人物名称":"这是谁？输入人物名称以归类人物组");
        hoverConfirm.setAttribute("aria-label",hoverGroup?"保存整组标记":"确认归类");
        tile.setAttribute("aria-expanded","true");
        hoverImg.src="/api/pvi/portrait/"+id;
        hoverExt.textContent=meta.format||"";
        hoverExt.hidden=!meta.format;
        hoverInput.value=(hoverGroup?hoverGroup.name:meta.groupName)||"";
        hoverConfirm.disabled=!hoverInput.value.trim();
        hoverRemove.title=!hoverGroup&&meta.saved?"移出当前人物组":"关闭";
        positionHover();
    }
    function scheduleHideHover(){
        clearTimeout(hoverTimer);
        hoverTimer=setTimeout(()=>{
            if(!hoverCard.matches(":hover")&&!(hoverAnchor&&hoverAnchor.matches(":hover")))hideHover();
        },60);
    }
    for(const surface of [wall,orbits]){
        surface.addEventListener("keydown",e=>{
            const tile=e.target.closest("button[data-face]");
            if(e.key==="F2"&&tile){
                e.preventDefault();openHover(tile);hoverInput.focus();
            }
        });
        surface.addEventListener("pointerover",e=>{
            if(e.pointerType==="touch"||pointerSuppressed)return;
            const tile=e.target.closest("button[data-face]");
            if(tile&&surface.contains(tile)){
                if(tile===dismissedTile)return;
                dismissedTile=null;
                openHover(tile);
            }
        });
        surface.addEventListener("focusin",e=>{
            const tile=e.target.closest("button[data-face]");
            if(tile&&surface.contains(tile)){
                if(tile===dismissedTile)return;
                dismissedTile=null;
                openHover(tile);
            }
        });
        surface.addEventListener("pointerout",e=>{
            const tile=e.target.closest("button[data-face]");
            if(!tile)return;
            if(e.relatedTarget&&(tile.contains(e.relatedTarget)||hoverCard.contains(e.relatedTarget)))return;
            if(tile===dismissedTile)dismissedTile=null;
            scheduleHideHover();
        });
        surface.addEventListener("scroll",()=>{
            if(hoverCard.hidden)return;
            if(hoverCard.contains(document.activeElement)||hoverBusy)positionHover();
            else hideHover(true);
        },{passive:true});
    }
    layout.addEventListener("pointermove",e=>{
        if(!pointerSuppressed||e.pointerType==="touch")return;
        pointerSuppressed=false;
        const tile=e.target.closest("button[data-face]");
        if(tile&&tile!==dismissedTile&&(wall.contains(tile)||orbits.contains(tile))){
            dismissedTile=null;openHover(tile);
        }
    });
    hoverCard.addEventListener("pointerenter",()=>clearTimeout(hoverTimer));
    hoverCard.addEventListener("pointerleave",e=>{
        if(e.relatedTarget&&hoverAnchor&&hoverAnchor.contains(e.relatedTarget))return;
        scheduleHideHover();
    });
    hoverCard.addEventListener("focusout",()=>{
        setTimeout(()=>{
            if(!hoverCard.contains(document.activeElement)&&!hoverCard.matches(":hover"))hideHover();
        },0);
    });
    hoverCard.addEventListener("keydown",e=>{
        if(e.key==="Escape"){
            e.preventDefault();
            const anchorBtn=hoverAnchor;
            hideHover(true);
            if(anchorBtn&&anchorBtn.isConnected)anchorBtn.focus();
        }
    });
    hoverInput.addEventListener("input",()=>{
        hoverConfirm.disabled=hoverBusy||!hoverInput.value.trim();
    });
    hoverThumb.addEventListener("click",()=>{
        if(!hoverFace||hoverBusy)return;
        const id=hoverFace;
        hideHover(true);
        openFace(id).catch(msg);
    });
    hoverAdd.addEventListener("click",()=>{
        if(!hoverFace||hoverBusy)return;
        const id=hoverFace;
        hideHover(true);
        openFace(id).catch(msg);
    });
    hoverForm.addEventListener("submit",async e=>{
        e.preventDefault();
        const name=hoverInput.value.trim();
        if(!name||!hoverFace||hoverBusy)return;
        const id=hoverFace, group=hoverGroup;
        setHoverBusy(true);
        try{
            if(group)await edit("save-group",{group:group.key,name,mode:appliedMode},state.version);
            else await edit("assign",{face:id,name},state.version);
            hideHover(true);
            status.textContent=(group?"已将整组 "+group.items.length+" 张人脸":"已将人像")+"归类至「"+name+"」";
        }catch(err){msg(err);}
        finally{setHoverBusy(false);}
    });
    hoverSkip.addEventListener("click",async()=>{
        if(!hoverFace||hoverBusy)return;
        const id=hoverFace;
        setHoverBusy(true);
        try{
            await edit("skip",{face:id},state.version);
            hideHover(true);
            status.textContent="已跳过该人像";
        }catch(err){msg(err);}
        finally{setHoverBusy(false);}
    });
    hoverRemove.addEventListener("click",async()=>{
        if(!hoverFace||hoverBusy)return;
        const id=hoverFace, meta=faceMeta.get(id);
        if(!hoverGroup&&meta&&meta.saved){
            setHoverBusy(true);
            try{
                await edit("unassign",{face:id},state.version);
                hideHover(true);
                status.textContent="已移出当前人物组";
            }catch(err){msg(err);}
            finally{setHoverBusy(false);}
        }else{
            const anchorBtn=hoverAnchor;
            hideHover(true);
            if(anchorBtn&&anchorBtn.isConnected)anchorBtn.focus();
        }
    });
    algo.input.value=mode==="hdb"?"hdb":"tree";
    let picked=new Set(), anchor=null, menu=null, selectionEvents=null, pickViews=[], photoGesture=null;
    const dropTargets=new WeakMap();
    let matchedAssets=null,filterKey="",pendingFilter="",filterRun=0,filterController=null;
    const paintPicks=()=>pickViews.forEach(fn=>fn());
    function contextMenu(event, opener, actions, asset){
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
        const actionButton=(label,action)=>button(label,()=>{close(true);action();});
        for(const [label,action] of actions)popup.append(actionButton(label,action));
        if(asset){
            popup.append(actionButton("删除图片文件",()=>require("./pvi_file_delete.js").confirmDelete(asset,opener)));
            const offer=()=>{
                if(!menu||!popup.isConnected)return;
                popup.firstElementChild.after(actionButton("PSD 交互式预览",()=>require("./pvi_psd_preview.js").open(asset,opener)));
            };
            if(opener.dataset.format==="PSD"||/\.psd$/i.test(opener.title))queueMicrotask(offer);
            else if(!opener.dataset.format&&!opener.title)get("post/"+asset,{}).then(info=>{
                if(info.format==="PSD")offer();
            }).catch(()=>{});
        }
        layout.append(popup);
        popup.style.left=Math.max(4,Math.min(event.type==="keydown"?box.left:event.clientX,innerWidth-popup.offsetWidth-4))+"px";
        popup.style.top=Math.max(4,Math.min(event.type==="keydown"?box.bottom:event.clientY,innerHeight-popup.offsetHeight-4))+"px";
        document.addEventListener("pointerdown",outside,true);
        document.addEventListener("keydown",escape,true);
        window.addEventListener("scroll",dismiss,true);
        menu=dismiss;popup.firstElementChild.focus();
    }
    function groupMenu(event, node, g){
        if(!g.saved){
            contextMenu(event,node,[["并入已保存人物组",()=>mergeGroup(g)]]);
            return;
        }
        contextMenu(event,node,[
            ["扩充人物组",()=>openExpansion(g.key)],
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
    function photoSelection(group){
        return {assets:Array.from(picked),group:group?group.key:"",mode:appliedMode,version:state.version};
    }
    async function organizePhotos(selection,target){
        const preview=await call("people_photo_preview",null,selection);
        if(!layout.isConnected)return;
        async function save(fields){
            const result=await call("people_photo_organize",null,Object.assign({},selection,fields));
            if(!target)selected=result.group;
            if(dialog.open)dialog.close();
            picked.clear();anchor=null;
            await refresh();
            status.textContent="已归类 "+selection.assets.length+" 张原图中的所选人脸。";
        }
        if(target&&!preview.ambiguous.length){
            await save({target_group:target.key});
            return;
        }
        const input=element("input","",{type:"text",maxlength:"120","aria-label":"组名"});
        const note=element("p","",{role:"status"});
        const choices={};
        let suggestedGroup=null;
        const fields=element("div","",{class:"people-photo-face-choices"});
        const cancel=button("取消",()=>dialog.close());
        const confirm=button(target?"确认并入":"保存",async()=>{
            confirm.disabled=true;cancel.disabled=true;
            try{
                const group=target||suggestedGroup;
                const options=group?{target_group:group.key}:{name:input.value.trim()};
                await save(Object.assign(options,{choices}));
            }catch(error){
                note.textContent=error.message;
                cancel.disabled=false;check();
            }
        });
        function check(){
            confirm.disabled=cancel.disabled||(!target&&!input.value.trim())||
                preview.ambiguous.some(row=>!choices[row.asset]);
        }
        for(const row of preview.ambiguous){
            const field=element("fieldset"),legend=element("legend","选择这张原图中要归类的人脸");
            const original=element("img","",{src:"/media/"+row.asset+"/thumbnail",alt:"原图缩略图"});
            const buttons=element("div");
            row.faces.forEach((face,index)=>{
                const option=button("",()=>{
                    choices[row.asset]=face;
                    for(const item of buttons.children)item.setAttribute("aria-pressed",String(item===option));
                    check();
                },"第 "+(index+1)+" 张人脸");
                option.setAttribute("aria-pressed","false");
                option.append(portrait(face));buttons.append(option);
            });
            field.append(legend,original,buttons);fields.append(field);
        }
        const matches=element("div","",{class:"people-group-name-matches","aria-label":"已保存人物组候选"});
        input.autocomplete="off";
        let request=0;
        input.oninput=async()=>{
            suggestedGroup=null;
            check();
            const ticket=++request,q=input.value.trim();
            matches.replaceChildren();
            note.textContent="";
            if(!q||target)return;
            try{
                const {items}=await get("pvi/people-group-names",{q,identities:true},{noProgress:true});
                if(ticket!==request||!input.isConnected)return;
                const duplicateNames=new Set(items.filter((group,i)=>items.findIndex(g=>g.name===group.name)!==i).map(g=>g.name));
                matches.replaceChildren(...items.map(group=>button(
                    duplicateNames.has(group.name)?group.name+" · "+group.key.slice(0,8):group.name,()=>{
                    request++;
                    suggestedGroup=group;
                    input.value=group.name;
                    matches.replaceChildren();
                    note.textContent="保存后并入「"+group.name+"」";
                    input.focus();check();
                })));
                if(items.some(group=>group.name===q))note.textContent="保存后并入「"+q+"」";
            }catch(error){if(ticket===request)note.textContent=error.message;}
        };
        dialog.replaceChildren(element("h2",target?"并入「"+title(target)+"」":"命名并保存人物组"),
            element("p","已选 "+selection.assets.length+" 张原图。"));
        if(!target)dialog.append(input,matches);
        dialog.append(fields,note,confirm,cancel);
        check();dialog.showModal();
        if(!target)input.focus();
    }
    function groupDrop(node,group){
        node.dataset.photoDropTarget="";
        dropTargets.set(node,group);
    }
    function removePhotos(selection,group){
        const feedback=element("p","",{role:"alert"});
        const cancel=button("取消",()=>dialog.close());
        const operation=crypto.randomUUID();
        const confirm=button("确认移出",async()=>{
            confirm.disabled=cancel.disabled=true;
            feedback.textContent="";
            let result;
            try{
                result=await call("people_photo_remove",null,selection,{},operation);
            }catch(error){
                feedback.textContent=error.message;confirm.disabled=cancel.disabled=false;
                return;
            }
            dialog.close();
            picked.clear();anchor=null;
            await refresh(-1).catch(msg);
            status.textContent="已从「"+title(group)+"」移出 "+result.removed_photos+" 张原图中的 "+
                result.removed_faces+" 张人脸。可撤销本次操作。";
        });
        const cancelWhileSaving=event=>{if(cancel.disabled)event.preventDefault();};
        dialog.addEventListener("cancel",cancelWhileSaving);
        dialog.addEventListener("close",()=>{
            dialog.removeEventListener("cancel",cancelWhileSaving);
            dialog.removeAttribute("aria-label");
        },{once:true});
        dialog.setAttribute("aria-label","移出已保存人物组");
        dialog.replaceChildren(element("h2","移出已保存人物组"),
            element("p","将 "+selection.assets.length+" 张原图中属于「"+title(group)+"」的人脸移回待整理。"),
            feedback,confirm,cancel);
        dialog.showModal();
        cancel.focus();
    }
    function selectOriginals(photos, g){
        const selector="a[data-asset]";
        const tiles=()=>Array.from(photos.querySelectorAll(selector));
        const viewportNode=photos.closest(".people-photo-wall")||right;
        const on=(name,handler,capture=false)=>photos.addEventListener(name,handler,{capture,signal:selectionEvents.signal});
        const selectedCount=element("small","",{role:"status",class:"people-selection-count"});
        photos.before(selectedCount);
        pickViews.push(()=>{
            for(const a of tiles())a.classList.toggle("is-picked",picked.has(a.dataset.asset));
            selectedCount.textContent=picked.size?"已选 "+picked.size+" 张":"单击勾选 · Shift 连选 · 双击看图";
        });
        const move=event=>{
            const a=event.target.closest(selector), aid=a&&a.dataset.asset;
            if(event.type==="keydown" && event.key!=="ContextMenu" && !(event.shiftKey&&event.key==="F10"))return;
            if(aid&&!picked.has(aid)){picked=new Set([aid]);anchor=aid;paintPicks();}
            if(!picked.size)return;
            const selection=photoSelection(g);
            const actions=[["命名并保存人物组",()=>organizePhotos(selection).catch(msg)]];
            if(a)actions.unshift(["打开图片",()=>a.click()]);
            if(a)for(const [label,mode] of [["复制","copy"],["剪切","cut"]]){
                actions.push([label,()=>fileTransfer.pick(a,aid,mode).catch(msg)]);
            }
            const target=fileTransfer.destination(a||photos);
            if(target)actions.push(["粘贴到 "+target.name,()=>fileTransfer.paste(target).catch(msg)]);
            if(g&&g.saved&&view==="originals")actions.push(["移出已保存人物组",()=>removePhotos(selection,g)]);
            if(g&&g.saved&&g.name)actions.push(["按聚类组移动文件",()=>moveFiles(g,selection.assets).catch(msg)]);
            contextMenu(event,a||tiles()[0],actions,aid);
        };
        on("contextmenu",move);on("keydown",move);
        let drag=null, suppress=false;
        on("click",e=>{
            const a=e.target.closest(selector);
            if(!a)return;
            if(e.detail===0)return;
            e.preventDefault();e.stopImmediatePropagation();
            if(suppress||e.detail>1)return;
            const id=a.dataset.asset, key=e.ctrlKey||e.metaKey;
            if(e.shiftKey&&anchor){
                const items=tiles();
                const start=items.findIndex(item=>item.dataset.asset===anchor), end=items.indexOf(a);
                if(!key)picked.clear();
                for(const item of items.slice(Math.min(start,end),Math.max(start,end)+1))picked.add(item.dataset.asset);
            }else{
                if(picked.has(id))picked.delete(id);else picked.add(id);
                anchor=id;
            }
            paintPicks();
        },true);
        on("dblclick",event=>{
            const a=event.target.closest(selector);
            if(!a||event.shiftKey||event.ctrlKey||event.metaKey)return;
            event.preventDefault();a.click();
        });
        on("dragstart",event=>event.preventDefault());
        const stopPhoto=event=>{
            const gesture=photoGesture;
            if(!gesture||(event&&gesture.id!==event.pointerId))return;
            photoGesture=null;
            if(gesture.target)gesture.target.classList.remove("is-drop-target");
            if(gesture.badge)gesture.badge.remove();
            if(gesture.selection){
                suppress=true;
                setTimeout(()=>{suppress=false;},0);
            }
            if((event&&event.type)==="pointerup"&&gesture.selection){
                const target=targetAt(event);
                if(target)organizePhotos(gesture.selection,dropTargets.get(target)).catch(msg);
            }
        };
        const targetAt=event=>{
            const node=document.elementFromPoint(event.clientX,event.clientY);
            return node&&node.closest("[data-photo-drop-target]");
        };
        on("lostpointercapture",stopPhoto);
        selectionEvents.signal.addEventListener("abort",()=>stopPhoto(),{once:true});
        on("pointerdown",e=>{
            if(e.button!==0||e.pointerType==="touch")return;
            const tile=e.target.closest(selector);
            if(tile){
                photoGesture={id:e.pointerId,tile,x:e.clientX,y:e.clientY};
                // Capture on the link so an ordinary click continues to target the image tile.
                tile.setPointerCapture(e.pointerId);
                return;
            }
            drag={id:e.pointerId,x:e.clientX,y:e.clientY,base:e.ctrlKey?new Set(picked):new Set()};
        });
        on("pointermove",e=>{
            const gesture=photoGesture;
            if(gesture&&gesture.id===e.pointerId){
                if(!(e.buttons&1)){stopPhoto(e);return;}
                if(!gesture.selection){
                    if(Math.hypot(e.clientX-gesture.x,e.clientY-gesture.y)<6)return;
                    const asset=gesture.tile.dataset.asset;
                    if(!picked.has(asset)){picked=new Set([asset]);anchor=asset;paintPicks();}
                    gesture.selection=photoSelection(g);
                    gesture.badge=element("div",picked.size+" 张原图",{class:"people-photo-drag-badge","aria-hidden":"true"});
                    layout.append(gesture.badge);
                }
                Object.assign(gesture.badge.style,{left:e.clientX+"px",top:e.clientY+"px"});
                const target=targetAt(e);
                if(target!==gesture.target){
                    if(gesture.target)gesture.target.classList.remove("is-drop-target");
                    gesture.target=target;
                    if(target)target.classList.add("is-drop-target");
                }
                return;
            }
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
            for(const a of tiles()){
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
        on("pointerup",event=>{stopPhoto(event);finish();});
        on("pointercancel",event=>{stopPhoto(event);finish();});
        selectionEvents.signal.addEventListener("abort",finish,{once:true});
        paintPicks();
    }
    async function refresh(pageAfter=after){
        if(!layout.isConnected)return;
        const request=++sequence,requestedMode=mode;
        const data=await get("pvi/people",{mode:requestedMode,membership_only:view!=="distribution",group:selected||"",after:pageAfter,page_version:state?state.version:""});
        if(request!==sequence||!layout.isConnected)return;
        while(photoGesture){
            await new Promise(resolve=>setTimeout(resolve,120));
            if(request!==sequence||!layout.isConnected)return;
        }
        const prior=state&&state.faces;
        state=data;appliedMode=requestedMode;
        // A group selection never rebuilds the wall. Even a grain/algorithm request
        // only changes it when the ordered visible observations actually changed.
        if(!prior||prior.length!==data.faces.length||prior.some((f,i)=>f.id!==data.faces[i].id)){
            const top=wall.scrollTop;
            nodes.clear();assets.clear();orbitKey="";
            for(const f of data.faces){
                assets.set(f.id,f.asset);
            }
            wall.replaceChildren();wall.scrollTop=top;
        }
        faceMeta.clear();
        const savedByFace=new Map(), skippedSet=new Set(data.skipped||[]);
        const suggestionNames=[...(data.suggestions||[])];
        for(const g of data.groups){
            if(g.saved){
                if(g.name&&!suggestionNames.includes(g.name))suggestionNames.push(g.name);
                for(const fid of g.items)savedByFace.set(fid,{key:g.key,name:g.name});
            }
        }
        groupSuggestions.replaceChildren(...suggestionNames.map(n=>element("option","",{value:n})));
        for(const f of data.faces){
            const assigned=savedByFace.get(f.id)||f.assignment;
            const isSkipped=skippedSet.has(f.id);
            const meta={
                format:f.format||"",
                groupKey:assigned?assigned.key:"",
                groupName:assigned?assigned.name:"",
                saved:Boolean(assigned),
                skipped:isSkipped,
            };
            faceMeta.set(f.id,meta);
            const node=nodes.get(f.id);
            if(node){
                node.dataset.saved=meta.saved?"1":"";
                node.dataset.skipped=meta.skipped?"1":"";
                const lbl=node.querySelector(".people-face-label");
                if(lbl)lbl.textContent=meta.groupName||(meta.saved?"匿名暂存":meta.skipped?"已跳过":"");
            }
        }
        pager.hidden=!data.indexed_page;
        pending.parentElement.hidden=Boolean(data.indexed_page);algo.wrapper.hidden=Boolean(data.indexed_page);
        batchButton.hidden=false;
        if(data.indexed_page){
            saved.replaceChildren(...(data.saved_groups||[]).map(group=>{
                const b=button(title(group)+" · "+group.size,()=>{
                    selectIndexedGroup(selected===group.key?null:group.key);
                });
                b.dataset.group=group.key;
                groupDrop(b,group);
                const menu=e=>contextMenu(e,b,[["扩充人物组",()=>openExpansion(group.key)]]);
                b.addEventListener("contextmenu",menu);
                b.addEventListener("keydown",menu);
                return b;
            }));
            if(data.after!==pageAfter)pageHistory.length=0;
            if(data.after!==after||loadedIndexedGroup!==selected)wall.scrollTop=0;
            loadedIndexedGroup=selected;
            after=data.after;
            previousPage.disabled=pageHistory.length===0;
            nextPage.disabled=data.next_after===null;
            if(view==="distribution")view="originals";
            show(data.groups.find(g=>g.key===selected));
        }else{
            for(const [list,isSaved] of [[saved,true],[pending,false]]){
                const groups=data.groups.filter(g=>Boolean(g.saved)===isSaved);
                list.replaceChildren();
                let offset=0;
                const more=button("加载更多人物组",append);
                function append(){
                    more.remove();
                    const fragment=document.createDocumentFragment();
                    const previews=[];
                    for(const g of groups.slice(offset,offset+64)){
                        const b=button("",()=>pick(selected===g.key?null:g),title(g));b.dataset.group=g.key;
                        b.append(element("img","",{alt:""}),element("span",title(g)),element("small",String(g.items.length)));
                        if(g.rep||g.items.length===1)observePortrait(b,g.rep||g.items[0]);
                        else previews.push([g.key,b]);
                        if(!g.saved||g.name){
                            b.addEventListener("contextmenu",e=>groupMenu(e,b,g));
                            b.addEventListener("keydown",e=>groupMenu(e,b,g));
                        }
                        if(g.saved&&!g.name){
                            const menu=e=>contextMenu(e,b,[["扩充人物组",()=>openExpansion(g.key)]]);
                            b.addEventListener("contextmenu",menu);
                            b.addEventListener("keydown",menu);
                        }
                        if(g.saved)groupDrop(b,g);
                        b.setAttribute("aria-pressed",String(g.key===selected));
                        fragment.append(b);
                    }
                    offset+=64;
                    list.append(fragment);
                    if(offset<groups.length)list.append(more);
                    if(previews.length)get("pvi/people-representatives",{
                        mode:requestedMode,version:data.version,keys:previews.map(x=>x[0]).join(",")
                    },{noProgress:true}).then(reps=>{
                        if(state!==data||!layout.isConnected)return;
                        for(const [key,tile] of previews)if(reps[key]&&tile.isConnected)observePortrait(tile,reps[key]);
                    }).catch(()=>{});
                }
                append();
                if(!groups.length)list.append(element("small",isSaved?"尚无保存组":"没有待整理组"));
            }
            show(data.groups.find(g=>g.key===selected));
            level.max=data.steps;
            if(requestedMode===mode)level.value=data.step;
            stepText.textContent=level.value+" / "+data.steps+(data.max_complete_distance?" · 上限为粗分组阈值":"");
        }
        discardDetachedPortraits();
        grain.hidden=Boolean(data.indexed_page)||algo.input.value==="hdb";
        level.disabled=grain.hidden||!data.steps;
        undo.disabled=!data.canUndo;
        paintProgress(data);
        newResults.hidden=true;
        scheduleStatus();
    }
    const newResults=button("有新结果，更新人物页",()=>refresh().catch(msg));
    newResults.hidden=true;
    let statusRequest,statusTimer;
    function scheduleStatus(){
        clearTimeout(statusTimer);
        if(document.hidden||!layout.isConnected){
            if(statusRequest)statusRequest.abort();
        }else if(!statusRequest){
            statusTimer=setTimeout(checkStatus,4000);
        }
    }
    async function checkStatus(){
        if(document.hidden||!layout.isConnected)return;
        const revision=sequence;
        try{
            statusRequest=get("pvi/people-status",{},{noProgress:true});
            const data=await statusRequest;
            if(revision===sequence&&layout.isConnected&&!document.hidden&&state){
                paintProgress(data);
                newResults.hidden=JSON.stringify(data.published_revision)===JSON.stringify(state.published_revision);
            }
        }catch(_){ /* Retry progress independently of the current gallery. */ }
        finally{statusRequest=null;scheduleStatus();}
    }
    document.addEventListener("visibilitychange",scheduleStatus);
    monitorNodeRemoval(layout,()=>{
        document.removeEventListener("visibilitychange",scheduleStatus);
        clearTimeout(statusTimer);
        clearTimeout(dragTimer);
        clearTimeout(hoverTimer);
        if(statusRequest)statusRequest.abort();
        if(filterController)filterController.abort();
        if(selectionEvents)selectionEvents.abort();
        if(menu)menu();
        portraits.disconnect();
        pendingPortraits.clear();
    });
    function faceTile(f){
        const b=button("",event=>{
            if(event.pointerType==="touch"){openHover(b);return;}
            openFace(f.id).catch(msg);
        },"查看人物 "+f.id);
        b.setAttribute("aria-keyshortcuts","F2");
        b.setAttribute("aria-expanded","false");
        b.dataset.face=f.id;b.dataset.asset=f.asset;
        const media=element("span","",{class:"people-face-thumb"});
        media.append(element("img","",{alt:"",loading:"lazy"}));
        if(f.format)media.append(element("span",f.format,{class:"people-face-ext"}));
        b.append(media,element("span","",{class:"people-face-label"}));
        nodes.set(f.id,b);return b;
    }
    function paintProgress(data){
        const job=data.job,ingest=data.ingest;
        const importing=ingest&&["QUEUED","RUNNING"].includes(ingest.state);
        const running=job&&["QUEUED","RUNNING"].includes(job.state);
        if(importing||running){
            status.textContent=importing?"正在入库…":"正在扫描人物… 已处理 "+(job.counts.scanned||0)+" 张";

        }else if(ingest&&["FAILED","PARTIAL","CANCELLED"].includes(ingest.state)){
            status.textContent="入库"+ingest.state+"，请到 Tags 查看批次。";
        }else if(job){
            status.textContent=job.state==="SUCCEEDED"?"最近扫描 "+(job.counts.scanned||0)+" 张 · 新增 "+(job.counts.faces||0)+" 个人物 · 复用 "+(job.counts.reused||0)+" 张":
                (job.error&&job.error.message)||("扫描 "+job.state);
        }else status.textContent=state.faces.length?"":"从「导入并扫描图片」选择原图，或扫描已入库图片。";
        batchButton.disabled=Boolean(importing||running);
    }
    function drawOrbits(selectedGroup){
        const showSaved=saved.parentElement.open,showPending=pending.parentElement.open;
        const key=JSON.stringify([state.version,appliedMode,selectedGroup&&selectedGroup.key,filterKey,showSaved,showPending]);
        if(key===orbitKey)return;
        const groups=(selectedGroup?[selectedGroup]:state.groups).filter(g=>g.saved?showSaved:showPending);
        let offset=0;
        const more=button("加载更多分布图",append);
        function append(){
            more.remove();
            const fragment=document.createDocumentFragment();
            while(offset<groups.length&&fragment.childElementCount<24){
                const g=groups[offset++];
                const count=matchedAssets?g.items.filter(id=>matchedAssets.has(assets.get(id))).length:g.items.length;
                if(!count)continue;
                const plot=require("./pvi_people_orbits.js").pack(g);
                const card=element("section","",{class:"people-cluster","aria-label":title(g)});
                const label=button(title(g)+" · "+count,()=>pick(selected===g.key?null:g));
                label.setAttribute("aria-pressed",String(selected===g.key));
                const viewport=element("div","",{class:"orbit-viewport"});
                const plane=element("div","",{class:"orbit-plane"});
                plane.style.width=plot.side+"px";
                for(const p of plot.points){
                    if(matchedAssets&&!matchedAssets.has(assets.get(p.id)))continue;
                    const rep=p.id===g.rep;
                    const tip=(rep?"代表头像":"距代表 "+p.d.toFixed(4))+" · "+p.id;
                    const b=button("",event=>{
                        if(event.pointerType==="touch"){openHover(b);return;}
                        openFace(p.id).catch(msg);
                    },tip);
                    b.setAttribute("aria-keyshortcuts","F2");
                    b.setAttribute("aria-expanded","false");
                    b.className=rep?"orbit-face is-center":"orbit-face";
                    b.dataset.face=p.id;b.dataset.orbitGroup=g.key;b.dataset.distance=String(p.d);
                    const percent=v=>(100*v/plot.side)+"%";
                    Object.assign(b.style,{left:percent(plot.side/2+p.x-p.size/2),top:percent(plot.side/2+p.y-p.size/2),
                        width:percent(p.size),height:percent(p.size)});
                    b.append(portrait(p.id));plane.append(b);
                }
                viewport.append(plane);card.append(label,viewport);fragment.append(card);
            }
            orbits.append(fragment);
            if(offset<groups.length)orbits.append(more);
        }
        orbits.replaceChildren();append();
        if(!orbits.childElementCount)orbits.append(element("p","没有匹配的人脸。"));
        orbits.scrollTop=0;orbitKey=key;orbits.dataset.mode=appliedMode;
    }
    function browseState(){
        return {view,mode:state?appliedMode:mode,group:selected,
            sort_keys:galleryState.sort_keys||[],group_by:galleryState.group_by||"none",
            terms:galleryState.terms,presence:galleryState.presence,source:galleryState.source,match:galleryState.mode,
            folder_scopes:folderScopes(galleryState),folder_scope_empty:Boolean(galleryState.folder_scope_empty),recursive:galleryState.recursive};
    }
    function imageLink(asset,attributes){
        const href=uri.formatClientLink("post",asset,{people:JSON.stringify(browseState())});
        const link=element("a","",Object.assign({href},attributes));
        link.addEventListener("click",()=>{
            ctx.state.peopleBrowse=browseState();
            ctx.state.selectedAsset=asset;
        });
        return link;
    }
    function originalLink(asset,count){
        const a=imageLink(asset,{"aria-label":"双击打开原图，含 "+count+" 个人物","draggable":"false"});
        a.dataset.asset=asset;
        const image=element("img","",{src:"/media/"+asset+"/thumbnail",alt:"",loading:"lazy",draggable:"false"});
        a.classList.add("people-photo-tile");
        function ratio(){
            if(image.naturalWidth&&image.naturalHeight){
                a.style.setProperty("--tile-ratio",Math.min(8,Math.max(.1,image.naturalWidth/image.naturalHeight)));
            }
        }
        if(image.complete)ratio();
        else image.addEventListener("load",ratio,{once:true});
        a.append(image);
        if(count>1)a.append(element("small",count+" 个人物"));
        return a;
    }
    function assetCounts(ids){
        const counts=new Map();
        for(const id of ids){
            const asset=assets.get(id);
            if(asset)counts.set(asset,(counts.get(asset)||0)+1);
        }
        return counts;
    }
    function pick(g){
        show(g);
        if(!panel.hidden&&matchMedia("(max-width: 800px)").matches){
            panel.querySelector(".vistara-sidebar-header button").click();
        }
    }
    function selectIndexedGroup(key){
        selected=key;
        pageHistory.length=0;
        picked.clear();anchor=null;
        refresh(-1).catch(error=>{
            if(selected===key){
                selected=loadedIndexedGroup;
                show(state.groups.find(g=>g.key===selected));
                msg(error);
            }
        });
    }
    function orderedOriginals(g,counts){
        const selection=browseState();
        const key=JSON.stringify([selection,state.version]);
        if(photoKey===key){
            if(photoGrid)enableSelection(photoGrid,g);
            return;
        }
        photoKey=key;
        photoWall.replaceChildren();
        photoWall.scrollTop=0;
        const grid=element("div","",{class:"people-originals people-originals-gallery"});
        photoGrid=grid;
        const earlier=button("加载前面的图片",()=>load(first-photoBatchSize,true));
        earlier.hidden=true;
        const sentinel=element("button","继续加载图片",{type:"button",hidden:"",class:"people-photo-continue"});
        const hint=element("small","",{role:"status"});
        let first=0,next=0,total=0,busy=false,foldedPages=0;
        const groupMode=selection.group_by==="none"?null:selection.group_by;
        const grouped=gallerySections(grid,"people",groupMode,()=>{foldedPages=0;queueMicrotask(arm);});
        const watch=watchContinuation(sentinel,()=>load(next));
        function arm(){
            const tail=grid.lastElementChild;
            const folded=groupMode&&tail&&tail.querySelector(".vistara-gallery-group-images[hidden]");
            const more=next<total;
            watch(more&&(!folded||foldedPages<8));
            sentinel.hidden=!more;
        }
        sentinel.onclick=()=>load(next);
        if(g&&state.indexed_page)photoWall.prepend(button("返回全部人物",()=>selectIndexedGroup(null)));
        photoWall.append(earlier,grid,sentinel,hint);
        function current(){return layout.isConnected&&photoKey===key&&view==="originals";}
        async function load(offset, prepend=false, initial=false){
            if(busy||!current())return;
            busy=true;
            watch(false);
            hint.textContent="正在读取原图…";
            try{
                const reply=await get("pvi/people-ordered",{
                    state:JSON.stringify(selection), offset, resume:initial?returnAsset:undefined,
                });
                if(!current())return;
                const oldHeight=photoWall.scrollHeight;
                const tail=grid.lastElementChild;
                grouped.add(reply.items,prepend,initial?returnAsset:null,(target,rows)=>{
                    const batch=element("div","",{class:"pvi-tile-batch people-photo-batch"});
                    for(const row of rows){
                        counts.set(row.id,row.faceCount);
                        const tile=originalLink(row.id,row.faceCount);
                        tile.title=row.displayName;
                        tile.dataset.format=row.format||"";
                        batch.append(tile);
                    }
                    if(prepend)target.prepend(batch);
                    else target.append(batch);
                });
                foldedPages=groupMode&&tail&&tail===grid.lastElementChild
                    &&tail.querySelector(".vistara-gallery-group-images[hidden]")?foldedPages+1:0;
                total=reply.total_count;
                if(initial||prepend)first=reply.offset;
                if(!prepend)next=reply.offset+reply.limit;
                earlier.hidden=first===0;
                heading.textContent=(g?title(g):"人物图库")+" · "+total+" 张原图";
                hint.textContent=total?"":"暂无可浏览的人物原图。";
                if(prepend)photoWall.scrollTop+=photoWall.scrollHeight-oldHeight;
                if(!photoGesture)enableSelection(grid,g);
                if(initial)focusOriginal(grid);
                sentinel.onclick=()=>load(next);
                arm();
            }catch(error){
                if(current()){
                    hint.textContent=error.message;
                    sentinel.hidden=false;
                    sentinel.onclick=()=>load(offset,prepend,initial);
                }
            }finally{
                busy=false;
            }
        }
        load(0,false,true);
    }
    async function filterFaces(key, candidates, selection){
        const request=++filterRun;
        pendingFilter=key;
        const controller=new AbortController();
        filterController=controller;
        const matches=new Set();
        try{
            const state=JSON.parse(selection);
            const batchSize=512;
            for(let i=0;i<candidates.length;i+=batchSize){
                const response=await fetch("/api/pvi/people-match",{
                    method:"POST",
                    headers:{"Content-Type":"application/json"},
                    body:JSON.stringify({state,assets:candidates.slice(i,i+batchSize)}),
                    signal:controller.signal,
                });
                const page=await response.json();
                if(!response.ok)throw Error(page.description||"人物筛选暂不可用。");
                if(!layout.isConnected||request!==filterRun)return;
                for(const asset of page.assets)matches.add(asset);
            }
        }catch(error){
            if(request===filterRun&&layout.isConnected){pendingFilter="";filterController=null;msg(error);}
            return;
        }
        if(request!==filterRun||!layout.isConnected)return;
        matchedAssets=matches;filterKey=key;pendingFilter="";filterController=null;
        show(state.groups.find(group=>group.key===selected));
    }
    function show(g){
        if(state.indexed_page&&selected!==loadedIndexedGroup)return;
        if(selectionEvents)selectionEvents.abort();
        pickViews=[];
        if(selected!==(g?g.key:null)){picked.clear();anchor=null;}
        selected=g?g.key:null;
        if(state.indexed_page)loadedIndexedGroup=selected;
        for(const b of tree.querySelectorAll("button"))b.setAttribute("aria-pressed",String(b.dataset.group===selected));
        const distribution=view==="distribution";
        const browsing=view==="originals";
        if(!browsing&&ordered())photoKey="";
        const faceScope=view==="faces"&&g?new Set(g.items):null;
        if(view==="faces"&&lastFaceGroup!==selected){
            lastFaceGroup=selected;
            wall.scrollTop=0;
        }
        const selection=filtered()&&!browsing?JSON.stringify(browseState()):"";
        const candidates=selection?Array.from(new Set(g
            ?g.items.map(id=>assets.get(id)).filter(Boolean)
            :assets.values())):[];
        const key=selection?JSON.stringify([state.version,after,selection,candidates]):"";
        if(pendingFilter&&pendingFilter!==key){
            pendingFilter="";++filterRun;
            if(filterController){filterController.abort();filterController=null;}
        }
        if(!key){matchedAssets=null;filterKey="";}
        else if(!candidates.length){matchedAssets=new Set();filterKey=key;}
        const waiting=Boolean(key&&key!==filterKey);
        if(waiting&&pendingFilter!==key)filterFaces(key,candidates,selection);
        if(view==="faces"){
            const visible=state.faces.filter(f=>!waiting&&(!faceScope||faceScope.has(f.id))&&(!matchedAssets||matchedAssets.has(f.asset)));
            const top=wall.scrollTop;
            nodes.clear();
            wall.replaceChildren();
            let offset=0;
            const more=button("加载更多人脸",append);
            function append(){
                more.remove();
                for(const f of visible.slice(offset,offset+96)){
                    const tile=faceTile(f),meta=faceMeta.get(f.id);
                    tile.dataset.saved=meta.saved?"1":"0";tile.dataset.skipped=meta.skipped?"1":"0";
                    tile.querySelector(".people-face-label").textContent=meta.groupName||(meta.saved?"匿名暂存":meta.skipped?"已跳过":"");
                    wall.append(tile);observePortrait(tile,f.id);
                }
                offset+=96;
                if(offset<visible.length)wall.append(more);
            }
            append();wall.scrollTop=top;discardDetachedPortraits();
        }
        layout.classList.toggle("people-show-inspector",!browsing);
        photoControls.hidden=!browsing;photoWall.hidden=!browsing;wall.hidden=view!=="faces";orbits.hidden=!distribution;
        right.hidden=browsing;
        pager.hidden=!state.indexed_page||(browsing&&ordered());
        showPhotos.setAttribute("aria-pressed",String(browsing));
        showFaces.setAttribute("aria-pressed",String(view==="faces"));
        display.setAttribute("aria-pressed",String(distribution));
        display.hidden=Boolean(state.indexed_page);
        if(distribution){
            if(waiting){orbits.replaceChildren(element("p","正在筛选…"));orbitKey="";}
            else drawOrbits(g);
        }
        saveSelected.hidden=!g;
        const saveLabel=g&&g.saved?"修改组名":"命名并保存";
        saveSelected.textContent=saveLabel;
        saveSelected.setAttribute("aria-label",saveLabel);
        saveSelected.title=saveLabel;
        if(!hoverCard.hidden&&(!hoverAnchor||!hoverAnchor.isConnected||hoverAnchor.hidden
            ||(orbits.contains(hoverAnchor)?orbits.hidden:wall.hidden)))hideHover(true);
        const displayed=Array.from(distribution&&g?g.items:faceScope||assets.keys())
            .filter(id=>!waiting&&(!matchedAssets||matchedAssets.has(assets.get(id))));
        const counts=assetCounts(browsing&&g?g.items:displayed);
        heading.textContent=browsing
            ? (g?title(g):"人物图库")+" · "+counts.size+" 张原图"
            : (distribution?(g?title(g)+" · ":"")+"聚类分布":faceScope?title(g):"人脸视图")
                +" · "+(waiting?"正在筛选…":displayed.length+" 张人脸");
        if(browsing&&ordered()){
            orderedOriginals(g,counts);
            return;
        }
        if(browsing){
            // Reuse the visible batch on unchanged job refreshes.
            const key=JSON.stringify([selected,appliedMode,Array.from(counts)]);
            if(key!==photoKey){
                photoKey=key;
                photoWall.replaceChildren();
                photoWall.scrollTop=0;
                photoGrid=element("div","",{class:"people-originals people-originals-gallery"});
                const entries=Array.from(counts);
                const resumeIndex=returnAsset?entries.findIndex(([asset])=>asset===returnAsset):-1;
                let loaded=0;
                if(g&&state.indexed_page)photoWall.prepend(button("返回全部人物",()=>selectIndexedGroup(null)));
                if(entries.length){
                    const sentinel=element("div","",{class:"vistara-scroll-sentinel","aria-hidden":"true",hidden:""});
                    photoWall.append(photoGrid,sentinel);
                    const watch=watchContinuation(sentinel,()=>{
                        append();
                        enableSelection(photoGrid,g);
                    });
                    function append(){
                        const next=Math.min(loaded+photoBatchSize,entries.length);
                        const batch=element("div","",{class:"pvi-tile-batch people-photo-batch"});
                        for(const [asset,count] of entries.slice(loaded,next))batch.append(originalLink(asset,count));
                        photoGrid.append(batch);
                        loaded=next;
                        watch(loaded<entries.length);
                    }
                    do{append();}while(loaded<=resumeIndex);
                }
                else photoWall.append(element("p","暂无可浏览的人物原图。"));
            }
            photoWall.querySelectorAll(".people-selection-count").forEach(node=>node.remove());
            enableSelection(photoGrid,g);
            focusOriginal(photoGrid);
            return;
        }
        right.replaceChildren(element("h2",g?title(g):"组内原图"));
        if(!g){
            right.append(element("p","选择左栏的人物组，查看成员原图。"));
            return;
        }
        const groupFaces=g.items.filter(id=>!waiting&&(!matchedAssets||matchedAssets.has(assets.get(id))));
        const originals=assetCounts(groupFaces);
        right.append(element("p",groupFaces.length+" 个人物 · "+originals.size+" 张原图"));
        const photos=element("div","",{class:"people-originals"});
        for(const [asset,count] of originals)photos.append(originalLink(asset,count));
        right.append(photos);
        enableSelection(photos,g);
        if(!waiting)focusOriginal(photos);
    }
    function enableSelection(photos,g){
        if(!photos||photoGesture)return;
        const visible=new Set(Array.from(photos.querySelectorAll("a[data-asset]"),node=>node.dataset.asset));
        if(!visible.size)return;
        if(selectionEvents)selectionEvents.abort();
        pickViews=[];
        const prior=photos.previousElementSibling;
        if(prior&&prior.classList.contains("people-selection-count"))prior.remove();
        picked=new Set(Array.from(picked).filter(asset=>visible.has(asset)));
        if(!visible.has(anchor))anchor=null;
        selectionEvents=new AbortController();
        selectOriginals(photos,g);
    }
    function focusOriginal(photos){
        if(!returnAsset)return;
        const link=Array.from(photos.querySelectorAll("a[data-asset]")).find(node=>node.dataset.asset===returnAsset);
        returnAsset=null;
        if(link){link.focus({preventScroll:true});link.scrollIntoView({block:"nearest"});}
    }
    async function edit(action,args,version){
        try{
            const result=await call("people_edit",null,Object.assign({action,version,mode},args));
            if(result.group)selected=result.group;
            if(state.indexed_page&&result.version)state.version=result.version;
        }finally{
            if(dialog.open)dialog.close();
            await refresh();
        }
    }
    function nameGroup(g){
        const input=element("input","",{"aria-label":"组名",maxlength:"120",autocomplete:"off"});
        input.value=g.name;
        const version=state.version, sourceMode=appliedMode;
        const targets=g.saved?[]:state.groups.filter(group=>group.saved&&group.name);
        const form=element("form","",{class:"people-group-name-form"});
        const matches=element("div","",{class:"people-group-name-matches",hidden:"",role:"group",
            "aria-label":"已保存人物组候选"});
        const feedback=element("small","",{role:"status",hidden:""});
        const save=element("button","保存",{type:"submit"});
        save.disabled=!input.value.trim();
        let target=null;
        input.addEventListener("input",()=>{
            target=null;
            feedback.hidden=true;
            const q=input.value.trim().toLowerCase();
            const names=q?targets.filter(group=>group.name.toLowerCase().includes(q)).slice(0,20):[];
            matches.replaceChildren(...names.map(group=>button(group.name,()=>{
                target=group;
                input.value=group.name;
                matches.hidden=true;
                feedback.textContent="保存后并入「"+group.name+"」";
                feedback.hidden=false;
                save.disabled=false;
                input.focus();
            })));
            matches.hidden=!names.length;
            save.disabled=!q;
        });
        form.addEventListener("submit",event=>{
            event.preventDefault();
            const name=input.value.trim();
            if(!name||save.disabled)return;
            const merge=target&&target.name===name;
            save.disabled=true;
            const args={group:g.key,mode:sourceMode};
            if(merge)args.target_group=target.key;
            else args.name=name;
            edit(merge?"merge-group":"save-group",args,version).catch(dialogError);
        });
        form.append(input,matches,feedback,save,button("取消",()=>dialog.close()));
        dialog.replaceChildren(element("h2",g.saved&&g.name?"重命名聚类组":"保存整理组"),form);
        dialog.showModal();input.focus();
    }
    function mergeGroup(candidate){
        const version=state.version, sourceMode=mode;
        const targets=state.groups.filter(group=>group.saved);
        const titleNode=element("h2","并入已保存人物组");
        const cancel=button(targets.length?"取消":"关闭",()=>dialog.close());
        dialog.replaceChildren(titleNode);
        if(!targets.length){
            dialog.append(element("p","当前没有已保存人物组。"),cancel);
            dialog.showModal();cancel.focus();
            return;
        }
        const search=element("input","",{type:"search",placeholder:"输入人物组名称中的关键字",
            "aria-label":"搜索已保存人物组",maxlength:"120"});
        const selection=element("div","",{class:"people-merge-targets"});
        const choice=element("select","",{"aria-label":"目标人物组"});
        const empty=element("p","没有匹配的人物组。",{role:"status",hidden:""});
        const confirm=button("确认并入",()=>{
            confirm.disabled=cancel.disabled=choice.disabled=search.disabled=true;
            edit("merge-group",{group:candidate.key,target_group:choice.value,mode:sourceMode},version).catch(dialogError);
        });
        confirm.disabled=true;
        choice.onchange=()=>confirm.disabled=!choice.value;
        function filter(){
            const q=search.value.trim().toLowerCase();
            const previous=choice.value;
            const matches=targets.filter(group=>title(group).toLowerCase().includes(q));
            choice.replaceChildren(new Option("选择目标人物组","",true,true),...matches.map(
                group=>new Option(title(group)+" · "+group.items.length+" 张人脸",group.key)));
            choice.value=matches.some(group=>group.key===previous)?previous:"";
            choice.size=q?Math.min(matches.length+1,6):1;
            choice.hidden=!matches.length;
            empty.hidden=Boolean(matches.length);
            confirm.disabled=!choice.value;
        }
        search.oninput=filter;
        selection.append(search,choice,empty);
        dialog.append(element("p","将此候选组的 "+candidate.items.length+" 张人脸并入所选人物组。"),selection,confirm,cancel);
        filter();
        dialog.showModal();search.focus();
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
                            const link=imageLink(item?item.asset_id:assets.get(id),{title:"打开整图"});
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
            const a=imageLink(assets.get(i),{title:"打开整图"});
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
        require("./pvi_people_newcomers.js").openNewcomers(layout,portrait,()=>refresh());
    }
    function switchView(next){
        if(view===next)return;
        view=next;
        if(next==="distribution"&&state&&state.membership_only){refresh().catch(msg);return;}
        if(state)show(state.groups.find(g=>g.key===selected));
    }
    const showPhotos=button("原图浏览",()=>switchView("originals"));
    const showFaces=button("人脸视图",()=>switchView("faces"));
    const display=button("聚类分布",()=>switchView("distribution"));
    const batchButton=button("整理新人",batchList);
    const undo=button("撤销",()=>edit("undo",{},state.version).catch(msg));
    function openExpansion(key){
        require("./pvi_people_expansion.js").openExpansion(layout,portrait,key,galleryState,()=>refresh(),()=>{
            if(panel.hidden)expand.click();
            scanPanel.open=true;tabs(false);scan.focus();scanPanel.scrollIntoView({block:"nearest"});
        });
    }
    const add=button("扩充人物组",()=>openExpansion(null));
    const importImages=button("导入并扫描图片",()=>choose(dialog,refresh).catch(msg));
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
        view="distribution";mode=value;
        if(state&&!state.membership_only)show(state.groups.find(g=>g.key===selected));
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
    scanPanel.append(element("summary","扫描人脸"),scopeTab,configTab,albums.host,config,scan,importImages);
    albums.load().catch(msg);
    controls.append(algo.wrapper,grain,scanPanel);panel.append(tree,controls);
    header.append(expand,heading,showPhotos,showFaces,display,saveSelected,photoControls,add,batchButton,undo);center.append(search,header,status,newResults,pager,photoWall,wall,orbits);
    layout.append(panel,center,right,dialog,hoverCard,groupSuggestions);
    document.getElementById("content-holder").replaceChildren(layout);
    installOrder();
    refresh().catch(msg);
}
module.exports={render};
