"use strict";
const {element,button,get}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");

function albumScope(storageKey,status,defaultAll,browse=null){
    const host=element("div","",{class:"pvi-album-scope"});
    const trigger=element("button","选择相册",{type:"button","aria-label":"选择相册","aria-expanded":"false"});
    trigger.className="album-trigger";trigger.setAttribute("aria-haspopup","dialog");
    const clear=button("×",()=>{allSelected=false;checked.clear();sync();},"清空相册选择");
    const popup=element("div","",{class:"album-picker",popover:"auto",role:"dialog","aria-label":"多选相册"});
    if(browse){
        clear.hidden=true;
        popup.setAttribute("aria-label","筛选文件夹合集");
        trigger.setAttribute("aria-label","选择文件夹合集");
    }
    const all=element("input","",{type:"checkbox"}),allLabel=element("label");
    const tree=element("div","",{class:"album-folders"}),checked=new Map();
    let libs=[],allSelected=defaultAll;
    function position(){
        const b=trigger.getBoundingClientRect(),gap=5,margin=8;
        const above=b.top-margin,below=innerHeight-b.bottom-margin;
        const upwards=above>below && below<300;
        popup.style.width=Math.min(innerWidth-2*margin,Math.max(280,b.width))+"px";
        popup.style.maxHeight=Math.max(60,Math.min(360,(upwards?above:below)-gap))+"px";
        popup.style.left=Math.max(margin,Math.min(b.left,innerWidth-popup.offsetWidth-margin))+"px";
        const top=upwards?b.top-popup.offsetHeight-gap:b.bottom+gap;
        popup.style.top=Math.max(margin,Math.min(top,innerHeight-margin-popup.offsetHeight))+"px";
    }
    function open(){
        if(!popup.matches(":popover-open"))popup.showPopover();
        position();trigger.setAttribute("aria-expanded","true");
    }

    const resize=new ResizeObserver(()=>{if(popup.matches(":popover-open"))position();});
    function follow(e){if(!popup.contains(e.target))position();}
    popup.addEventListener("toggle",()=>{
        const visible=popup.matches(":popover-open");
        trigger.setAttribute("aria-expanded",String(visible));
        if(visible){
            if(browse){
                allSelected=!browse.paths.length;checked.clear();
                for(const {library,directory} of browse.paths)checked.set(library+"/"+directory,[library,directory]);
                sync();
            }
            position();resize.observe(popup);window.addEventListener("resize",position);window.addEventListener("scroll",follow,true);
        }else{
            resize.disconnect();window.removeEventListener("resize",position);window.removeEventListener("scroll",follow,true);
        }
    });
    // A native invoker keeps a second click on the field from reopening a light-dismissed popup.
    trigger.popoverTargetElement=popup;
    function sync(){
        all.checked=allSelected;
        const count=browse?browse.paths.length:checked.size;
        trigger.textContent=browse?(count?"已选 "+count+" 项":"全部图库"):
            allSelected?"所有相册":count?"已选 "+count+" 项":"未选择相册";
        trigger.title=allSelected?"所有相册":Array.from(checked.values(),([id,dir])=>{
            const lib=libs.find(l=>l.library_id===id);return lib?lib.display_name+(dir?" / "+dir:""):"";
        }).join("、")||"选择相册";
        clear.disabled=!allSelected&&!checked.size;
        for(const ck of tree.querySelectorAll("input"))ck.checked=!allSelected&&checked.has(ck.dataset.path);
        if(!browse)sessionStorage.setItem(storageKey,JSON.stringify({all:allSelected,paths:Array.from(checked.values())}));
    }
    function entry(lib,dir,label){
        const node=element("div"),row=element("div","",{class:"album-option"});
        const children=element("div","",{class:"album-children",hidden:""});
        const ck=element("input","",{type:"checkbox"}),name=element("label"),key=lib.library_id+"/"+dir;
        ck.dataset.path=key;ck.checked=!allSelected&&checked.has(key);
        name.append(ck,element("i","",{class:"fa "+(dir?"fa-folder-o":"fa-picture-o"),"aria-hidden":"true"}),label);
        ck.onchange=()=>{allSelected=false;if(ck.checked)checked.set(key,[lib.library_id,dir]);else checked.delete(key);sync();};
        let loaded=false,loading=false;
        const expand=button("▸",async()=>{
            if(loading)return;
            children.hidden=!children.hidden;
            expand.textContent=children.hidden?"▸":"▾";expand.setAttribute("aria-expanded",String(!children.hidden));
            if(children.hidden||loaded){position();return;}
            loading=true;
            try{
                let cursor;const fragment=document.createDocumentFragment();
                do{const args={library:lib.library_id,directory:dir};if(cursor)args.cursor=cursor;
                    const page=await get("pvi/directories",args);
                    page.items.forEach(item=>fragment.append(entry(lib,item.relative_path,item.name)));
                    cursor=page.next_cursor;
                }while(cursor);
                children.append(fragment);loaded=true;
                if(!children.childElementCount){expand.disabled=true;expand.textContent="·";}
                if(popup.matches(":popover-open"))position();
            }catch(e){status.textContent=e.message;children.hidden=true;expand.textContent="▸";}
            finally{loading=false;}
        },"展开 "+label);
        expand.setAttribute("aria-expanded","false");
        row.append(expand,name);node.append(row,children);return node;
    }
    all.onchange=()=>{allSelected=all.checked;if(allSelected)checked.clear();sync();};
    allLabel.append(all,browse?"全部图库":"所有相册");popup.append(allLabel,tree);
    if(browse){
        const apply=button("应用筛选",()=>{
            if(checked.size>50){status.textContent="最多选择 50 个目录。";return;}
            popup.hidePopover();
            browse.apply(Array.from(checked.values(),([library,directory])=>({library,directory})));
        });
        popup.append(apply,status);
    }
    host.append(trigger,clear,popup);
    async function load(){
        libs=(await call("libraries")).items.filter(l=>l.enabled);
        let pref;
        try{
            pref=browse?{all:!browse.paths.length,paths:browse.paths.map(({library,directory})=>[library,directory])}:
                JSON.parse(sessionStorage.getItem(storageKey));
            if(!pref&&storageKey==="pvi-tag-albums"){
                const previous=JSON.parse(sessionStorage.getItem("pvi-tag-scan-options"));
                if(previous&&previous.scopes)pref={all:false,paths:previous.scopes};
            }
        }catch(e){}
        if(pref){
            allSelected=!!pref.all;
            for(const pair of pref.paths||[])if(libs.some(l=>l.library_id===pair[0]))checked.set(pair[0]+"/"+pair[1],pair);
        }
        tree.replaceChildren(...libs.map(lib=>entry(lib,"",lib.display_name)));sync();
        if(popup.matches(":popover-open"))position();
        if(!libs.length)status.textContent="请先在 Setting 添加本地合集。";
        return libs;
    }
    function selected(){
        return libs.map(lib=>{
            const dirs=allSelected?[""]:Array.from(checked.values()).filter(p=>p[0]===lib.library_id).map(p=>p[1]);
            return {lib,paths:dirs.filter(d=>!dirs.some(a=>a!==d&&(!a||d.startsWith(a+"/"))))};
        }).filter(x=>x.paths.length);
    }
    return {host,load,selected,expand:open};
}
module.exports={albumScope};
