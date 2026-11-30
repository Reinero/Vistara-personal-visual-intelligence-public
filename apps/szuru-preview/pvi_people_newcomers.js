"use strict";
const {element,button}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");
const {prepare,release}=require("./pvi_detail_preview.js");

function groupName(group){
    return group.name||"匿名组 "+group.key.slice(0,8);
}

function openNewcomers(host, portrait, onCommit){
    const dialog=element("dialog","",{class:"pvi-tag-dialog people-newcomers","aria-label":"整理新人"});
    const child=element("dialog","",{class:"pvi-tag-dialog people-newcomers-detail"});
    const search=element("input","",{type:"search",placeholder:"筛选文件名或人物组","aria-label":"筛选待整理人物"});
    const scopes=element("div","",{class:"newcomer-scopes"});
    const board=element("div","",{class:"newcomer-board","aria-label":"待整理人物列表",tabindex:"0"});
    const message=element("p","",{role:"status","aria-live":"polite"});
    const note=element("p","",{role:"status",class:"newcomer-summary"});
    const more=button("加载更多",()=>{
        visibleLimit+=72;
        if(cursor!==null)load(false).catch(fail);else render();
    });
    const check=button("确认并入",preview);
    const recheck=button("刷新并复核",reconcile);
    const done=button("关闭",()=>dialog.close());
    const footer=element("footer","",{class:"newcomer-footer"});
    const header=element("header");
    const tiles=new Map(), targetOverrides=new Map();
    const selected=new Set(), stale=new Set();
    const keys=new AbortController();
    let scope="batch", rows=[], groups=new Map(), anchor=null, cursor=null, version="", batchId="", request=0;
    let visibleLimit=72;
    let busy=false, writing=false, conflict=false, operation=null, keyBody="";
    let pictureRequest=null,picture=null;
    const batch=button("本批新人",()=>changeScope("batch"));
    const all=button("全部未整理",()=>changeScope("all"));
    scopes.append(batch,all);
    header.append(element("h2","整理新人"),scopes,search,message);
    footer.append(note,more,recheck,check,done);
    dialog.append(header,board,footer);
    host.append(dialog,child);
    dialog.addEventListener("close",()=>{++request;keys.abort();clearPicture();dialog.remove();child.remove();});
    child.addEventListener("close",()=>{if(!child.open)clearPicture();});
    for(const box of [dialog,child])box.addEventListener("cancel",event=>{
        if(writing)event.preventDefault();
    });
    search.addEventListener("input",()=>{
        const visible=new Set(filteredRows().map(row=>row.face));
        for(const face of selected)if(!visible.has(face)&&!stale.has(face))selected.delete(face);
        if(!visible.has(anchor))anchor=null;
        render();
    });

    function getTarget(row){
        return targetOverrides.get(row.face)||(row.target?{target_group:row.target}:null);
    }
    function targetLabel(value){
        if(!value)return "";
        if(value.name)return value.name;
        const group=groups.get(value.target_group);
        return group?groupName(group):"";
    }
    function filteredRows(){
        const term=search.value.trim().toLocaleLowerCase();
        return term?rows.filter(row=>[row.name,targetLabel(getTarget(row)),...row.candidates.map(groupName)]
            .some(value=>value.toLocaleLowerCase().includes(term))):rows;
    }
    function sections(){
        const buckets=new Map(), compare=[], unmatched=[], similar=new Map();
        for(const row of filteredRows()){
            if(row.status==="recommended"){
                if(!buckets.has(row.target))buckets.set(row.target,[]);
                buckets.get(row.target).push(row);
            }else if(row.status==="compare")compare.push(row);
            else if(row.similar_group){
                if(!similar.has(row.similar_group))similar.set(row.similar_group,[]);
                similar.get(row.similar_group).push(row);
            }else unmatched.push(row);
        }
        const output=Array.from(buckets,([id,items])=>{
            const group=groups.get(id);
            const match=items[0].candidates.find(option=>option.key===id);
            return {label:"建议并入 "+groupName(group),items,rep:match&&match.representative};
        }).sort((a,b)=>a.label.localeCompare(b.label,"zh-CN"));
        if(compare.length)output.push({label:"需要比较",items:compare});
        for(const items of similar.values()){
            if(items.length>1)output.push({label:"暂无匹配 · 相似新人",items});
            else unmatched.push(...items);
        }
        if(unmatched.length)output.push({label:"暂无匹配",items:unmatched});
        return output;
    }
    function paint(){
        for(const [id,tile] of tiles)tile.setAttribute("aria-pressed",String(selected.has(id)));
        const tally=tallies();
        note.textContent="已选 "+selected.size+" 张 · 将并入 "+tally.counts.size+" 个组"+
            (tally.missing?" · "+tally.missing+" 张待定":"")+
            (stale.size?" · "+stale.size+" 张需复核":"");
        check.disabled=busy||writing||conflict||!selected.size||tally.missing>0||stale.size>0;
        more.disabled=busy||conflict;more.hidden=cursor===null&&filteredRows().length<=visibleLimit;
        recheck.hidden=!conflict;
        batch.setAttribute("aria-pressed",String(scope==="batch"));
        all.setAttribute("aria-pressed",String(scope==="all"));
    }
    function tallies(){
        const lookup=new Map(rows.map(row=>[row.face,row])), counts=new Map(), assignments=[];
        for(const face of selected){
            const row=lookup.get(face), target=row&&getTarget(row);
            if(!target||!targetLabel(target)||stale.has(face))continue;
            const key=target.target_group?"group:"+target.target_group:"new:"+target.name;
            const item=counts.get(key)||{label:targetLabel(target),count:0,newGroup:!!target.name};
            item.count++;
            counts.set(key,item);
            assignments.push(Object.assign({face},target));
        }
        return {counts,assignments,missing:selected.size-assignments.length};
    }
    function select(row,event){
        if(event.shiftKey&&anchor&&tiles.has(anchor)){
            const order=Array.from(tiles.keys());
            const a=order.indexOf(anchor), b=order.indexOf(row.face);
            if(!event.ctrlKey&&!event.metaKey)selected.clear();
            for(const face of order.slice(Math.min(a,b),Math.max(a,b)+1))selected.add(face);
        }else if(event.ctrlKey||event.metaKey){
            if(selected.has(row.face))selected.delete(row.face);else selected.add(row.face);
            anchor=row.face;
        }else{
            selected.clear();selected.add(row.face);anchor=row.face;
        }
        paint();
    }
    function clearPicture(){
        if(pictureRequest){pictureRequest.abort.abort();pictureRequest=null;}
        if(picture){release(picture);picture=null;}
    }
    function openPicture(row,back=()=>child.close()){
        const host=element("div");
        const status=element("p","正在加载图片…",{role:"status"});
        showChild("查看图片 · "+row.name,host,status,button("返回",back));
        const pending=prepare(row.asset);
        pictureRequest=pending;
        pending.promise.then(image=>{
            if(pictureRequest!==pending||!child.open||!host.isConnected){release(image);return;}
            picture=image;
            image.className="newcomer-picture";
            image.alt=row.name||"图片";
            host.append(image);
            status.hidden=true;
        },()=>{
            if(pictureRequest!==pending||!child.open||!host.isConnected)return;
            const thumbnail=element("img","",{class:"newcomer-picture",alt:row.name||"图片缩略图"});
            thumbnail.addEventListener("load",()=>{
                status.textContent="适屏预览暂不可用，已显示缩略图。";
            },{once:true});
            thumbnail.addEventListener("error",()=>{
                thumbnail.remove();
                status.textContent="图片暂不可用。";
            },{once:true});
            thumbnail.src="/media/"+encodeURIComponent(row.asset)+"/thumbnail";
            host.append(thumbnail);
        });
    }
    function showChild(title,...content){
        clearPicture();
        child.setAttribute("aria-label",title);
        child.replaceChildren(element("h2",title),...content);
        if(!child.open)child.showModal();
    }
    function setTarget(row,target){
        targetOverrides.set(row.face,target);
        child.close();
        render();
    }
    function compare(row){
        const columns=element("div","",{class:"newcomer-compare"});
        for(const option of row.candidates){
            const column=element("section");
            column.append(element("h3",groupName(option)),portrait(option.representative),
                element("p","组内匹配距离 "+option.score.toFixed(4)));
            const items=element("div","",{class:"newcomer-compare-evidence"});
            for(const item of option.evidence){
                const figure=element("figure");
                figure.append(portrait(item.face),element("figcaption",item.distance.toFixed(4)));
                items.append(figure);
            }
            column.append(items,button("选择 "+groupName(option),()=>setTarget(row,{target_group:option.key})));
            columns.append(column);
        }
        showChild("比较候选 · "+row.name,columns,
            button("查看图片",()=>openPicture(row,()=>compare(row))),button("返回",()=>child.close()));
    }
    function chose(row){
        const input=element("input","",{type:"search",placeholder:"搜索已保存人物组","aria-label":"搜索目标人物组"});
        const list=element("div","",{class:"newcomer-targets","aria-label":"已保存人物组"});
        const newName=element("input","",{maxlength:"120","aria-label":"新人物组名称",placeholder:"输入新人物组名称"});
        const problem=element("p","",{role:"alert"});
        const use=target=>setTarget(row,target);
        const create=button("使用新组",()=>{
            const value=newName.value.trim();
            if(!value){newName.focus();return;}
            if(Array.from(groups.values()).some(group=>group.name===value)){
                problem.textContent="已有同名人物组，请从候选中选择。";
                return;
            }
            use({name:value});
        });
        function targets(){
            const needle=input.value.trim().toLocaleLowerCase();
            const choices=Array.from(groups.values()).filter(group=>groupName(group).toLocaleLowerCase().includes(needle));
            list.replaceChildren(...choices.slice(0,40).map(group=>button(groupName(group),()=>use({target_group:group.key}))));
            if(!choices.length)list.append(element("p","没有匹配的人物组。"));
            if(choices.length>40)list.append(element("small","继续输入以缩小范围。"));
        }
        input.addEventListener("input",targets);
        targets();
        showChild("选择目标组",input,list,newName,create,problem,button("取消",()=>child.close()));
        input.focus();
    }
    function faceCard(row){
        const card=element("article","",{class:"newcomer-face"});
        const pick=button("",event=>select(row,event),"选择 "+(row.name||row.face));
        pick.append(portrait(row.face),element("span",row.name));
        tiles.set(row.face,pick);
        const target=element("small",targetLabel(getTarget(row))||"目标待定",{class:"newcomer-target-label"});
        const evidence=element("div","",{class:"newcomer-evidence"});
        for(const option of row.status==="compare"?row.candidates:row.candidates.filter(c=>c.key===row.target)){
            const label=element("small",groupName(option));
            const group=element("div","",{class:"newcomer-evidence-group"});
            if(row.status==="compare")group.append(portrait(option.representative));
            for(const item of option.evidence){
                const image=portrait(item.face);
                image.title="距离 "+item.distance.toFixed(4);
                group.append(image);
            }
            evidence.append(label,group);
        }
        if(row.status==="compare"&&!row.candidates.length)evidence.append(element("small","候选覆盖有限，请手动比较。"));
        card.append(pick,target,evidence);
        if(row.candidates.length)card.append(button("比较候选",()=>compare(row)));
        card.append(button("改目标组",()=>chose(row)),button("查看图片",()=>openPicture(row)));
        return card;
    }
    function render(){
        if(!dialog.isConnected)return;
        const top=board.scrollTop;
        tiles.clear();
        const content=document.createDocumentFragment();
        let slots=visibleLimit;
        for(const part of sections()){
            if(!slots)break;
            const block=element("section","",{class:"newcomer-section"});
            const label=element("h3",part.label+" · "+part.items.length+" 张");
            if(part.rep)label.prepend(portrait(part.rep));
            const cards=element("div","",{class:"newcomer-grid"});
            for(const row of part.items.slice(0,slots))cards.append(faceCard(row));
            slots-=cards.childElementCount;
            block.append(label,cards);content.append(block);
        }
        if(!content.childNodes.length&&!busy){
            content.append(element("p",search.value?"没有匹配的待整理人物。":"当前范围没有待整理人物。"));
        }
        board.replaceChildren(content);board.scrollTop=top;
        paint();
    }
    async function load(reset, through=false){
        const serial=++request;
        busy=true;paint();
        message.textContent=through?"正在读取当前范围内的全部建议…":"正在比对已保存人物组…";
        let error=false;
        try{
            if(reset){rows=[];cursor=null;version="";batchId="";}
            do{
                const page=await call("people_newcomers",null,{},{
                    scope,after:cursor===null?-1:cursor,version,batch:batchId,
                });
                if(!dialog.isConnected||serial!==request)return;
                version=page.version;cursor=page.next_after;batchId=page.batch||"";
                groups=new Map(page.groups.map(group=>[group.key,group]));
                rows.push(...page.items);
            }while(through&&cursor!==null);
        }catch(failure){
            error=true;throw failure;
        }finally{
            if(dialog.isConnected&&serial===request){
                busy=false;
                if(!error)message.textContent="";
                render();
            }
        }
    }
    function changeScope(next){
        if(scope===next||busy||conflict)return;
        const prior=new Set(selected);
        scope=next;anchor=null;visibleLimit=72;selected.clear();board.scrollTop=0;
        load(true,prior.size>0).then(()=>{
            for(const row of filteredRows())if(prior.has(row.face))selected.add(row.face);
            paint();
        }).catch(fail);
    }
    function fail(error){
        if(!dialog.isConnected)return;
        message.textContent=error.message;
        if(error.status===409)conflict=true;
        paint();
    }
    function preview(){
        const {counts,assignments,missing}=tallies();
        if(!assignments.length||missing)return;
        const listing=element("ul");
        for(const item of counts.values()){
            listing.append(element("li",item.label+" "+item.count+" 张"+(item.newGroup?"（新建）":"")));
        }
        const feedback=element("p","",{role:"alert"});
        const cancel=button("返回修改",()=>child.close());
        const confirm=button("提交归组",async()=>{
            const body={version,assignments};
            if(keyBody!==JSON.stringify(body)){keyBody=JSON.stringify(body);operation=crypto.randomUUID();}
            writing=cancel.disabled=confirm.disabled=done.disabled=true;
            try{
                const result=await call("people_newcomers_organize",null,body,{},operation);
                child.close();selected.clear();stale.clear();anchor=null;
                for(const row of assignments)targetOverrides.delete(row.face);
                const receipt="已归组 "+result.assigned+" 张人脸。可在人物页撤销整批。";
                try{
                    await onCommit();
                    await load(true);
                    message.textContent=receipt;
                }catch(error){
                    conflict=true;
                    message.textContent=receipt+" 刷新失败："+error.message;
                }
            }catch(error){
                feedback.textContent=error.message;
                if(error.status===409){
                    const affected=error.details&&error.details.affected_faces;
                    for(const face of affected||[])stale.add(face);
                    child.close();fail(error);
                    if(stale.size)message.textContent+=" "+stale.size+" 张已失效或目标变化。";
                }
            }finally{
                writing=cancel.disabled=confirm.disabled=done.disabled=false;
                paint();
            }
        });
        showChild("确认并入 "+assignments.length+" 张人脸",listing,feedback,cancel,confirm);
    }
    async function reconcile(){
        if(busy)return;
        try{
            await load(true,true);
            const visible=new Map(rows.map(row=>[row.face,row]));
            let removed=0;
            for(const face of selected){
                if(!visible.has(face)){
                    selected.delete(face);targetOverrides.delete(face);removed++;
                }else if(stale.has(face)){
                    const target=targetOverrides.get(face);
                    if(target&&target.target_group&&!groups.has(target.target_group))targetOverrides.delete(face);
                    if(target&&target.name&&Array.from(groups.values()).some(group=>group.name===target.name)){
                        targetOverrides.delete(face);
                    }
                }
            }
            stale.clear();conflict=false;anchor=null;
            message.textContent="已刷新推荐，请复核当前选择。"+(removed?" "+removed+" 张已不再待整理。":"");
            render();
        }catch(error){fail(error);}
    }
    window.addEventListener("keydown",async event=>{
        if(!dialog.isConnected||!dialog.open||child.open||
            !(event.ctrlKey||event.metaKey)||event.key.toLowerCase()!=="a"||
            (event.target instanceof Element&&event.target.closest("input,textarea,select,[contenteditable]")))return;
        event.preventDefault();
        if(busy||conflict||writing)return;
        try{
            if(cursor!==null)await load(false,true);
            const ready=filteredRows().filter(row=>targetLabel(getTarget(row)));
            if(ready.length>10000){
                message.textContent="当前有 "+ready.length+" 张目标明确的人脸。请缩小范围，每批最多 10000 张。";
                return;
            }
            selected.clear();ready.forEach(row=>selected.add(row.face));anchor=null;paint();
        }catch(error){fail(error);}
    },{signal:keys.signal});
    dialog.showModal();
    load(true).catch(fail);
}
module.exports={openNewcomers};
