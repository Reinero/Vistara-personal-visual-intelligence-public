"use strict";
const {element,button}=require("./pvi_browse.js");
const {call}=require("./pvi_workstation.js");

const phases={PLAN:"按来源规划与处理",VERIFY:"核对预测与发布缺口",REVIEW:"准备发布审核",AWAITING_REVIEW:"等待发布审核",
    SUBMIT:"复核已确认的发布摘要",PUBLISHING:"发布中",CONFIRM_COVERAGE:"确认搜索覆盖",COVERED:"搜索覆盖已确认",
    NO_WORK:"无工作",PARTIAL:"部分完成",INTERRUPTED:"操作中断，剩余范围未完成",REVIEW_FAILED:"发布未完成，需重新审核"};
const reasons={PROTECTED_EVALUATION_ASSET:"受保护资产",PROTECTION_UNAVAILABLE:"保护状态待核",SOURCE_CONTEXT_STALE:"活动来源或投影已变化",
    SELECTION_STALE:"冻结范围或水位已变化",ARTIFACT_INVALID:"预测工件损坏",RECIPE_UNKNOWN:"配方待核",ASSET_NOT_AVAILABLE:"资产不可用",
    PAGE_INTERRUPTED:"当前批次在提交游标前中断",ACTIVE_RUN:"已有预测运行",MODEL_GPU_PRESSURE:"模型资源不足"};
const explain=code=>reasons[code]?reasons[code]+"（"+code+"）":code;
const states={QUEUED:"已排队",RUNNING:"执行中",SUCCEEDED:"已完成",PARTIAL:"部分完成",FAILED:"失败",CANCELLED:"已取消"};
let current=null;
function showTagOperation(id){
    if(current)current.close();
    const d=element("dialog","",{class:"pvi-tag-dialog","aria-label":"精准补标签操作"});
    current=d;
    const title=element("h2","精准补标签"),status=element("p","已受理，正在读取进度。",{role:"status"}),
        body=element("section"),notes=element("p","",{role:"alert"});
    d.append(title,status,body,notes,button("关闭",()=>d.close()));
    document.body.append(d);d.showModal();
    let timer,loading=false,closed=false,lastView="",childCursor="";
    d.addEventListener("close",()=>{closed=true;clearTimeout(timer);d.remove();if(current===d)current=null;},{once:true});
    async function control(action,approval){
        clearTimeout(timer);
        try{await call("precise_command",id,approval?{action,approval}:{action});notes.textContent="";}
        catch(e){notes.textContent=e.message;}
        await load();
    }
    async function load(){
        if(closed||loading)return;
        loading=true;clearTimeout(timer);
        try{
            const r=await call("precise_status",id,{},childCursor?{after:childCursor}:{});
            if(closed)return;
            const cp=r.progress,phase=cp.phase||"PLAN",live=["RUNNING","QUEUED"].includes(r.state);
            title.textContent=r.name+" · 精准补扫标签";
            const waiting=cp.waiting_job_ids&&cp.waiting_job_ids.length;
            status.textContent=r.state==="CANCELLED"?"已取消":r.state==="FAILED"?"失败":cp.no_work?"无工作 · 搜索覆盖已确认":
                r.background_paused&&!r.paused_execution&&live&&phase!=="AWAITING_REVIEW"?"等待后台恢复":waiting&&phase!=="PUBLISHING"?"等待后台任务完成":phases[phase]||states[r.state];
            const serialized=JSON.stringify(r);
            if(serialized!==lastView){
                lastView=serialized;
                body.replaceChildren(element("small","操作 "+id),element("p","已检查 "+(cp.assets||0)+" 个登记资产 · "+
                    (cp.assets||0)*r.members.length+" 个资产–来源对"));
                if(r.paused_execution)body.append(element("p","本次操作的指定阶段已限时放行；其他后台任务保持暂停。"));
                for(const m of r.members){
                    const t=(cp.totals||{})[m.source_id]||{},v=(cp.verify||{})[m.source_id]||{};
                    const group=element("section","",{class:"collection-metric"});
                    group.append(element("strong",(cp.names||{})[m.source_id]||m.source_id),
                        element("p","已关联 "+(t.linked||0)+" · 已派发 "+(t.dispatched||0)+" · 预测成功 "+(t.predicted||0)+
                            " · 跳过 "+(t.skipped||0)+"（已有结果 "+(t.ready||0)+"） · 待核 "+(t.unknown||0)+" · 排除 "+(t.excluded||0)+
                            " · 在途 "+(t.in_flight||0)+" · 失败 "+((t.failed||0)+(t.prediction_failed||0))),
                        element("small","已确认覆盖 "+(v.COVERED||0)+" · 确认缺口 "+(v.GAP||0)+" · 尚未确认 "+(Object.values(v).reduce((a,b)=>a+b,0)-(v.COVERED||0))));
                    body.append(group);
                }
                if(phase!=="PLAN" && !waiting){
                    const totals=Object.values(cp.totals||{});
                    if(!totals.some(t=>t.linked))body.append(element("small","工件关联已跳过。 "));
                    if(!totals.some(t=>t.dispatched))body.append(element("small","模型预测已跳过。 "));
                    if(["COVERED","NO_WORK"].includes(phase)&&!cp.publication_job)body.append(element("small","索引构建已跳过。"));
                }
                if(cp.errors&&cp.errors.length)body.append(element("p","未完成原因："+cp.errors.map(explain).join("、")));
                if(cp.publish_error||r.error)body.append(element("p",explain((cp.publish_error||r.error).code)));
                if(phase==="COVERED"&&cp.verification_snapshot){
                    const proof=cp.verification_snapshot.projection;
                    body.append(element("p","本次确认投影 "+proof.projection_id+" · 预测水位 "+proof.prediction_revision));
                }
                if(phase==="INTERRUPTED"||phase==="PARTIAL")body.append(element("p","本次操作已停止。可重新补扫，已保存的有效结果会重新核对。"));
                if(phase==="REVIEW_FAILED")body.append(element("p","旧投影及已保存预测保留。重新审核不会派发预测任务。"));
                if(cp.review){
                    const v=cp.review;
                    body.append(element("h3",cp.approval?"发布审核回执":"发布审核"),element("p","预测结果已保存。本次发布影响整个活动来源集的 "+v.projection_assets+
                        " 个投影资产。未完成项目按上方逐来源统计保留。"),element("p","来源集 "+v.source_set_id+
                        " · 上一投影 "+v.previous_projection+" · 预测水位 "+v.target_watermark),element("code",v.review));
                    if(live&&phase==="AWAITING_REVIEW")body.append(button("确认发布",async()=>{
                        await control("approve",v.review);
                    }));
                }
                if(live&&phase==="REVIEW_FAILED")body.append(button("重新审核发布",()=>control("review")));
                if(r.children.length)body.append(element("h3","关联任务"));
                for(const j of r.children){
                    const label=j.build_id?"索引构建":(cp.names||{})[j.source_id]+" · 标签预测";
                    body.append(element("p",label+" · "+(states[j.state]||j.state)+" · "+(j.progress.processed||0)+
                        (j.dispatched?" / "+j.dispatched:"")+" · Job "+j.job_id+(j.run_id?" · run "+j.run_id:"")+
                        (j.error?" · "+j.error.code:"")));
                    body.append(button("查看任务日志",()=>{
                        d.close();require("./router.js").show("/system?"+new URLSearchParams({q:j.job_id}));
                    }));
                }
                if(childCursor)body.append(button("首批任务",()=>{childCursor="";load();}));
                if(r.next_after)body.append(button("下一批任务",()=>{childCursor=r.next_after;load();}));
                if(live)body.append(button("取消本次操作",()=>control("cancel")));
            }
            if(live)timer=setTimeout(load,phase==="AWAITING_REVIEW"||phase==="REVIEW_FAILED"?5000:1800);
        }catch(e){if(!closed){notes.textContent=e.message;timer=setTimeout(load,5000);}}
        finally{loading=false;}
    }
    load();
}
module.exports={showTagOperation};
