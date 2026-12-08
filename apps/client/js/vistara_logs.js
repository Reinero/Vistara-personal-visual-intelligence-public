"use strict";

const {element, button, select} = require("./pvi_browse.js");
const {call} = require("./pvi_workstation.js");
const {monitorNodeRemoval} = require("./util/views.js");
const nav = require("./models/top_navigation.js");
const {activate, icon} = require("./vistara_shell.js");

const modules = {library: "图库与入库", tags: "标签与模型", people: "人物",
    assets: "图像与组织", albums: "相册", evaluation: "评测", system: "系统与其他"};
const levels = {INFO: "一般", WARNING: "警告", ERROR: "错误"};
const number = new Intl.NumberFormat("zh-CN");

function localTime(value) {
    const date = new Date(value);
    return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function metrics(row) {
    const result = element("div", "", {class: "pvi-system-metrics"});
    if (row.progress) {
        const {done, total, unit} = row.progress;
        const label = "已处理 " + number.format(done) + (total ? " / " + number.format(total) : "") + " " + unit;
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

function currentActivity(openHistory, published) {
    const section = element("section", "", {class: "pvi-system-activity", "aria-labelledby": "pvi-activity-heading"});
    const header = element("header", "", {class: "pvi-system-activity-header"});
    const heading = element("h2", "后台任务", {id: "pvi-activity-heading", tabindex: "-1"});
    const summary = element("p", "正在读取后台任务…", {role: "status"});

    const items = element("ul", "", {class: "pvi-system-active-list"});
    const overflow = element("p");
    const refresh = button("刷新任务", () => load());
    let loading = false;
    const cardsById = new Map();
    let held = false;
    const toggle = button("暂停后台处理", async () => {
        toggle.disabled = true;
        try {
            const result = await call(held ? "background_resume" : "background_pause");
            held = result.paused;
            window.dispatchEvent(new Event("pvi-collection-scan"));
            await load();
        } catch (error) { summary.textContent = error.message; }
        finally { toggle.disabled = false; }
    });
    toggle.className = "pvi-background-toggle";
    toggle.disabled = true;
    const glyph = icon("pause");
    const actionLabel = element("span", "暂停");
    toggle.replaceChildren(glyph, actionLabel);
    const headingControls = element("div", "", {class:"pvi-background-heading"});
    headingControls.append(heading, toggle);
    header.append(headingControls, refresh);
    section.append(header, summary, items, overflow);

    function task(row) {
        const entry = element("li", "", {"data-state": row.state, "data-task": row.id});
        const content = element("div", "", {class: "pvi-system-task-content"});
        const title = element("div", "", {class: "pvi-system-task-title"});
        title.append(element("h3", row.title), element("span", row.next_ready ? "预计下一项" : row.status, {class: "pvi-system-task-state"}));
        content.append(title);
        if (row.collection) content.append(element("p", row.collection, {class: "pvi-system-collection"}));
        if (row.source_root) {
            content.append(element("p", "来源目录 · " + row.source_root));
            const selected = (row.scope_selection || []).map(item =>
                (item.relative_path || "合集根目录") + (item.recursive ? "（含子目录）" : ""));
            if (selected.length) content.append(element("p", "入库范围 · " + selected.join("、")));
            if (!row.counts.some(count => count.label === "本次新生成缩略图"))
                content.append(element("p", "缩略图来源尚无逐项记录"));
        }
        if (row.model) content.append(element("p", row.model, {class: "pvi-system-collection"}));
        if (row.phase) content.append(element("p", held && row.state === "PAUSED" ? "后台已暂停，等待继续" : row.phase));
        if (row.queue_reason) content.append(element("p", row.queue_reason, {class:"pvi-system-task-note"}));
        const numbers = metrics(row);
        if (numbers.childElementCount) content.append(numbers);
        if (row.outcome) content.append(element("p", row.outcome, {class: "pvi-system-task-note"}));
        content.append(element("time", "更新于 " + localTime(row.updated_at), {datetime: row.updated_at}));
        const actions = element("div", "", {class: "pvi-system-task-actions"});
        actions.append(button("查看任务日志", () => openHistory(row.id), "查看任务日志 " + row.title));
        if(["workflows.library_ingest","people.scan","assets.rendition_prepare"].includes(row.action)){
            actions.append(button("取消任务",()=>{
                const dialog=element("dialog","",{class:"pvi-tag-dialog","aria-label":"取消后台任务"});
                const feedback=element("p","",{role:"status"});
                const close=button("返回",()=>dialog.close());
                const stop=button("确认取消",async()=>{
                    close.disabled=stop.disabled=true;
                    try{
                        await call("job_cancel",row.id);
                        dialog.close();
                        void load();
                    }catch(error){
                        feedback.textContent=error.message;
                        close.disabled=stop.disabled=false;
                    }
                });
                dialog.append(element("h2","取消后台任务"),element("p",row.title),feedback,close,stop);
                dialog.addEventListener("cancel",event=>{if(stop.disabled)event.preventDefault();});
                dialog.addEventListener("close",()=>dialog.remove(),{once:true});
                document.body.append(dialog);dialog.showModal();close.focus();
            }));
        }
        entry.append(content, actions);
        return entry;
    }

    function render(data) {
        const running = data.totals.RUNNING || 0, waiting = data.totals.QUEUED || 0, paused = data.totals.PAUSED || 0;
        const review = data.totals.AWAITING_REVIEW || 0;
        const total = running + waiting + paused + review;
        summary.textContent = total ? [
            running && number.format(running) + " 项运行中",
            waiting && number.format(waiting) + " 项排队",
            paused && number.format(paused) + " 项暂停",
            review && number.format(review) + " 项待确认",
            !data.worker_online && "后台执行器未就绪",
        ].filter(Boolean).join(" · ") :
            data.worker_online ? "当前没有后台任务。" : "当前没有排队任务，后台执行器未就绪。";
        held = Boolean(data.background_paused);
        const action = held ? "继续后台处理" : "暂停后台处理";
        toggle.disabled = false;
        glyph.className = held ? "fa fa-play" : "fa fa-pause";
        actionLabel.textContent = held ? "继续" : "暂停";
        toggle.title = action;
        toggle.setAttribute("aria-label", action);
        if (held) summary.textContent = (running ? "正在暂停，等待当前步骤完成" : "后台处理已暂停") +
            (paused + waiting ? " · " + (paused + waiting) + " 项等待继续" : "") +
            (review ? " · " + number.format(review) + " 项待确认" : "");
        section.dataset.queue=total?"active":data.worker_online?"idle":"offline";
        const stamp = data.tag_index.published_at;
        published.textContent = stamp ? "标签搜索正在使用 " + localTime(stamp) + " 发布的索引。"
            : "暂无已发布的标签搜索索引。";
        if (Number.isInteger(data.tag_index.searchable_assets)) {
            published.textContent += " 已发布标签覆盖 " + number.format(data.tag_index.searchable_assets) + " 张。";
        }
        const pending = data.tag_index.pending;
        if (pending) {
            const phase = {RUNNING:"发布中",QUEUED:"等待发布",FAILED:"发布待重试",CANCELLED:"发布待重试"};
            const assets = Number.isInteger(pending.assets) ? "，涉及 " + number.format(pending.assets) + " 张图片" : "";
            published.textContent += " 已保存 " + number.format(pending.changes) + " 条标签变化" + assets + " · " +
                (phase[pending.state] || "等待合并发布") + "。";
        }
        const visible=new Set();
        data.items.forEach((row,index)=>{
            visible.add(row.id);
            const signature=JSON.stringify([held,row]);
            let entry=cardsById.get(row.id);
            if(!entry){
                entry={node:task(row),signature};
                cardsById.set(row.id,entry);
            }else if(entry.signature!==signature){
                const updated=task(row);
                entry.node.dataset.state=row.state;
                entry.node.firstElementChild.replaceWith(updated.firstElementChild);
                entry.signature=signature;
            }
            if(items.children[index]!==entry.node)items.insertBefore(entry.node,items.children[index]||null);
        });
        for(const [id,entry] of cardsById){
            if(!visible.has(id)){entry.node.remove();cardsById.delete(id);}
        }
        overflow.textContent = data.items.length < total ? "显示 " + data.items.length + " 项后台任务。" : "";
    }

    async function load() {
        if (!section.isConnected || document.hidden || loading) return;
        loading = true;
        refresh.disabled = true;
        try {
            const data = await call("system_activity");
            if (section.isConnected) render(data);
        } catch (error) {
            if (section.isConnected) summary.textContent = "暂时无法更新后台任务。可点击「刷新任务」重试。";
        } finally {
            loading = false;
            refresh.disabled = false;

        }
    }

    return {section, load};
}

function systemLogs() {
    const panel = element("section", "", {class:"log-workbench","aria-labelledby":"pvi-history-heading"});
    const list = element("ol", "", {class: "pvi-system-log-list"});
    const status = element("p", "", {role: "status"});
    const module = select("模块", Object.assign({all: "全部模块"}, modules), "all");
    let severity = "all";
    let rows = [], queryKey="", searchTimer;
    const openDetails=new Set();
    const levelChoices=element("div","",{class:"log-level-filters",role:"group","aria-label":"日志等级筛选"});
    const quick=element("div","",{class:"log-quick-filters"});
    const quickValues={};
    function filterLevel(value){
        severity=value;
        for(const b of [...levelChoices.children,...quick.children]){
            b.setAttribute("aria-pressed",String(b.dataset.level===value));
        }
        void load();
    }
    for(const [value,label] of Object.entries(Object.assign({all:"全部"},levels,{RESOLVED:"已解决"}))){
        const choice=button(label,()=>filterLevel(value));
        choice.dataset.level=value;
        levelChoices.append(choice);
        if(Object.hasOwn(levels,value)){
            const badge=button(label,()=>filterLevel(value));
            badge.dataset.level=value;
            const quantity=element("strong","—");
            badge.append(quantity);
            quickValues[value]=quantity;
            quick.append(badge);
        }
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
    duplicates.append(dedupe,"折叠连续重复项");
    const density=element("div","",{class:"log-density",role:"group","aria-label":"显示密度"});
    for(const [mode,label] of [["comfortable","舒适"],["compact","紧凑"]]){
        const choice=button(label,()=>{
            panel.dataset.density=mode;
            for(const option of density.children)option.setAttribute("aria-pressed",String(option===choice));
        });
        choice.setAttribute("aria-pressed",String(mode==="comfortable"));
        density.append(choice);
    }
    const utility=element("div","",{class:"log-tools"});
    const matched=element("span","");
    const setExpansion=open=>{
        list.querySelectorAll("details").forEach(detail=>{detail.open=open;});
    };
    utility.append(matched,duplicates,button("全部展开",()=>setExpansion(true)),
        button("全部收起",()=>setExpansion(false)),density);
    dedupe.addEventListener("change",()=>paint());
    const filters = element("form", "", {class: "pvi-system-log-filters"});

    function showFailures(row, group, label) {
        const dialog = element("dialog", "", {"aria-label": "入库失败文件"});
        const entries = element("ul");
        const message = element("p", "", {role: "status"});
        let after = "";
        const more = button("加载更多", loadPage);
        async function loadPage() {
            more.disabled = true;
            message.textContent = "正在读取失败文件…";
            try {
                const page = await call("log_ingest_failures", row.id, {}, {group, after, limit: 50});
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
            button("关闭", () => dialog.close()), entries, message, more);
        panel.append(dialog);
        dialog.addEventListener("close", () => dialog.remove(), {once: true});
        dialog.showModal();
        loadPage();
    }

    function render(row) {
        const item = element("li", "", {"data-level": row.level});
        const body=element("div","",{class:"log-event"});
        const key=row.key||row.at+"-"+row.action+"-"+row.id;
        const heading = element("div", "", {class: "pvi-system-log-title"});
        heading.append(element("strong", row.title));
        if (row.import_resolution) {
            const badge = element("small", row.import_resolution === "RESOLVED" ? "已解决" : "部分已解决",
                {class: "log-resolution"});
            if (row.import_resolution === "RESOLVED") badge.prepend(element("span", "√ ",
                {class: "log-resolved-check", "aria-hidden": "true"}));
            heading.append(badge);
        }
        item.append(element("time",localTime(row.at),{datetime:row.at}),
            element("span",levels[row.level]||row.level,{class:"pvi-system-level"}),
            element("span",modules[row.module]||row.module,{class:"log-module"}),body);
        body.append(heading);
        if(row.action==="workflows.tags.collection_complete"){
            body.append(button("查看补扫操作",()=>require("./pvi_tag_operation.js").showTagOperation(row.id)));
        }
        if (row.collection) body.append(element("small",row.collection));
        if (row.phase) body.append(element("p",row.phase));
        const numbers = metrics(row);
        if (numbers.childElementCount) body.append(numbers);
        if (row.outcome) body.append(element("p",row.outcome));
        for (const error of row.errors) {
            body.append(element("p", (error.count ? number.format(error.count) + " 项 · " : "") + error.message));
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
            for (const error of row.errors) details.append(element("div", error.code));
            details.open=openDetails.has(key);
            details.addEventListener("toggle",()=>{if(details.open)openDetails.add(key);else openDetails.delete(key);});
            body.append(details);
        }
        item.append(button("复制",async()=>{
            try{
                await navigator.clipboard.writeText([localTime(row.at),row.title,row.collection,row.action,row.id,
                    row.phase,row.outcome, ...Array.from(numbers.children, node=>node.textContent),
                    ...row.errors.map(error=>error.code+" "+error.message)].filter(Boolean).join(" · "));
                status.textContent="已复制日志。";
            }catch(error){status.textContent=error.message;}
        },"复制 "+row.title));
        return item;
    }

    function paint(){
        const groups=[];
        for(const row of rows){
            const key=JSON.stringify([row.level,row.module,row.title,row.action,row.collection,row.outcome,row.errors,
                row.import_resolution,row.counts,row.phase,row.progress,row.state==="RUNNING"?row.id:null]);
            const tail=groups[groups.length-1];
            if(dedupe.checked&&tail&&tail.key===key)tail.entries.push(row);
            else groups.push({key,entries:[row]});
        }
        list.replaceChildren(...groups.map(({entries})=>{
            const item=render(entries[0]);
            if(entries.length>1){
                const repetitions=element("details");
                repetitions.append(element("summary","另有 "+(entries.length-1)+" 条连续同类记录"));
                const children=element("ol");
                children.append(...entries.slice(1).map(render));
                repetitions.append(children);
                item.querySelector(".log-event").append(repetitions);
            }
            return item;
        }));
        matched.textContent="已加载 "+number.format(rows.length)+" 条"+(groups.length<rows.length?" · 显示 "+groups.length+" 组":"");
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
    const clear=button("清空",()=>{phrase.value="";clearTimeout(searchTimer);load();phrase.focus();});
    filters.append(phrase,clear,module.wrapper,levelChoices,element("button","搜索",{type:"submit"}),refresh);
    const columns=element("div","",{class:"log-columns","aria-hidden":"true"});
    for(const label of ["时间","等级","模块","事件与摘要","操作"])columns.append(element("span",label));
    const footer=element("footer","",{class:"log-footer"});
    footer.append(status,next);
    panel.append(element("h2","运行记录",{id:"pvi-history-heading"}),filters,utility,columns,list,footer);
    monitorNodeRemoval(panel,()=>clearTimeout(searchTimer));
    return {
        panel,quick,readQuick,exportButton,load,
        open(filter = "all", severity = "all", keyword = "") {
            module.input.value = filter;
            if (!module.input.value) module.input.value = "all";
            phrase.value=keyword;
            filterLevel(Object.prototype.hasOwnProperty.call(levels,severity)?severity:"all");
        },
        forTask(id) {
            this.open("all", "all", id);
            phrase.focus();
        },
    };
}

function render(ctx) {
    activate("system");
    nav.setTitle("系统日志");
    const history = systemLogs();
    const published=element("p","",{class:"pvi-system-published"});
    const activity=currentActivity(id=>history.forTask(id),published);
    const index=element("section","",{class:"log-index"});
    index.append(element("h2","标签搜索索引"),published,element("h3","近期日志速览 · 最近 100 条"),history.quick);
    const overview=element("div","",{class:"log-overview"});
    overview.append(activity.section,index);
    const page=element("main","",{class:"pvi-collections vistara-management vistara-logs"});
    const title=element("div");
    title.append(element("h1","系统日志"),element("p","查看后台任务、搜索索引和模块运行记录。"));
    const commands=element("div","",{class:"log-page-actions"});
    const auto=element("input","",{type:"checkbox",checked:""});
    const interval=element("label");
    interval.append(auto,"自动更新任务（5 秒）");
    const update=()=>Promise.all([activity.load(),history.load(),history.readQuick()]);
    const refreshAll=button("刷新",()=>update());
    commands.append(interval,history.exportButton,refreshAll);
    const header=element("header","",{class:"log-page-heading"});
    header.append(title,commands);
    page.append(header,overview,history.panel);
    document.getElementById("content-holder").replaceChildren(page);
    const query=new URLSearchParams(ctx.path.split("?")[1]);
    void activity.load();
    void history.readQuick();
    history.open(query.get("module")||"all",query.get("level")||"all",query.get("q")||"");
    const timer=setInterval(()=>{
        if(!auto.checked||document.hidden||!page.isConnected)return;
        void activity.load();

    },5000);
    monitorNodeRemoval(page,()=>clearInterval(timer));
}

module.exports = {render};
