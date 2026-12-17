"use strict";

const {element, button, select} = require("./pvi_browse.js");
const {call} = require("./pvi_workstation.js");
const {monitorNodeRemoval} = require("./util/views.js");
const nav = require("./models/top_navigation.js");
const {activate} = require("./vistara_shell.js");

const modules = {library: "图库与入库", tags: "标签与模型", people: "人物",
    assets: "图像与组织", albums: "相册", evaluation: "评测", system: "系统与其他"};
const levels = {INFO: "一般", WARNING: "警告", ERROR: "错误"};
const number = new Intl.NumberFormat("zh-CN");

function localTime(value) {
    const date = new Date(value);
    if(Number.isNaN(date.getTime()))return value;
    const two=n=>String(n).padStart(2,"0");
    return [date.getFullYear(),two(date.getMonth()+1),two(date.getDate())].join("-")+" "+
        [date.getHours(),date.getMinutes(),date.getSeconds()].map(two).join(":");
}

function metrics(row) {
    const result = element("div", "", {class: "pvi-system-metrics"});
    if (row.progress) {
        const {done, total, unit} = row.progress;
        const blocks = row.action === "workflows.tags.source_set_build" && unit === "块" && total;
        const label = blocks
            ? "已核对 " + number.format(done) + " / " + number.format(total) + " 块，剩余 " + number.format(total - done) + " 块"
            : "已处理 " + number.format(done) + (total ? " / " + number.format(total) : "") + " " + unit;
        if (total && row.state === "RUNNING") {
            result.append(element("progress", "", {value: String(done), max: String(total), "aria-label": label}));
        }
        result.append(element("span", label));
    }
    if (row.state === "RUNNING" && !(row.progress && row.progress.total)) {
        result.append(element("progress", "", {"aria-label":row.phase || "任务进行中"}));
    }
    for (const count of row.counts || []) {
        result.append(element("span", count.label + " " + number.format(count.value)));
    }
    return result;
}

function box(cls, ...children) {
    const node = element("div", "", {class:cls});
    node.append(...children);
    return node;
}
const nf = n => Number.isInteger(n) ? number.format(n) : "—";
const chip = (text, color) => element("span", text, {class:"chip "+color});
const small = text => element("div", text, {class:"small muted"});
const tiny = text => element("div", text, {class:"tiny muted"});
const row = (...items) => box("row", ...items);
const pair = (...items) => box("row between", ...items);
const modelName = name => /pixai/i.test(name) ? "PixAI" : /swinv2|smilingwolf|^wd/i.test(name) ? "WD" : name;

function bar(done, total, color, name) {
    const track = box("bar "+color, element("i"));
    track.setAttribute("role","progressbar");
    track.setAttribute("aria-label",name);
    if (total && Number.isInteger(done)) {
        track.setAttribute("aria-valuemin","0");
        track.setAttribute("aria-valuemax",total);
        track.setAttribute("aria-valuenow",done);
        track.firstChild.style.width = Math.min(100,100*done/total)+"%";
    } else track.firstChild.style.width = "0";
    return track;
}

function taskInfo(task, data) {
    const phase = task.operation_phase;
    if (!data.worker_online) return ["状态未知","red","最后一次已知进度","gray"];
    if (task.state==="PARTIAL") return ["部分完成","amber","保留检查点，需经正常入口重新校验接续","gray"];
    if (phase==="REVIEW_FAILED") return ["审核需复核","amber","请重新审核或返回补扫","gray"];
    if (task.state==="AWAITING_REVIEW") return ["待确认发布","violet","原补扫停在审核边界","violet"];
    if (data.background_paused && !task.permitted) {
        if (task.in_flight || task.state==="RUNNING") return ["正在收尾","amber","当前步骤结算后暂停","amber"];
        return [task.overview?"已暂停":"等待继续","","等待继续","gray"];
    }
    if (task.state==="PAUSED") return ["等待继续","","此任务已单独暂停","gray"];
    if (task.state==="QUEUED") return ["排队中","",task.queue_reason || task.phase,"gray"];
    if (["SUBMIT","PUBLISHING","CONFIRM_COVERAGE"].includes(phase) || task.action==="workflows.tags.source_set_build")
        return ["正在发布","violet",phase==="CONFIRM_COVERAGE"?"核对新索引覆盖":"构建新一代索引，旧索引仍可搜索","violet"];
    if (phase==="REVIEW" || (task.overview && task.overview.preparing))
        return ["正在准备审核","violet","结算在途作业并生成冻结摘要","violet"];
    if (task.permitted) return ["定向放行中","amber",(task.phase || "正在处理")+" · 获准继续派发","blue"];
    if(task.overview && task.operation_phase==="PLAN" && task.in_flight===false)
        return ["等待调度","",task.phase||"等待后台调度","gray"];
    return ["运行中","blue",task.phase || "正在处理","blue"];
}

function currentActivity(history, auto) {
    const section = element("div");
    const banner = element("section","",{id:"banner",class:"banner",role:"status"});
    const tasks = box("stack");
    const index = element("section","",{id:"indexCard",class:"card pad"});
    const stats = element("section","",{id:"stats",class:"card pad"});
    const safety = element("section","",{id:"safety",class:"card pad"});
    const aside = element("aside","",{class:"stack"});
    stats.append(pair(element("h3","近期日志速览"),tiny("最近 100 条")),history.quick,
        element("p","日志计数不代表所有服务健康；状态以实际快照为准。",{class:"small muted"}));
    aside.append(index,stats,safety);
    section.append(banner,box("layout",tasks,aside));

    let snapshot, changedAt, sequence=0, loading=false, switching=false;
    const refresh = button("刷新任务",()=>load(true));
    const clock = () => changedAt ? changedAt.toLocaleTimeString("zh-CN",{hour12:false}) : "—";
    const action = (name,fn,primary=false) => {
        const b=button(name,fn);
        if(primary)b.className="primary";
        return b;
    };
    async function schedule(pause) {
        if(switching)return;
        switching=true;
        sequence++;
        banner.replaceChildren(element("h2",pause?"正在请求暂停":"正在恢复后台处理"));
        let failure;
        try{
            await call(pause?"background_pause":"background_resume");
            window.dispatchEvent(new Event("pvi-collection-scan"));
        }catch(error){failure=error.message;}
        finally{switching=false;}
        await load(true);
        if(failure)banner.append(element("p",failure,{role:"alert"}));
    }

    function showBanner(data) {
        const held=data.background_paused, active=data.in_flight || 0;
        const controls=row();
        let title="后台调度已开启", desc="后台按正常调度推进；不同任务不必同时执行。", color="", symbol="▶";
        let actual=active?active+" 项在途":"无已知在途";
        if(!data.worker_online){
            title="状态未知 · 后台连接不可用";color="red";symbol="?";actual="未知";
            desc="无法确认是否仍有任务执行。以下为最后一次已知快照。";
            controls.append(action("重试连接",()=>load(true)));
        }else if(held && data.selective){
            title="普通队列已暂停 · 1 项任务获准执行";color="amber";symbol="↻";actual="1 项定向放行";
            desc="普通队列等待继续；指定任务仍可派发和提交成果。";
            controls.append(action("撤销定向放行",()=>schedule(true)),action("继续全部后台",()=>schedule(false),true));
        }else if(held && active){
            title="正在暂停，等待当前步骤完成";color="amber";symbol="◷";
            desc="已停止派发新步骤，当前步骤尚未结算完成，进度可能继续变化。";
            controls.append(action("取消暂停请求",()=>schedule(false)));
        }else if(held){
            title="后台已暂停";color="gray";symbol="Ⅱ";
            desc="当前没有可执行或在途的后台作业。审核状态独立保留。";
            controls.append(action("继续后台",()=>schedule(false),true));
        }else{
            if(data.totals.AWAITING_REVIEW)desc="当前合集等待发布确认，其他队列仍可正常处理。";
            if(data.items.some(t=>t.operation_phase==="PUBLISHING" || t.action==="workflows.tags.source_set_build"))
                desc="阶段索引正在构建，其他任务按各自调度状态执行。";
            controls.append(action("暂停后台",()=>schedule(true),true));
        }
        banner.className="banner "+color;
        const policy=!data.worker_online?"未知":held?"普通派发暂停":"正常调度";
        const stamp=!data.worker_online?"最后快照 "+clock():auto.checked?"快照 "+clock():"自动刷新已关闭 · 数据可能滞后";
        banner.replaceChildren(row(box("icon",symbol),box("copy",element("h2",title),element("p",desc)),controls),
            box("meta",element("span","调度策略："+policy),element("span","实际执行："+actual),element("span",stamp)));
    }
    function collection(task,data){
        const view=task.overview;
        const [label,color,phase,barColor]=taskInfo(task,data);
        const card=element("section","",{class:"card collection-task","data-task":task.id});
        const open=kind=>require("./pvi_tag_operation.js").showTagOperation(task.id,kind,()=>load(true));
        const review=action(({REVIEW:"查看审核准备",AWAITING_REVIEW:"查看冻结摘要",REVIEW_FAILED:"查看失效审核",
            SUBMIT:"查看发布进度",PUBLISHING:"查看发布进度",CONFIRM_COVERAGE:"查看发布进度"})[task.operation_phase] ||
            (view.preparing?"查看审核准备":"审核已保存结果"),async()=>{
            if(view.can_review){
                review.disabled=true;
                try{await call("precise_command",task.id,{action:"stage_review"});}
                catch(error){banner.append(element("p",error.message,{role:"alert"}));review.disabled=false;return;}
                await load(true);
            }
            open("review");
        });
        review.disabled=!data.worker_online || task.state==="PARTIAL" || label==="正在收尾" ||
            (!view.can_review && !view.preparing && ["PLAN","VERIFY",null].includes(task.operation_phase));
        const badge=chip(label,color);
        badge.classList.add("pvi-system-task-state");
        card.append(box("cardhead",pair(box("",row(element("h2",task.title),badge),
            small([task.collection,view.models.map(m=>modelName(m.name)).join(" + ")].filter(Boolean).join(" · "))),
            row(review,button("执行详情",()=>open("details")),button("日志",()=>history.forTask(task.id))))));
        const pad=box(data.worker_online?"pad":"pad stale");
        const total=view.scope,done=view.ready;
        const both=view.models.length===2?"双来源":"全部来源";
        const percent=total && Number.isInteger(done)?(100*done/total).toFixed(1)+"%":"—";
        const count=n=>nf(n)+" / "+nf(total)+" 张";
        pad.append(box("phase",element("span","当前阶段"),element("strong",phase)),
            pair(box("row baseline",element("span",percent,{class:"big"}),element("span","合集"+both+"就绪（账本估计）",{class:"muted small"})),
                element("strong",count(done),{class:"small"})),
            bar(done,total,barColor,"合集覆盖 "+percent),
            small(total && Number.isInteger(done)?"预计 "+nf(Math.max(0,total-done))+" 张尚未"+both+"就绪 · 最终以核验为准":"正在核验合集范围"));
        const kpi=(key,value,unit,css="")=>box("kpi "+css,small(key),box("val",value),tiny(unit));
        const timing=barColor==="blue" ? task.throughput : "";
        const pending=view.pending==null?null:view.pending+(view.historical_pending||0);
        const speed=view.rate==null?"正在估算":view.rate.toFixed(1)+" 对/分";
        const eta=view.eta_minutes==null?"样本不足":nf(view.eta_minutes)+" 分钟（粗估）";
        const checking=timing && !view.saved;
        pad.append(box("kpis",kpi("本轮新增预测",nf(view.saved),"图像－来源对"),
            kpi("已保存待发布（至少）",nf(pending),"预测对 · 非冻结范围"),
            checking?kpi("核验进度",nf(view.verified)+" 张",timing,"speed"):
                kpi("近期吞吐 / ETA",timing?speed:"—",timing?eta:"不计时","speed")));
        for(const model of view.models){
            const name=modelName(model.name);
            pad.append(box("source",pair(element("strong",name),element("span",count(model.ready),{class:"small muted"})),
                bar(model.ready,total,barColor,name+" 覆盖")));
        }
        let hint="已保存预测不等于已发布标签。";
        if(!data.worker_online)hint="显示历史数据，不代表当前状态。";
        else if(label==="正在收尾")hint="已在途步骤的进度仍可能更新。";
        else if(label==="定向放行中")hint="指定任务仍可派发新步骤和提交成果。";
        else if(label==="待确认发布")hint="审核不是全局暂停；确认后需构建索引。";
        else if(label==="已暂停")hint="进度已保存，继续后台后从断点接续。";
        card.append(pad,box("hint row between",element("span",hint),element("span","快照 "+clock())));
        return card;
    }

    function otherTasks(others, parents, data){
        const queue=element("section","",{class:"card",id:"queue"});
        const count=Object.values(data.totals).reduce((n,v)=>n+v,0)-parents.filter(t=>t.state!=="PARTIAL").length;
        queue.append(box("queuehead row between",element("strong","其他后台任务",{class:"sectiontitle"}),
            element("span",nf(count)+" 项"+(parents.length?" · 不含当前合集内部任务":""),{class:"small muted"})));
        for(const task of others){
            const [label,color,phase]=taskInfo(task,data);
            const name=task.title+(task.model?" · "+modelName(task.model):"");
            const description=[task.collection,task.queue_reason || phase].filter(Boolean);
            const info=box("",element("strong",name),box("desc",description.join(" · ")));
            info.title="更新于 "+localTime(task.updated_at);
            if(task.progress || task.source_root || task.outcome || (task.counts||[]).length){
                const details=element("details");
                details.append(element("summary","进度与范围"),metrics(task));
                if(task.source_root)details.append(small(task.source_root),small((task.scope_selection||[]).map(x=>
                    (x.relative_path||"合集根目录")+(x.recursive?"（含子目录）":"")).join("、")));
                if(task.outcome)details.append(small(task.outcome));
                info.append(details);
            }
            const actions=row(button("查看日志",()=>history.forTask(task.id)));
            if(["workflows.library_ingest","people.scan","assets.rendition_prepare"].includes(task.action)){
                const cancel=button("取消任务",()=>cancelTask(task));
                cancel.disabled=!data.worker_online;
                actions.append(cancel);
            }
            const line=box("taskline",info,chip(label,color),actions);
            line.dataset.task=task.id;
            queue.append(line);
        }
        if(!count)queue.append(box("hint",data.worker_online?"暂无其他后台任务":"暂时无法确认队列状态"));
        if(count>others.length)queue.append(box("hint","已显示 "+others.length+" 项，共 "+count+" 项"));
        for(const task of parents){
            const detail=element("details");
            detail.append(element("summary",(parents.length>1?task.collection:"当前合集")+"内部执行详情（不重复计入独立队列）"),
                element("p","更新于 "+localTime(task.updated_at)),button("打开详情",()=>
                    require("./pvi_tag_operation.js").showTagOperation(task.id,"details",()=>load(true))));
            queue.append(box("hint",detail));
        }
        return queue;
    }

    function cancelTask(task){
        const dialog=element("dialog","",{class:"pvi-tag-dialog","aria-label":"取消后台任务"});
        const feedback=element("p","",{role:"status"});
        const close=button("返回",()=>dialog.close());
        const stop=button("确认取消",async()=>{
            close.disabled=stop.disabled=true;
            try{await call("job_cancel",task.id);dialog.close();await load(true);}
            catch(error){feedback.textContent=error.message;close.disabled=stop.disabled=false;}
        });
        dialog.append(element("h2","取消后台任务"),element("p",task.title),feedback,close,stop);
        dialog.addEventListener("cancel",event=>{if(stop.disabled)event.preventDefault();});
        dialog.addEventListener("close",()=>dialog.remove(),{once:true});
        document.body.append(dialog);dialog.showModal();close.focus();
    }

    function render(data){
        showBanner(data);
        const parents=data.items.filter(t=>t.overview);
        const others=data.items.filter(t=>!t.overview);
        const expanded=new Set([...tasks.querySelectorAll("details[open]")].map(d=>d.dataset.key));
        const focus=document.activeElement;
        const focusTask=focus && focus.closest("[data-task]");
        const activeAction=focusTask && focus.getAttribute("aria-label");
        tasks.replaceChildren(...parents.map(t=>collection(t,data)),otherTasks(others,parents,data));
        for(const detail of tasks.querySelectorAll("details")){
            const task=detail.closest("[data-task]");
            detail.dataset.key=task?task.dataset.task:detail.firstChild.textContent;
            detail.open=expanded.has(detail.dataset.key);
        }
        if(activeAction)for(const b of tasks.querySelectorAll("button")){
            const task=b.closest("[data-task]");
            if(task && task.dataset.task===focusTask.dataset.task && b.getAttribute("aria-label")===activeAction)
                b.focus({preventScroll:true});
        }
        const tag=data.tag_index;
        const metric=(name,value)=>box("",name,element("br"),element("strong",value));
        const state=!data.worker_online?chip("状态未知","red"):tag.published_at?chip("当前生效","green"):chip("尚未发布","");
        index.replaceChildren(pair(element("h3","标签搜索索引"),state),box("hr"),small("全库已发布覆盖"),
            box("sidevalue",nf(tag.searchable_assets)+" ",element("span","张",{class:"small muted"})),
            tiny("全库范围 · 不使用当前合集总数计算百分比"),
            box("metrics",metric("活动投影",(tag.projection_id||"—").slice(0,8)),metric("预测水位",nf(tag.prediction_revision))),
            box("hr"),small(data.items.some(t=>t.operation_phase==="PUBLISHING" || t.action==="workflows.tags.source_set_build")?
                "新代构建中，旧索引保持可读。":"本合集待发布数量见左侧；实际整代影响以冻结摘要为准。"));
        index.removeAttribute("title");
        if(tag.published_at) index.title="发布于 "+localTime(tag.published_at);
        if(tag.pending){
            const state={FAILED:"发布待重试",CANCELLED:"发布待重试",QUEUED:"等待发布",RUNNING:"发布中"};
            index.append(small("已保存 "+nf(tag.pending.changes)+" 条标签变化"+(Number.isInteger(tag.pending.assets)?
                "，涉及 "+nf(tag.pending.assets)+" 张图片":"")+" · "+(state[tag.pending.state]||"等待合并发布")));
        }
        const safe=!data.worker_online?"连接不可用，不能确认退出安全性。":
            data.background_paused&&!data.selective&&!data.in_flight?"当前未见在途后台作业。仍建议使用托盘「安全退出」。":
            "关闭窗口可能与退出后台不同。使用托盘「安全退出」完成实际收尾。";
        const how=small("在 Windows 通知区域右键 Vistara-pvi，选择「安全退出」，等待托盘图标消失。");
        how.hidden=!safety.querySelector("[aria-expanded=true]");
        const help=button("查看退出说明",()=>{how.hidden=!how.hidden;help.setAttribute("aria-expanded",String(!how.hidden));});
        help.setAttribute("aria-expanded",String(!how.hidden));
        safety.replaceChildren(element("h3","关闭与退出"),element("p",safe,{class:"small muted"}),help,how);
    }

    async function load(force=false){
        if(!section.isConnected || switching || (!force && (loading || document.hidden)))return;
        const serial=++sequence;
        loading=refresh.disabled=true;
        try{
            const data=await call("system_activity");
            if(data.worker_online && !data.items.some(t=>t.overview) && history.partial){
                const last=history.partial;
                const detail=await call("precise_status",last.id,{},{}).catch(()=>null);
                if(detail && detail.state==="PARTIAL" && detail.summary && detail.summary.overview){
                    data.items.push({id:last.id,action:last.action,title:"精准补扫标签",state:"PARTIAL",
                        collection:detail.name,operation_phase:"PARTIAL",updated_at:last.at,overview:detail.summary.overview});
                }
            }
            if(serial!==sequence || !section.isConnected)return;
            changedAt=new Date();
            snapshot=data;
            render(data);
        }catch(error){
            if(serial!==sequence || !section.isConnected)return;
            snapshot=Object.assign({items:[],totals:{},tag_index:{}},snapshot,{worker_online:false});
            render(snapshot);
        }finally{if(serial===sequence)loading=refresh.disabled=false;}
    }
    auto.addEventListener("change",()=>{if(snapshot)showBanner(snapshot);if(auto.checked)load();});
    return {section,load,refresh};
}

function systemLogs() {
    const panel = element("section", "", {class:"card logs","aria-labelledby":"pvi-history-heading"});
    const list = element("tbody", "", {class: "pvi-system-log-list"});
    const status = element("p", "", {role: "status"});
    const module = select("模块", Object.assign({all: "全部模块"}, modules), "all");
    let severity = "all";
    let rows = [], queryKey="", searchTimer;
    const openDetails=new Set();
    const level=select("日志等级筛选",Object.assign({all:"全部级别"},levels,{RESOLVED:"已解决"}),"all");
    const quick=box("logstats");
    const quickValues={};
    let partial=null;
    function filterLevel(value){
        severity=level.input.value=value;
        for(const b of quick.children)b.setAttribute("aria-pressed",String(b.dataset.level===value));
        void load();
    }
    level.input.onchange=()=>filterLevel(level.input.value);
    for(const [value,label] of Object.entries(levels)){
        const badge=button(label,()=>{filterLevel(value);panel.scrollIntoView({block:"start"});});
        badge.dataset.level=value;
        quickValues[value]=element("b","—");
        badge.replaceChildren(element("span",label,{class:"tiny muted"}),quickValues[value]);
        quick.append(badge);
    }
    const phrase = element("input", "", {type: "search", placeholder: "搜索任务、状态或任务 ID",
        "aria-label": "日志关键词", maxlength: "120"});
    let cursor = null, generation = 0;
    const next = button("加载更早的日志", () => load(true));
    const exportButton=button("导出日志",exportLogs,"导出当前筛选中已加载的日志");
    exportButton.disabled=true;
    const filtersKey=()=>JSON.stringify(currentFilters());

    function currentFilters(){
        return {module:module.input.value,level:severity,q:phrase.value.trim()};
    }

    function updateExport(){
        exportButton.disabled=!rows.length||queryKey!==filtersKey();
    }
    next.hidden = true;
    const refresh = button("刷新记录", () => load());
    const dedupe=element("input","",{type:"checkbox",checked:""});
    const duplicates=element("label");
    duplicates.append(dedupe,"折叠连续同类记录");
    const density=button("舒适 / 紧凑",()=>{
        panel.dataset.density=panel.dataset.density==="compact"?"comfortable":"compact";
        density.setAttribute("aria-pressed",String(panel.dataset.density==="compact"));
    });
    const matched=element("span","",{class:"small muted"});
    const setExpansion=open=>list.querySelectorAll("details").forEach(d=>{d.open=open;});
    duplicates.className="checkrow";
    const utility=row(duplicates,density,button("全部展开",()=>setExpansion(true)),button("全部收起",()=>setExpansion(false)));
    dedupe.addEventListener("change",()=>paint());
    const filters=element("form","",{class:"filters"});

    function showFailures(row, group, label) {
        const dialog = element("dialog", "", {"aria-label": "入库失败文件"});
        const entries = element("ul");
        const message = element("p", "", {role: "status"});
        let after = "", operation;
        const retry = button("仅重试本组失败文件", async () => {
            if (!operation || retry.disabled) return;
            retry.disabled = true;
            message.textContent = "正在提交本组重试…";
            try {
                const receipt = await call("collection_retry", operation, {job_id: row.id, failure_group: group});
                message.textContent = "已提交本组重试，原始回执保留。新任务 " + receipt.job_id;
                window.dispatchEvent(new Event("pvi-collection-scan"));
            } catch (error) {
                message.textContent = error.message;
                retry.disabled = false;
            }
        });
        retry.hidden = true;
        const more = button("加载更多", loadPage);
        async function loadPage() {
            more.disabled = true;
            message.textContent = "正在读取失败文件…";
            try {
                const page = await call("log_ingest_failures", row.id, {}, {group, after, limit: 50});
                operation = page.retry_operation;
                retry.hidden = !operation;
                for (const file of page.items) {
                    const entry = element("li");
                    const reason = row.errors.find(error => error.code === file.code);
                    entry.append(element("strong", file.path || "历史回执未记录路径"),
                        element("p", file.message || (reason ? reason.message : file.code)), element("code", file.code));
                    entries.append(entry);
                }
                after = page.next_cursor;
                more.hidden = !after;
                message.textContent = "已显示 " + number.format(entries.children.length) + " 条原始失败回执";
            } catch (error) {
                message.textContent = error.message;
                more.textContent = "重新读取";
            } finally {
                more.disabled = false;
            }
        }
        dialog.append(element("h3", label), element("p", row.collection || row.title),
            button("关闭", () => dialog.close()), retry, entries, message, more);
        panel.append(dialog);
        dialog.addEventListener("close", () => dialog.remove(), {once: true});
        dialog.showModal();
        loadPage();
    }

    function render(row) {
        const item = element("tr", "", {"data-level": row.level});
        const body=element("div","",{class:"log-event"});
        const key=row.key||row.at+"-"+row.action+"-"+row.id;
        const heading = element("div", "", {class: "pvi-system-log-title"});
        heading.append(element("strong", row.title));
        if (row.status === "PARTIAL" || row.status === "FAILED") {
            heading.append(row.status === "PARTIAL" ? chip("部分完成","amber") : chip("异常","red"));
        }
        if (row.import_resolution) {
            const badge = element("small", row.import_resolution === "RESOLVED" ? "已解决" : "部分已解决",
                {class: "log-resolution"});
            if (row.import_resolution === "RESOLVED") badge.prepend(element("span", "√ ",
                {class: "log-resolved-check", "aria-hidden": "true"}));
            heading.append(badge);
        }
        const cell=(...nodes)=>{const td=element("td");td.append(...nodes);return td;};
        const when=element("time",localTime(row.at),{datetime:row.at});
        const tone={WARNING:"amber",ERROR:"red"}[row.level]||"";
        item.append(cell(when),cell(chip(levels[row.level]||row.level,tone)),cell(modules[row.module]||row.module),cell(body));
        body.append(heading);
        if(row.action==="workflows.tags.collection_complete"){
            body.append(button("查看补扫操作",()=>require("./pvi_tag_operation.js").showTagOperation(row.id)));
        }
        if (row.collection && !row.title.includes(row.collection)) body.append(element("small",row.collection));
        const batch=row.prediction_batch;
        const batchLabel=batch?["补扫子任务",batch.model,batch.device&&batch.device.toUpperCase(),
            batch.images!=null?"本批 "+number.format(batch.images)+" 张":""].filter(Boolean).join(" · "):"";
        if(batch){
            body.append(element("p",batchLabel),button("查看所属补扫",()=>
                require("./pvi_tag_operation.js").showTagOperation(batch.operation_id)));
        }
        if (row.phase) body.append(element("p",row.phase));
        const numbers = metrics(row);
        if (numbers.childElementCount) body.append(numbers);
        if (row.outcome) body.append(element("p",row.outcome));
        for (const error of row.errors) {
            body.append(element("p", (error.count ? number.format(error.count) + " 项 · " : "") + error.message+
                (error.message==="请查看关联任务和错误码。"?" "+error.code:"")));
        }
        if (row.action === "workflows.library_ingest" && (row.progress || row.import_resolution || row.ingest_failures)) {
            body.append(button("查看跳过格式与支持格式", async () => {
                const dialog = element("dialog", "", {"aria-label": "扫描文件格式"});
                const content = element("div", "正在读取格式明细…");
                dialog.append(element("h3", "扫描文件格式"), content, button("关闭", () => dialog.close()));
                panel.append(dialog);
                dialog.addEventListener("close", () => dialog.remove(), {once: true});
                dialog.showModal();
                try {
                    const data = await call("log_ingest_formats", row.id);
                    const skipped = Object.entries(data.skipped).map(([ext, n]) => ext + " × " + number.format(n));
                    content.replaceChildren(element("h4", "本次按格式跳过"),
                        element("p", skipped.join("、") || "无"),
                        element("h4", "当前可尝试入库的扩展名"),
                        element("p", data.supported.map(ext => "." + ext).join("、")));
                } catch (error) { content.textContent = error.message; }
            }));
        }
        if (row.ingest_failures) {
            const labels = {decode:"解码失败", limit:"超出限制", format:"格式问题", other:"其他失败"};
            for (const [group, count] of Object.entries(row.ingest_failures.groups)) {
                if (count) body.append(button((row.import_resolution ? "查看原扫描" : "查看") + labels[group] + "文件",
                    () => showFailures(row, group, labels[group])));
            }
        }
        if (row.id) {
            const details = element("details");
            details.append(element("summary", "技术详情"), element("code", row.action + " · " + row.id));
            if(batch)details.append(element("div","所属补扫 "+batch.operation_id),element("div","预测运行 "+batch.run_id));
            for (const error of row.errors) details.append(element("div", error.code));
            details.open=openDetails.has(key);
            details.addEventListener("toggle",()=>{if(details.open)openDetails.add(key);else openDetails.delete(key);});
            body.append(details);
        }
        item.append(cell(button("复制",async()=>{
            try{
                await navigator.clipboard.writeText([localTime(row.at),row.title,row.collection,row.action,row.id,
                    batchLabel,batch&&batch.operation_id,batch&&batch.run_id,
                    row.phase,row.outcome, ...Array.from(numbers.children, node=>node.textContent),
                    ...row.errors.map(error=>error.code+" "+error.message)].filter(Boolean).join(" · "));
                status.textContent="已复制日志。";
            }catch(error){status.textContent=error.message;}
        },"复制 "+row.title)));
        return item;
    }

    function paint(){
        const groups=[];
        for(const row of rows){
            const batch=row.prediction_batch;
            const key=JSON.stringify([row.level,row.module,row.title,row.action,row.collection,row.outcome,row.errors,
                batch&&[batch.operation_id,batch.model,batch.device],localTime(row.at).slice(0,10),
                row.import_resolution,row.counts,row.phase,row.progress,row.state==="RUNNING"?row.id:null]);
            const tail=groups[groups.length-1];
            if(dedupe.checked&&tail&&tail.key===key)tail.entries.push(row);
            else groups.push({key,entries:[row]});
        }
        list.replaceChildren(...groups.map(({entries})=>{
            const item=render(entries[0]);
            if(entries.length>1){
                const repetitions=element("details");
                const tasks=new Set(entries.map(row=>row.id).filter(Boolean)).size;
                const group=entries[0].prediction_batch?"同一补扫的 "+tasks+" 个预测子任务":
                    tasks>1?tasks+" 个关联对象":tasks?"同一关联对象":"同类事件";
                repetitions.append(element("summary","已加载的相邻同类记录共 "+entries.length+" 条 · "+group+
                    " · 展开其余 "+(entries.length-1)+" 条"));
                const children=element("table");
                children.append(...entries.slice(1).map(render));
                repetitions.append(children);
                item.querySelector(".log-event").append(repetitions);
            }
            return item;
        }));
        matched.textContent="显示 "+number.format(groups.length)+" 条"+(groups.length<rows.length?" · 共 "+rows.length+" 条":"");
    }

    async function load(append=false, quietly=false){
        const query=currentFilters();
        const key=JSON.stringify(query);
        if(append&&(!cursor||key!==queryKey))return;
        if(quietly&&(next.disabled||list.contains(document.activeElement)||key!==queryKey))return;
        const revision=++generation;
        next.disabled=true;
        updateExport();
        if(!quietly)status.textContent="正在读取日志…";
        try{
            if(append&&cursor)query.before=cursor;
            const data=await call("system_logs",null,{},query);
            if(!panel.isConnected||revision!==generation||key!==filtersKey())return;
            const previous=quietly?JSON.stringify(rows):"";
            if(append){
                rows=rows.concat(data.items);
                cursor=data.next;
            }else{
                const last=data.items[data.items.length-1];
                const overlap=quietly&&last?rows.findIndex(row=>row.key===last.key):-1;
                // An older cursor is valid only when it follows the refreshed rows.
                if(data.next&&overlap>=0){
                    const keys=new Set(data.items.map(row=>row.key));
                    rows=data.items.concat(rows.slice(overlap+1).filter(row=>!keys.has(row.key)));
                }else{
                    rows=data.items;
                    cursor=data.next;
                }
            }
            queryKey=key;
            updateExport();
            if(!quietly||previous!==JSON.stringify(rows))paint();
            status.textContent=rows.length?"":"此筛选条件下没有日志。";
            next.hidden=!cursor;
        }catch(error){
            if(revision===generation)status.textContent=error.message;
        }finally{
            if(revision===generation)next.disabled=false;
        }
    }

    async function readQuick(){
        try{
            const {items}=await call("system_logs",null,{},{limit:100});
            if(!panel.isConnected)return;
            const latest=items.find(item=>item.action==="workflows.tags.collection_complete");
            partial=latest && latest.status==="PARTIAL" ? latest : null;
            const count={INFO:0,WARNING:0,ERROR:0};
            for(const row of items)count[row.level]++;
            for(const [level,value] of Object.entries(quickValues))value.textContent=number.format(count[level]);
        }catch(_){}
    }
    function exportLogs(){
        if(queryKey!==filtersKey())return;
        if(!rows.length){status.textContent="当前没有可导出的日志。";return;}
        const url=URL.createObjectURL(new Blob([JSON.stringify(rows,null,2)],{type:"application/json"}));
        const filename="pvi-logs-"+new Date().toISOString().slice(0,10)+".json";
        const link=element("a","",{href:url,download:filename});
        panel.append(link);link.click();link.remove();
        setTimeout(()=>URL.revokeObjectURL(url),30000);
        status.textContent="已导出当前筛选中加载的 "+number.format(rows.length)+" 条日志。";
    }
    module.input.onchange=()=>load();
    phrase.addEventListener("input",()=>{
        updateExport();
        clearTimeout(searchTimer);
        searchTimer=setTimeout(()=>load(),240);
    });
    filters.addEventListener("submit",event=>{event.preventDefault();clearTimeout(searchTimer);load();});
    const clear=button("清空",()=>{phrase.value="";module.input.value="all";clearTimeout(searchTimer);filterLevel("all");phrase.focus();});
    module.input.setAttribute("aria-label","模块");
    level.input.setAttribute("aria-label","日志等级筛选");
    filters.append(phrase,module.input,level.input,clear,refresh);
    const table=element("table"),head=element("thead"),columns=element("tr");
    for(const label of ["时间","级别","模块","事件与摘要","操作"])columns.append(element("th",label));
    head.append(columns);table.append(head,list);
    const footer=element("footer","",{class:"log-footer"});
    footer.append(status,next);
    panel.append(box("cardhead row between",row(element("h2","运行记录",{id:"pvi-history-heading"}),matched),utility),
        filters,box("scroll",table),footer);
    monitorNodeRemoval(panel,()=>clearTimeout(searchTimer));
    return {
        panel,quick,readQuick,exportButton,load,
        get partial(){return partial;},
        open(filter = "all", severity = "all", keyword = "") {
            module.input.value = filter;
            if (!module.input.value) module.input.value = "all";
            phrase.value=keyword;
            filterLevel(Object.prototype.hasOwnProperty.call(levels,severity)?severity:"all");
        },
        forTask(id) {
            this.open("all", "all", id);
            panel.scrollIntoView({block:"start"});
            phrase.focus();
        },
    };
}

function render(ctx) {
    activate("system");
    nav.setTitle("系统日志");
    const history = systemLogs();
    const page=element("main","",{class:"v2-log main",role:"region","aria-label":"后台任务"});
    const auto=element("input","",{type:"checkbox",checked:""});
    const activity=currentActivity(history,auto);
    const interval=element("label","",{class:"checkrow"});
    interval.append(auto,"自动刷新（5 秒）");
    const header=box("heading row between",
        box("",element("h1","后台任务与系统日志"),small("管理本地 AI 计算、搜索索引及模块运行记录")),
        row(interval,activity.refresh,history.exportButton));
    page.append(header,activity.section,history.panel);
    document.getElementById("content-holder").replaceChildren(page);
    const query=new URLSearchParams(ctx.path.split("?")[1]);
    void activity.load();
    void history.readQuick();
    history.open(query.get("module")||"all",query.get("level")||"all",query.get("q")||"");
    const timer=setInterval(()=>{
        if(!auto.checked||document.hidden||!page.isConnected)return;
        void activity.load();
        void history.load(false,true);
        void history.readQuick();
    },5000);
    monitorNodeRemoval(page,()=>clearInterval(timer));
}

module.exports = {render, taskInfo};
