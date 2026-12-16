"use strict";
const {element,button}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");

const phases={PLAN:"按来源规划与处理",VERIFY:"核对预测与发布缺口",REVIEW:"准备发布审核",AWAITING_REVIEW:"等待发布审核",
    SUBMIT:"复核已确认的发布摘要",PUBLISHING:"发布中",CONFIRM_COVERAGE:"确认搜索覆盖",COVERED:"搜索覆盖已确认",
    NO_WORK:"无工作",PARTIAL:"部分完成",INTERRUPTED:"操作中断，剩余范围未完成",REVIEW_FAILED:"发布未完成，需重新审核"};
const reasons={PROTECTED_EVALUATION_ASSET:"受保护资产",PROTECTION_UNAVAILABLE:"保护状态待核",SOURCE_CONTEXT_STALE:"活动来源或投影已变化",
    MANUAL_REPLAN_REQUIRED:"GPU 执行受阻，重新补扫可接续未完成图片",TAG_ITEMS_FAILED:"部分图片处理失败，请查看日志中的批次原因",
    BYTE_BUDGET:"单页预测文件超出校验上限",ASSET_UNAVAILABLE:"原图不可用或已隐藏",PENDING_OWNERSHIP_UNKNOWN:"待处理记录的归属无法核实",
    SELECTION_STALE:"冻结范围或水位已变化",ARTIFACT_INVALID:"预测工件损坏",RECIPE_UNKNOWN:"配方待核",ASSET_NOT_AVAILABLE:"资产不可用",
    PAGE_INTERRUPTED:"上次补扫在保存进度前中断",RESULT_CHANGED:"已保存的结果发生变化，需要重新核对",ACTIVE_RUN:"已有预测运行",MODEL_GPU_PRESSURE:"模型资源不足"};
Object.assign(reasons,{STAGE_BASELINE_UNAVAILABLE:"上一代冻结输入不可核验，请保留预测并返回补扫",PUBLICATION_BUSY:"另一个索引构建正在进行，请在完成后重新审核"});
const explain=code=>reasons[code]?reasons[code]+"（"+code+"）":code;
const states={QUEUED:"已排队",RUNNING:"执行中",SUCCEEDED:"已完成",PARTIAL:"部分完成",FAILED:"失败",CANCELLED:"已取消"};
let current=null;
function coverageSummary(view){
    const section=element("section","",{class:"pvi-tag-coverage"});
    const fmt=n=>n.toLocaleString("zh-CN");
    if(view.scope && view.ready!=null){
        section.append(element("strong","合集覆盖 "+(100*view.ready/view.scope).toFixed(1)+"%"),
            element("p","已有双来源成果 "+fmt(view.ready)+" 张 · 预计剩余 "+fmt(Math.max(0,view.scope-view.ready))+" 张"));
        for(const model of view.models){
            const name=/pixai/i.test(model.name)?"PixAI":/swinv2|smilingwolf|^wd/i.test(model.name)?"WD":model.name;
            const label=element("label","");
            label.append(element("span",name+(model.executing?" · 执行中":"")));
            label.append(element("progress","",{max:String(view.scope),value:String(model.ready),"aria-label":name+" 覆盖"}));
            label.append(element("small",fmt(model.ready)+" / "+fmt(view.scope)));
            section.append(label);
            if(model.saved!=null)section.append(element("div","本轮已保存 "+fmt(model.saved)+" 对",{class:"small muted"}));
        }
    }
    const results=element("div","",{class:"pvi-tag-results"});
    results.append(element("span","本轮新增 "+fmt(view.saved)+" 个预测"));
    section.append(results);
    if(view.pending!=null){
        const known=view.pending+view.historical_pending;
        results.append(element("span",known?"已保存待发布 ≥ "+fmt(known)+" 对":"搜索使用当前已发布索引"));
    }
    return section;
}
function operationStatus(r, phase, live) {
    if (!live) return r.state === "SUCCEEDED" ? phases[phase] || states[r.state] : states[r.state];
    if (r.worker_online===false) return "状态未知 · 后台未连接";
    if (phase === "AWAITING_REVIEW") return "待确认发布 · 已保存的结果正在等待你的决定";
    if (phase === "REVIEW_FAILED") return "审核异常 · 已保留预测结果，请重新审核";
    if (r.background_paused && !r.paused_execution) {
        return r.in_flight ? "正在暂停，等待当前步骤完成 · 进度可能继续变化" : "已暂停 · 等待继续";
    }
    const overview = r.summary && r.summary.overview;
    if (overview && overview.preparing) return "正在准备阶段审核，等待在途预测结算";
    if (overview && overview.stage) return (r.paused_execution?"定向放行 · ":"")+overview.stage;
    return phases[phase] || states[r.state];
}

function scopeTable(rows) {
    const table=element("table"), body=element("tbody");
    for(const [name,value] of rows){
        const tr=element("tr");
        tr.append(element("td",name),element("td",String(value)));
        body.append(tr);
    }
    table.append(body);
    return table;
}

function frozenSummary(review,progress) {
    const scope=review.stage_scope;
    const container=element("div");
    const fmt=value=>Number.isInteger(value)?value.toLocaleString("zh-CN"):"—";
    container.append(element("div","预测结果已保存。确认范围是整代标签索引，不仅限于当前合集。",{class:"notice"}));
    if(scope){
        const totals=element("div","",{class:"row between scope-values"});
        for(const [name,value] of [["待纳入预测对",scope.effective_pairs],["去重影响图片",scope.affected_assets]]){
            const group=element("div");
            group.append(element("div",name,{class:"small muted"}),element("div",fmt(value),{class:"big"}));
            totals.append(group);
        }
        const previous=progress.verification_snapshot && progress.verification_snapshot.projection;
        container.append(totals,element("h3","实际影响范围"),scopeTable([
            ["本轮新增",fmt(scope.this_run||0)+" 对"],["本合集积压",fmt(scope.backlog||0)+" 对"],
            ["其他合集 / 未归属",fmt(scope.external||0)+" 对 / "+fmt(scope.unassigned||0)+" 对"],
            ["共享归属（重叠，不另加）",fmt(scope.shared_assets)+" 张"],
            ["规则冲突",fmt(review.coverage.conflict_count)+" 张"],["规划排除",fmt(scope.excluded_pairs)+" 对"],
            ["待核事项",fmt(scope.unknown_pairs)+" 对"],
            ["当前 → 预计来源覆盖",fmt(scope.previous_ready)+" → "+fmt(scope.target_ready)+" 张"],
            ["旧 → 目标预测水位",fmt(previous && previous.prediction_revision)+" → "+fmt(review.target_watermark)]
        ]));
        const membership=element("details");
        membership.append(element("summary","受影响合集及剩余范围"),
            scopeTable(Object.entries(scope.libraries).map(([key,n])=>[scope.library_names[key]||key,fmt(n)+" 张"])),
            element("p","未归属 "+fmt(scope.unassigned_assets)+" 张 · 移出 "+fmt(scope.removed||0)+" 对 · 合集尚缺 "+fmt(scope.remaining_images)+" 张 · 全库未处理 "+fmt(scope.implicit_unprocessed||0)+" 张"));
        container.append(membership);
    }
    container.append(element("h3","发布边界"),element("p","本次整代范围 "+fmt(review.projection_assets)+" 张。有效搜索标签遵守融合、冲突处理与人工决定。外部写入使快照失效时须重新审核。发布成功后保留原游标并尊重全局暂停设置。",{class:"small muted"}));
    const proof=element("details");
    proof.append(element("summary","冻结摘要身份"),element("p","旧投影 "+review.previous_projection+" · 目标水位 "+review.target_watermark),
        element("p","来源集 "+review.source_set_id),element("code",review.review));
    container.append(proof);
    return container;
}

function showTagOperation(id,kind="auto",changed=()=>{}){
    if(current)current.close();
    const d=element("dialog","",{class:"v2-log drawer","aria-label":"精准补标签操作"});
    current=d;
    const title=element("h2","精准补标签"),status=element("p","已受理，正在读取进度。",{role:"status"}),
        body=element("section"),notes=element("p","",{role:"alert"});
    const header=element("header","",{class:"row between"}),copy=element("div");
    const sub=element("div","",{class:"small muted"}),footer=element("footer");
    const close=button("✕",()=>d.close(),"关闭");
    close.className="quiet";
    copy.append(title,sub);header.append(copy,close);
    body.className="drawerbody";
    notes.className="notice amber";
    d.append(header,body,notes,footer);
    document.body.append(d);d.showModal();
    close.focus();
    d.addEventListener("click",event=>{if(event.target===d && event.clientX<d.getBoundingClientRect().left)d.close();});
    let timer,loading=false,closed=false,lastView="",childCursor="";
    d.addEventListener("close",()=>{closed=true;clearTimeout(timer);d.remove();if(current===d)current=null;},{once:true});
    async function control(action,approval){
        clearTimeout(timer);
        for(const b of footer.querySelectorAll("button"))b.disabled=true;
        try{await call("precise_command",id,approval?{action,approval}:{action});notes.textContent="";changed();if(action==="return_to_scan"){d.close();return;}}
        catch(e){notes.textContent=e.message;}
        lastView="";await load();
    }
    async function load(){
        if(closed||loading)return;
        loading=true;clearTimeout(timer);
        try{
            const r=await call("precise_status",id,{},childCursor?{after:childCursor}:{});
            if(closed)return;
            const cp=r.progress,phase=cp.phase||"PLAN",live=["RUNNING","QUEUED"].includes(r.state);
            const reviewing=kind!=="details" && live && (["REVIEW","AWAITING_REVIEW","REVIEW_FAILED","SUBMIT","PUBLISHING","CONFIRM_COVERAGE"].includes(phase) ||
                (r.summary && r.summary.overview.preparing));
            const automatic=r.auto_publish&&!cp.stage_id;
            title.textContent=reviewing?(automatic?"补扫与发布":"阶段审核与发布"):"合集进度与执行详情";
            sub.textContent=r.name;
            const waiting=cp.waiting_job_ids&&cp.waiting_job_ids.length;
            status.textContent=operationStatus(r,phase,live);
            const serialized=JSON.stringify(r);
            if(serialized!==lastView){
                lastView=serialized;
                const scrollTop=body.scrollTop;
                const expanded=(body.querySelector("details")||{}).open;
                body.replaceChildren();
                footer.replaceChildren();
                const closeView=button("关闭查看窗口",()=>d.close());
                const back=button("放弃审核，返回补扫",()=>control("return_to_scan"),"放弃审核并返回补扫");
                if(reviewing){
                    if(phase==="AWAITING_REVIEW" && cp.review){
                        if(cp.review.auto_verified===false)body.append(element("p","无法确认整代索引仅新增本合集已核验的结果，请核对发布范围。"));
                        const summary=frozenSummary(cp.review,cp);
                        summary.querySelector("details:last-child").append(element("p","操作 "+id));
                        body.append(summary);
                        const confirm=button("确认整代发布",()=>control("approve",cp.review.review),"确认发布");
                        confirm.className="primary";
                        footer.append(cp.stage_id?back:closeView,confirm);
                    }else if(phase==="REVIEW_FAILED"){
                        body.append(element("div","审核未完成或快照已失效。已保存的预测保留，需重新生成审核摘要。",{class:"notice amber"}));
                        if(cp.publish_error)body.append(element("p",explain(cp.publish_error.code)));
                        if(cp.publish_error && cp.publish_error.scope){
                            const scope=cp.publish_error.scope;
                            body.append(element("p","待核范围 "+scope.affected_assets+" 张，未归属 "+scope.unassigned_assets+" 张，缺少可验证文件绑定 "+scope.unavailable_assets+" 张。"));
                        }
                        const retry=button("重新审核",()=>control("review"));
                        retry.className="primary";footer.append(cp.stage_id?back:closeView,retry);
                    }else if(["SUBMIT","PUBLISHING","CONFIRM_COVERAGE"].includes(phase)){
                        body.append(element("div",phase==="CONFIRM_COVERAGE"?"正在确认搜索覆盖。":"正在构建新一代索引。旧索引仍可搜索。完成时间以实际构建状态为准，当前不可重复确认。",{class:"notice"}));
                        footer.append(closeView);
                    }else if(automatic){
                        body.append(element("p","正在核对发布范围。仅新增本合集已核验的标签时，将自动更新搜索索引。"));
                        footer.append(closeView);
                    }else{
                        body.append(element("div","正在准备冻结摘要。停止本任务新派发，等待在途步骤结算并核对整代范围。尚无有效发布确认。",{class:"notice"}));
                        const pending=element("button","等待摘要",{disabled:"",type:"button"});
                        footer.append(cp.stage_id||r.summary.overview.preparing?back:closeView,pending);
                    }
                    if(r.background_paused&&!r.paused_execution)body.append(element("p","普通后台已暂停，后续步骤需等待继续。",{class:"small muted"}));
                }else{
                    status.className="notice";
                    body.append(status,element("h3","执行与恢复"),scopeTable([
                        ["已核验",String(cp.assets||0)+" 张"],
                        ["延后核验",cp.deferred_end?"等待回读":cp.plan_through?"回读中":"无待回读区间"],
                        ["调度策略",r.background_paused?"普通派发暂停":"正常调度"],
                        ["定向许可",r.paused_execution?"有效":"无"]
                    ]));
                    footer.append(closeView);
                    if(automatic&&live)body.append(element("p","补扫完成后，仅新增本合集已核验的标签时将自动发布。"));
                    const details=element("details","");
                    details.open=Boolean(expanded);
                    details.append(element("summary","执行详情 · 技术信息与历史任务"),element("small","操作 "+id));
                    if(r.summary && r.summary.overview){
                        body.append(coverageSummary(r.summary.overview));
                        if(r.summary.phase)body.append(element("p",r.summary.phase));
                    }
                    if(r.paused_execution)body.append(element("p","此任务可继续执行，其他后台任务等待继续。"));
                    if(cp.resumed_from)body.append(element("p","已接续上次补扫，统计包含此前保存的结果。"),
                        button("查看上次补扫记录",()=>showTagOperation(cp.resumed_from)));
                    else if(cp.recovered_pages)body.append(element("p","已从断点恢复，保留中断前已保存的结果。"));
                    for(const m of r.members){
                        const t=(cp.totals||{})[m.source_id]||{},v=(cp.verify||{})[m.source_id]||{};
                        const group=element("section","",{class:"collection-metric"});
                        group.append(element("strong",(cp.names||{})[m.source_id]||m.source_id),
                            element("p","已关联 "+(t.linked||0)+" · 已派发 "+(t.dispatched||0)+" · 预测成功 "+(t.predicted||0)+
                                " · 跳过 "+(t.skipped||0)+"（已有结果 "+(t.ready||0)+"） · 待核 "+(t.unknown||0)+" · 排除 "+(t.excluded||0)+
                                " · 规划时已有在途指派 "+(t.in_flight||0)+" · 失败 "+((t.failed||0)+(t.prediction_failed||0))),
                            element("small","已确认覆盖 "+(v.COVERED||0)+" · 确认缺口 "+(v.GAP||0)+" · 尚未确认 "+(Object.values(v).reduce((a,b)=>a+b,0)-(v.COVERED||0))));
                        details.append(group);
                    }
                    if(phase!=="PLAN" && !waiting){
                        const totals=Object.values(cp.totals||{});
                        if(!totals.some(t=>t.linked))details.append(element("small","工件关联已跳过。 "));
                        if(!totals.some(t=>t.dispatched))details.append(element("small","模型预测已跳过。 "));
                        if(["COVERED","NO_WORK"].includes(phase)&&!cp.publication_job)details.append(element("small","索引构建已跳过。"));
                    }
                    if(cp.errors&&cp.errors.length)body.append(element("p","未完成原因："+cp.errors.map(explain).join("、")));
                    if(cp.publish_error||r.error)body.append(element("p",explain((cp.publish_error||r.error).code)));
                    if(phase==="COVERED"&&cp.verification_snapshot){
                        const proof=cp.verification_snapshot.projection;
                        body.append(element("p","本次确认投影 "+proof.projection_id+" · 预测水位 "+proof.prediction_revision));
                    }
                    if(cp.publish_error && cp.publish_error.scope){
                        const scope=cp.publish_error.scope;
                        body.append(element("p","待核范围 "+scope.affected_assets+" 张，其中未归属 "+scope.unassigned_assets+" 张，缺少可验证文件绑定 "+scope.unavailable_assets+" 张。"));
                    }
                    if(phase==="INTERRUPTED")body.append(element("p","再次点击「补扫标签」时，图库和来源未变化即可从断点继续。"));
                    else if(phase==="PARTIAL")body.append(element("p","本次操作已停止。可重新补扫，已保存的有效结果会重新核对。"));
                    if(phase==="REVIEW_FAILED")body.append(element("p","旧投影及已保存预测保留。重新审核不会派发预测任务。"));
                    if(cp.stage_notice)body.append(element("p",cp.stage_notice));
                    if(cp.last_stage_build)details.append(element("p","上次阶段构建 "+cp.last_stage_build.queued_at+" 至 "+cp.last_stage_build.finished_at));
                    if(cp.review)details.append(frozenSummary(cp.review,cp));
                    if(live && (cp.stage_id || phase==="AWAITING_REVIEW" || phase==="REVIEW_FAILED"))
                        footer.prepend(button("查看审核",()=>showTagOperation(id,"review",changed)));
                    if(r.children.length&&!childCursor){
                        body.append(element("h3","近期关联任务"));
                        for(const j of r.children.slice(0,3)){
                            const model=(cp.names||{})[j.source_id]||"标签";
                            const name=j.build_id?"索引构建":/pixai/i.test(model)?"PixAI":/swinv2|smilingwolf|^wd/i.test(model)?"WD":"模型打标";
                            const row=element("div","",{class:"row between"});
                            const state=r.background_paused&&!r.paused_execution&&j.state==="QUEUED"?"等待继续":states[j.state]||j.state;
                            row.append(element("strong",name),element("span",state,{class:"chip"}),
                                element("small",j.updated_at?new Date(j.updated_at).toLocaleTimeString():"",{class:"muted"}));
                            body.append(row);
                        }
                    }
                    body.append(details);
                    if(r.children.length)details.append(element("h3","关联任务"));
                    for(const j of r.children){
                        const label=j.build_id?"索引构建":(cp.names||{})[j.source_id]+" · 标签预测";
                        details.append(element("p",label+" · "+(r.background_paused&&!r.paused_execution&&j.state==="RUNNING"?"正在暂停":r.background_paused&&!r.paused_execution&&j.state==="QUEUED"?"等待继续":states[j.state]||j.state)+" · "+(j.progress.processed||0)+
                            (j.dispatched?" / "+j.dispatched:"")+" · Job "+j.job_id+(j.run_id?" · run "+j.run_id:"")+
                            (j.error?" · "+j.error.code:"")+(j.updated_at?" · "+j.updated_at:"")));
                        details.append(button("查看任务日志",()=>{
                            d.close();require("./router.js").show("/system?"+new URLSearchParams({q:j.job_id}));
                        }));
                    }
                    if(childCursor)details.append(button("首批任务",()=>{childCursor="";load();}));
                    if(r.next_after)details.append(button("下一批任务",()=>{childCursor=r.next_after;load();}));
                    if(live){
                        const cancel=button("取消本次操作",()=>control("cancel"));
                        cancel.className="danger";footer.prepend(cancel);
                    }
                }
                body.scrollTop=scrollTop;
            }
            if(live)timer=setTimeout(load,phase==="AWAITING_REVIEW"||phase==="REVIEW_FAILED"?5000:r.summary?5000:1800);
        }catch(e){if(!closed){status.textContent="状态未知 · 正在重新连接";notes.textContent=e.message;lastView="";for(const b of footer.querySelectorAll("button"))b.disabled=true;timer=setTimeout(load,5000);}}
        finally{loading=false;}
    }
    load();
}
module.exports={showTagOperation,coverageSummary};
