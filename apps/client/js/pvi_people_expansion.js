"use strict";
const {element:el,button,select,get}=require("./pvi_browse.js");
const {mountFolderScope,folderScopes}=require("./pvi_library.js");
const {installHomeSearch}=require("./pvi_home_search.js");
const {call}=require("./pvi_workstation.js");
const {prepare,release}=require("./pvi_detail_preview.js");

const box=cls=>el("div","",{class:cls});
const title=g=>g.name||"匿名组 "+g.key.slice(0,8);
const distance=n=>n.toFixed(5);
async function request(action,params,signal){
    const response=await fetch("/api/pvi/people-expand",{
        method:"POST",headers:{"Content-Type":"application/json"},signal,
        body:JSON.stringify(Object.assign({action},params))
    });
    const data=await response.json();
    if(!response.ok)throw Error(data.description||"检索失败，请重试。");
    return data;
}

function picture(row,image){
    const frame=box("pe-picture");
    const img=image||el("img","",{src:"/media/"+row.asset+"/thumbnail",alt:row.file,loading:"lazy"});
    if(!image)img.onerror=()=>frame.replaceChildren(el("small","缩略图不可用，点击查看原图"));
    frame.append(img);
    if(row.box.length===4&&row.width&&row.height){
        const [x,y,r,b]=row.box;
        const mark=el("span");
        Object.assign(mark.style,{left:x/row.width*100+"%",top:y/row.height*100+"%",
            width:(r-x)/row.width*100+"%",height:(b-y)/row.height*100+"%"});
        frame.append(mark);
    }
    return frame;
}

function openExpansion(host,portrait,initial,gallery,refresh,scan){
    const dialog=el("dialog","",{class:"pvi-tag-dialog people-expansion","aria-label":"扩充人物组"});
    const bar=box("pe-bar"),left=box("pe-left"),center=box("pe-center"),right=box("pe-right");
    const footer=box("pe-footer"),groups=box("pe-groups"),refs=box("pe-refs");
    const filters=box("pvi-library-search"),tools=box("pe-tools"),wall=box("pe-wall"),pager=box("pe-pager");
    const message=el("div","",{role:"status"}),summary=el("strong"),heading=el("strong","请选择人物组");
    const notice=el("small"),search=el("input","",{type:"search",placeholder:"搜索已保存人物组","aria-label":"搜索已保存人物组"});
    const chosen=new Map(),samples=new Set(),hidden=new Set();
    let target,all=[],data,index=0,anchor=null,offset=0,token,controller,revision=0,refTicket=0;
    let scope={terms:gallery.terms,mode:gallery.mode,source:gallery.source,presence:gallery.presence,
        folder_scopes:folderScopes(gallery),recursive:gallery.recursive,folder_scope_empty:gallery.folder_scope_empty};
    let originals=false,wide=false,threshold,timer,undoVersion,pendingSearch;
    const fail=e=>{message.textContent=e.message;};
    const check=(text,fn)=>{
        const label=el("label",text,{class:"pvi-lib-check"}),input=el("input","",{type:"checkbox"});
        label.prepend(input);input.onchange=fn;
        return {label,input};
    };
    const subset=check("仅用选定参考",()=>{drawRefs();run();});
    const other=check("查看其他组",()=>run()),skipped=check("含已跳过",()=>run());
    const limit=el("input","",{type:"range",min:0,max:1,step:"any","aria-label":"最大距离"});
    const value=el("input","",{type:"number",min:0,max:1,step:"any","aria-label":"最大距离数值"});
    const size=el("input","",{type:"range",min:92,max:222,value:140,"aria-label":"缩略图大小"});
    size.oninput=()=>wall.style.setProperty("--tile",size.value+"px");
    wall.addEventListener("wheel",event=>{
        if(!event.ctrlKey)return;
        event.preventDefault();
        size.value=Number(size.value)-Math.sign(event.deltaY)*12;size.oninput();
    },{passive:false});
    const faces=button("人脸",()=>view(false)),photos=button("原图",()=>view(true));
    const reload=button("重新检索",()=>run());
    const widen=button("扩大召回",()=>{wide=true;run();});
    const cancel=button("取消检索",()=>{stop();reset();message.textContent="已停止检索，选择已保留。";});
    const review=button("确认入组",()=>confirmSelection());
    review.className="pe-primary";
    const undo=button("撤销入组",async()=>{
        undo.disabled=true;
        try{
            await call("people_edit",null,{action:"undo",version:undoVersion});
            undo.hidden=true;
            await sync("已撤销本次入组");
        }catch(e){fail(e);}finally{undo.disabled=false;}
    });
    const selectPage=button("选中本页",()=>{
        for(const row of data.items)if(!row.owner)chosen.set(row.face,row);
        selection();
    });
    const clear=button("清空选择",()=>{chosen.clear();hidden.clear();selection();});
    const close=()=>{
        if(chosen.size&&!window.confirm("关闭后将清空未提交的选择，仍要关闭吗？"))return false;
        dialog.close();return true;
    };
    const drawer=side=>dialog.dataset.side=dialog.dataset.side===side?"":side;
    const pick=button("人物组",()=>drawer("left")),inspect=button("详情",()=>drawer("right"));
    pick.className=inspect.className="pe-toggle";
    bar.append(el("h2","扩充人物组"),pick,heading,inspect,button("关闭",close));
    left.append(search,groups,el("h3","参考样本"),subset.label,refs,notice,
        button("前往扫描人脸",()=>{if(close())scan();}));
    const format=select("格式",Object.fromEntries(["","JPEG","PNG","WEBP","TIFF","BMP","GIF","ICO","PSD","PSB","AVIF","HEIC","JPEG2000"].map(k=>[k,k||"不限"])));
    format.input.onchange=()=>{scope.file_format=format.input.value;run();};
    const clearFilters=button("清除筛选",()=>{scope={};format.input.value="";mount();run();});
    tools.append(faces,photos,size,format.wrapper,other.label,skipped.label,clearFilters);
    const range=box("pe-tools");
    range.append(el("span","最大距离"),limit,value,button("默认",()=>adjust(threshold)),reload,cancel,widen);
    const controls=box("pe-controls");
    controls.append(filters,tools,range);
    const fold=button("筛选与距离",()=>{
        controls.classList.toggle("is-open");
        fold.setAttribute("aria-expanded",String(controls.classList.contains("is-open")));
    });
    fold.className="pe-fold";
    center.append(fold,controls,message,wall,pager);
    footer.append(summary,selectPage,clear,undo,review);
    dialog.append(bar,left,center,right,footer);
    host.append(dialog);
    dialog.oncancel=e=>{e.preventDefault();close();};
    dialog.onclose=()=>{stop();refTicket++;dialog.remove();};
    dialog.onkeydown=e=>{
        e.stopPropagation();
        if(e.target.closest("dialog dialog"))return;
        if(e.ctrlKey&&e.key.toLowerCase()==="k"){
            e.preventDefault();controls.classList.add("is-open");fold.setAttribute("aria-expanded","true");
            filters.querySelector(".pvi-home-entry input").focus();return;
        }
        if(e.target.closest("input,select,form")||!data)return;
        if(e.key==="ArrowLeft"||e.key==="ArrowRight"){e.preventDefault();step(e.key==="ArrowLeft"?-1:1);}
        if(e.key===" "&&e.target.closest(".pe-tile")){
            e.preventDefault();toggle(Number(e.target.closest(".pe-tile").dataset.index),e);
        }
    };
    dialog.showModal();
    undo.hidden=cancel.hidden=widen.hidden=true;
    mount();reset();view(false);
    message.textContent="选择左侧人物组后开始检索。";
    loadGroups(initial).catch(fail);

    function mount(){
        const form=el("form","",{class:"pvi-lib-search"}),folders=box("pvi-library-scope");
        const draft=el("input","",{type:"text"}),conditions=box("pvi-library-result-bar");
        const apply=change=>{scope=Object.assign({},scope,change);mount();run();};
        mountFolderScope(folders,scope,apply,message);
        form.append(draft,el("button","搜索",{type:"submit"}));
        filters.replaceChildren(form,conditions);
        installHomeSearch(filters,form,draft,scope,apply,()=>null,conditions,null);
        form.prepend(folders);
        const menu=form.querySelector(".pvi-command-menu");
        menu.id="pe-suggestions";draft.setAttribute("aria-controls",menu.id);
    }
    async function loadGroups(key){
        const result=await request("groups",{});
        if(!dialog.open)return;
        all=result.groups;
        if(!threshold){
            threshold=result.threshold;limit.value=threshold;value.value=threshold.toFixed(7);
        }
        notice.textContent=result.unscanned?"尚有图片未扫描，暂不参与检索。":"只检索已提取特征的人脸";
        drawGroups();
        if(key)choose(all.find(g=>g.key===key));
        else if(!all.length)message.textContent="尚无已保存人物组，请先命名并保存人物组。";
    }
    search.oninput=drawGroups;
    function drawGroups(){
        const q=search.value.trim().toLowerCase();
        groups.replaceChildren(...all.filter(g=>title(g).toLowerCase().includes(q)).map(g=>{
            const b=button("",()=>choose(g),title(g));
            if(g.representative)b.append(portrait(g.representative));
            b.append(el("span",title(g)),el("small",g.size?String(g.size):"不可用"));
            b.setAttribute("aria-pressed",String(target&&target.key===g.key));return b;
        }));
        if(!groups.childElementCount)groups.textContent="没有匹配的人物组";
    }
    function choose(group){
        if(!group){stop();reset();target=null;heading.textContent="请选择人物组";
            refs.replaceChildren();message.textContent="目标组已变化，请重新选择。";return;}
        if((!target||target.key!==group.key)&&chosen.size&&!window.confirm("切换人物组将清空已选人脸，继续吗？"))return;
        if(!target||target.key!==group.key){
            chosen.clear();hidden.clear();samples.clear();subset.input.checked=false;wide=false;
        }
        target=group;heading.textContent=title(group)+" · "+group.size+" 张有效人脸";
        dialog.dataset.side="";
        drawGroups();drawRefs();run();
    }
    async function drawRefs(start=0){
        const seq=++refTicket;
        refs.replaceChildren();
        if(!target)return;
        try{
            const result=await request("references",{group:target.key,offset:start});
            if(seq!==refTicket)return;
            const list=box("pe-ref-list"),nav=box("pe-tools");
            const label=el("small");
            function mark(){label.textContent=subset.input.checked?"已选 "+samples.size+" 张":"使用整组 · "+result.count+" 张";}
            mark();
            for(const id of result.items){
                const b=button("",()=>{
                    subset.input.checked=true;
                    if(samples.has(id))samples.delete(id);
                    else if(samples.size<2048)samples.add(id);
                    else{message.textContent="选定参考最多 2048 张，可切换为整组。";return;}
                    b.setAttribute("aria-pressed",String(samples.has(id)));mark();run();
                },"选择参考人脸");
                b.setAttribute("aria-pressed",String(subset.input.checked&&samples.has(id)));
                b.append(portrait(id));list.append(b);
            }
            if(start)nav.append(button("上一批",()=>drawRefs(start-36)));
            if(start+36<result.count)nav.append(button("下一批",()=>drawRefs(start+36)));
            refs.append(label,list,nav);
        }catch(e){if(seq===refTicket)fail(e);}
    }
    function stop(){
        clearTimeout(timer);revision++;
        if(controller)controller.abort();
        if(token)request("cancel",{token}).catch(()=>{});
        token=null;pendingSearch=null;cancel.hidden=true;
    }
    function reset(){
        data=null;anchor=null;wall.replaceChildren();pager.replaceChildren();
        right.replaceChildren(el("h3","候选详情"),el("p","选择候选，查看原图和参考距离。"));
        widen.hidden=true;selection();
    }
    function run(){
        const signature=JSON.stringify([target&&target.key,scope,other.input.checked,skipped.input.checked,
            wide,subset.input.checked?[...samples]:null]);
        if(signature===pendingSearch)return;
        stop();reset();offset=0;
        if(!target){message.textContent="选择人物组后开始检索。";return;}
        if(!target.size){message.textContent="没有有效参考特征，请检查文件或扫描人脸。";return;}
        if(subset.input.checked&&!samples.size){message.textContent="请在左侧选取参考人脸。";return;}
        message.textContent="正在检索相似人脸…";
        pendingSearch=signature;token=crypto.randomUUID();cancel.hidden=false;
        timer=setTimeout(()=>load(true),150);
    }
    function view(next){
        originals=next;
        faces.setAttribute("aria-pressed",String(!next));photos.setAttribute("aria-pressed",String(next));
        if(data)load(false,0);
    }
    function adjust(n){
        if(!Number.isFinite(n)||n<0||n>1)return;
        limit.value=n;value.value=n===threshold?n.toFixed(7):n;
        if(data)load(false,0);
    }
    limit.oninput=()=>{value.value=Number(limit.value).toFixed(5);};
    limit.onchange=()=>adjust(Number(value.value));
    value.onchange=()=>{
        if(!value.value||!value.validity.valid){value.value=Number(limit.value).toFixed(7);return;}
        adjust(value.valueAsNumber);
    };
    async function load(fresh,start=0,last=false){
        const seq=++revision;
        if(controller)controller.abort();
        controller=new AbortController();
        const params={group:target.key,selected:[...chosen.keys()],token,offset:start,originals,maximum:Number(limit.value)};
        if(fresh)Object.assign(params,{scope,other:other.input.checked,skipped:skipped.input.checked,wide,
            references:subset.input.checked?[...samples]:null});
        reset();cancel.hidden=false;
        try{
            const result=await request(fresh?"search":"page",params,controller.signal);
            if(seq!==revision||!dialog.open)return;
            if(originals!==params.originals||Number(limit.value)!==params.maximum)return load(false);
            data=result;offset=start;index=last?data.items.length-1:0;
            hidden.clear();for(const id of data.hidden)hidden.add(id);
            widen.hidden=data.complete||wide||!data.seeds;
            const coverage=data.complete?"完整检索":"部分结果，总数未知 · "+data.used+"/"+data.references+" 参考"+
                (data.seeds?" · 近邻召回 "+data.seeds+" × "+data.recall_limit:"")+(data.capped?" · 已达上限":"");
            fold.textContent="筛选与距离 · "+Number(limit.value).toFixed(5);
            const empty=data.empty_filter?"筛选条件没有匹配图片，请清除筛选":data.strict?"距离过严，请放宽上限":"范围内暂无可比人脸";
            message.textContent=(data.count?data.count+" 张候选人脸":empty)+" · "+coverage;
            draw();selection();detail();
        }catch(e){if(seq===revision)fail(e);}
        finally{if(seq===revision){cancel.hidden=true;pendingSearch=null;}}
    }

    function owner(row){return row.owner?"属于 "+(row.name||"匿名组"):row.skipped?"已跳过":"未归组";}
    function draw(){
        let group;
        data.items.forEach((row,i)=>{
            if(originals&&(!i||row.asset!==data.items[i-1].asset)){
                group=box("pe-photo");
                const preview=button("",()=>openPicture(data.items[index].asset===row.asset?data.items[index]:row),"放大原图");
                preview.append(picture(row));group.append(preview,el("small",row.file,{title:row.file}));
                wall.append(group);
            }
            const tile=box("pe-tile");
            tile.dataset.index=i;
            const b=button("",e=>{
                focus(i);
                if(e.ctrlKey||e.metaKey||e.shiftKey)toggle(i,e);
                else if(!row.owner)anchor=i;
            },"查看候选 "+(offset+i+1));
            const info=box("pe-info");
            info.append(el("strong",distance(row.score)),el("small",row.evidence.length>1?"双参考":"单参考"),el("small",owner(row)));
            b.append(portrait(row.face),info);
            tile.append(b);
            if(!row.owner){
                const pick=button("",e=>toggle(i,e),"选择人脸 "+(offset+i+1));
                pick.className="pe-pick";tile.append(pick);
            }
            (group||wall).append(tile);
        });
        wall.scrollTop=0;
        if(!data.count)return;
        if(offset)pager.append(button("上一页",()=>load(false,offset-data.page_size)));
        pager.append(el("span",(offset+1)+"–"+(offset+data.items.length)+" / "+data.count));
        if(offset+data.items.length<data.count)pager.append(button("下一页",()=>load(false,offset+data.page_size)));
        else pager.append(el("small","已到当前结果末尾"));
    }
    function toggle(i,event){
        const row=data.items[i];
        if(row.owner)return;
        if(event.shiftKey&&anchor!==null){
            for(const item of data.items.slice(Math.min(anchor,i),Math.max(anchor,i)+1))
                if(!item.owner)chosen.set(item.face,item);
        }else if(chosen.has(row.face))chosen.delete(row.face);
        else chosen.set(row.face,row);
        anchor=i;index=i;selection();detail();
    }
    function selection(){
        const images=new Set([...chosen.values()].map(r=>r.asset));
        summary.textContent="已选 "+chosen.size+" 张人脸 · "+images.size+" 张原图"+(hidden.size?" · "+hidden.size+" 张不在结果中":"");
        if(chosen.size>10000)summary.textContent+=" · 每次最多 10000 张";
        review.disabled=!data||!chosen.size||chosen.size>10000;
        selectPage.disabled=!data||!data.items.some(r=>!r.owner);
        clear.disabled=!chosen.size;
        for(const tile of wall.querySelectorAll(".pe-tile")){
            const r=data.items[Number(tile.dataset.index)],pick=tile.querySelector(".pe-pick");
            if(pick){
                const yes=chosen.has(r.face);
                pick.setAttribute("aria-pressed",String(yes));pick.textContent=yes?"✓":"＋";
                tile.classList.toggle("is-picked",yes);
            }
        }
        const action=right.querySelector(".pe-select");
        if(action&&data)action.textContent=chosen.has(data.items[index].face)?"取消选择":"加入选择";
    }
    function focus(i){
        index=i;detail();
        if(matchMedia("(max-width: 940px)").matches)dialog.dataset.side="right";
    }
    function step(delta){
        const i=index+delta;
        if(i>=0&&i<data.items.length){
            index=i;detail();
            const active=wall.querySelector('[data-index="'+i+'"]');
            active.scrollIntoView({block:"nearest"});
            if(wall.contains(document.activeElement))active.firstChild.focus({preventScroll:true});
        }else if(i<0&&offset)load(false,offset-data.page_size,true);
        else if(offset+i<data.count&&i>=0)load(false,offset+data.page_size);
    }
    function detail(){
        const row=data.items[index];
        if(!row)return;
        for(const tile of wall.querySelectorAll(".pe-tile"))tile.classList.toggle("is-current",Number(tile.dataset.index)===index);
        const tile=wall.querySelector('[data-index="'+index+'"]');
        if(originals)tile.parentElement.firstChild.replaceChildren(picture(row));
        const nav=box("pe-tools");
        const back=button("‹",()=>step(-1),"上一项"),next=button("›",()=>step(1),"下一项");
        back.disabled=offset+index===0;next.disabled=offset+index+1>=data.count;
        nav.append(back,el("strong","候选 "+(offset+index+1)+" / "+data.count),next);
        const preview=button("",()=>openPicture(row),"放大查看原图");
        preview.append(picture(row));
        const head=box("pe-match");
        const stats=box("pe-info");
        stats.append(el("strong",title(target)),el("span","组内距离 "+distance(row.score)),el("small",owner(row)));
        head.append(portrait(row.face),stats);
        const evidence=box("pe-evidence");
        for(const item of row.evidence){
            const pair=box("pe-info");pair.append(portrait(item.face),el("small",distance(item.distance)));evidence.append(pair);
        }
        const action=row.owner?button("单独移动到此组",()=>confirmSelection(row)):
            button(chosen.has(row.face)?"取消选择":"加入选择",()=>toggle(index,{}));
        if(!row.owner)action.className="pe-select";
        const tags=el("p","正在读取标签…");
        right.replaceChildren(nav,head,preview,action,el("h3",row.evidence.length>1?"参考人脸 · 取前两项均值":"参考人脸 · 单样本"),
            evidence,el("h3","原图信息"),el("strong",row.file,{title:row.file}),
            el("div",row.library+" · "+row.format+" · "+row.width+" × "+row.height),tags);
        get("pvi/published/"+row.asset,{},{noProgress:true}).then(result=>{
            tags.textContent=[...new Set(result.sources.flatMap(s=>s.tags.map(t=>t.raw_tag)))].join(" · ")||"暂无已发布标签";
        }).catch(error=>{tags.textContent=error.message||"已发布标签暂不可用";});
    }
    function openPicture(row){
        const child=el("dialog","",{class:"pvi-tag-dialog pe-zoom"});
        const slot=box("pe-large"),pending=prepare(row.asset);
        let image;
        slot.append(picture(row));
        child.append(button("返回",()=>child.close()),el("span",row.file),slot);
        dialog.append(child);child.showModal();
        child.onclose=()=>{pending.abort.abort();if(image)release(image);child.remove();};
        pending.promise.then(img=>{
            if(!child.open){release(img);return;}
            image=img;slot.replaceChildren(picture(row,img));
        }).catch(()=>{if(child.open)child.append(el("p","适屏预览不可用，当前显示缩略图。"));});
    }
    async function sync(text){
        stop();reset();samples.clear();subset.input.checked=false;
        await refresh();
        await loadGroups(target.key);
        notice.textContent=text+" · "+notice.textContent;
    }
    async function confirmSelection(move){
        const rows=move?[move]:[...chosen.values()];
        const payload={group:target.key,version:data.version,faces:rows.map(r=>r.face),move_from:move?move.owner:""};
        const child=el("dialog","",{class:"pvi-tag-dialog pe-review","aria-label":"复核入组"});
        const note=el("p","正在核对人物组与原图…",{role:"status"}),list=box("pe-review-list");
        const back=button("返回",()=>child.close());
        const key=crypto.randomUUID();
        const commit=button(move?"确认移动":"确认加入",async()=>{
            commit.disabled=back.disabled=true;
            try{
                const result=await call("people_expand_confirm",null,payload,{},key);
                undoVersion=result.undo_version;undo.hidden=false;
                for(const id of payload.faces){chosen.delete(id);hidden.delete(id);}
                child.close();
                sync("已加入 "+rows.length+" 张人脸").catch(fail);
            }catch(e){
                note.textContent=e.message;
                const ids=new Set(e.details&&e.details.affected_faces||payload.faces);
                for(const b of list.children)if(ids.has(b.dataset.face))b.classList.add("pe-conflict");
                back.disabled=false;
            }
        });
        commit.className="pe-primary";commit.disabled=true;
        child.append(el("h2",move?"从「"+(move.name||"匿名组")+"」移动至「"+title(target)+"」":"加入「"+title(target)+"」"),
            note,list,back,commit);
        dialog.append(child);child.showModal();
        child.oncancel=e=>{if(back.disabled)e.preventDefault();};
        child.onclose=()=>child.remove();
        try{
            const result=await request("preview",{review:payload});
            if(!child.open)return;
            const invalid=new Set(result.invalid),already=new Set(result.already),conflicts=new Set(result.conflict);
            const outside=move?0:hidden.size;
            note.textContent=rows.length+" 张人脸 · "+new Set(rows.map(r=>r.asset)).size+" 张原图 · 已加入 "+already.size+
                " · 失效 "+invalid.size+" · 归属冲突 "+conflicts.size+" · 预计新增 "+result.added+
                (result.changed?"。版本已变化，请返回重新检索。":"");
            const blocked=result.changed||result.added!==rows.length;
            const ordered=rows.slice().sort((a,b)=>priority(b.face)-priority(a.face));
            function priority(id){
                return invalid.has(id)||conflicts.has(id)||already.has(id)?2:hidden.has(id)?1:0;
            }
            let shown=0;
            const more=button("继续复核",appendReview);
            function appendReview(){
                more.remove();
                for(const r of ordered.slice(shown,shown+72)){
                    const reason=invalid.has(r.face)?"已失效":already.has(r.face)?"已加入":conflicts.has(r.face)?"归属冲突":
                        hidden.has(r.face)?"筛选外":r.file;
                    const item=button("",()=>{
                        if(move)return;
                        chosen.delete(r.face);hidden.delete(r.face);selection();child.close();
                        if(chosen.size)confirmSelection();
                    },move?reason:"移除选择 · "+reason);
                    item.dataset.face=r.face;
                    if(priority(r.face))item.className="pe-conflict";
                    item.append(portrait(r.face),el("small",reason));list.append(item);
                }
                shown+=72;
                if(shown<ordered.length)list.append(more);
            }
            appendReview();
            if(outside){
                const ack=check("已复核并包含筛选外的 "+outside+" 张人脸",()=>{commit.disabled=blocked||!ack.input.checked;});
                list.before(ack.label);
            }
            commit.disabled=blocked||outside>0;
        }catch(e){note.textContent=e.message;}
    }
}
module.exports={openExpansion};
