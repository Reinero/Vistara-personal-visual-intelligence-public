"use strict";
const {element,button,get}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");

async function choose(dialog,refresh) {
    const content=element("section"), status=element("p","",{role:"status"});
    const library=element("select","",{"aria-label":"选择图库"});
    const path=element("strong"), files=element("div","",{class:"people-files"});
    const control=element("div"), actions=element("div"), selection=new Set();
let libs=[],directory="",ticket=0,browseTicket=0;
    const close=button("关闭",()=>dialog.close());
    const fail=e=>{status.textContent=e.message;};
    const parent=button("上一级",()=>browse(directory.split("/").slice(0,-1).join("/")).catch(fail));
    const scan=button("扫描此图库已入库图片",async()=>{
        try {await call("people_scan",null,{library:library.value}); dialog.close();await refresh();}
        catch(e){fail(e);}
    });
    const register=button("添加图片目录",async()=>{
        try {
            const chosen=(await call("pick_folder")).folder;
            if(!chosen)return;
            const normalize=p=>p.replace(/\\/g,"/").replace(/\/+$/,"");
            const dir=normalize(chosen);
            let found=libs.find(l=>dir.toLowerCase()===normalize(l.root).toLowerCase()||
                dir.toLowerCase().startsWith(normalize(l.root).toLowerCase()+"/"));
            if(!found)found=await call("register",null,{root:chosen,display_name:dir.split("/").pop()});
            await loadLibraries(found.library_id);
            await browse(dir.slice(normalize(found.root||chosen).length).replace(/^\//,""));
        }catch(e){fail(e);}
    });
    const prepare=button("预检所选原图",async()=>{
        const token=++ticket;
        try{
            prepare.disabled=true;actions.replaceChildren();status.textContent="正在预检所选文件…";
            const lib=libs.find(l=>l.library_id===library.value);
            const prep=await call("prepare",null,{library_id:lib.library_id,expected_library_revision:lib.revision,
                selection:{include:Array.from(selection,p=>({relative_path:p,kind:"FILE"}))}});
            let result;
            do{
                await new Promise(resolve=>setTimeout(resolve,400));
                if(!dialog.open||token!==ticket)return;
                result=await get("pvi/people-preflight/"+prep.preparation_id,{});
            }while(["QUEUED","RUNNING"].includes(result.state));
            if(!dialog.open||token!==ticket)return;
            if(result.state!=="READY")throw Error("预检"+result.state+" "+((result.error||{}).message||""));
            status.textContent="待扫描 "+result.new+" 张 · 重复 "+result.duplicate+" 张 · 不可读 "+(result.counts.errors||0)+" 个";
            const key=crypto.randomUUID();
            const confirm=button("确认加入并扫描",async()=>{
                confirm.disabled=true;
                try{await call("people_import",null,{preparation_id:prep.preparation_id,expected_revision:result.revision,
                    manifest_hash:result.manifest_hash},{},key);dialog.close();await refresh();}
                catch(e){confirm.disabled=false;fail(e);}
            });
            if(result.new+result.duplicate)actions.append(confirm);
        }catch(e){fail(e);}finally{prepare.disabled=!selection.size;}
    });
    async function loadLibraries(id){
        libs=(await call("libraries")).items.filter(l=>l.enabled);
        library.replaceChildren(...libs.map(l=>new Option(l.display_name,l.library_id)));
        if(id)library.value=id;
        selection.clear();scan.disabled=!libs.length;
    }
    async function browse(dir){
        ++ticket;
        const token=++browseTicket;
        directory=dir;parent.disabled=!dir;path.textContent=dir||"图库根目录";
        files.replaceChildren();actions.replaceChildren();status.textContent="";prepare.disabled=!selection.size;
        if(!library.value)return;
        let cursor;
        do{
            const body={relative_path:dir,limit:200};
            if(cursor)body.cursor=cursor;
            const page=await call("browse",library.value,body);
            if(!dialog.open||token!==browseTicket)return;
            for(const f of page.entries){
                if(!f.selectable)continue;
                if(f.kind==="DIRECTORY"){
                    files.append(button("▸ "+f.name,()=>browse(f.relative_path).catch(fail)));continue;
                }
                const label=element("label"),check=element("input","",{type:"checkbox"});
                check.checked=selection.has(f.relative_path);
                check.onchange=()=>{++ticket;actions.replaceChildren();status.textContent="";
                    if(check.checked)selection.add(f.relative_path);else selection.delete(f.relative_path);
                    prepare.disabled=!selection.size;};
                label.append(check,f.name);files.append(label);
            }
            cursor=page.next_cursor;
        }while(cursor);
    }
    library.onchange=()=>{selection.clear();browse("").catch(fail);};
    prepare.disabled=true;scan.disabled=true;
    control.append(library,register,scan);
    content.append(element("h2","导入并扫描图片"),control,parent,path,files,prepare,actions,status,close);
    dialog.replaceChildren(content);dialog.showModal();
    try{await loadLibraries();await browse("");}catch(e){fail(e);}
}
module.exports={choose};
