"use strict";
const {call}=require("./pvi_workstation.js");
const {element,button}=require("./pvi_browse.js");
const router=require("./router.js");
const {taskInfo}=require("./vistara_logs.js");
    const nf = n => typeof n === 'number' ? n.toLocaleString('zh-CN') : '—';
    const esc = s => String(s==null?"":s).replace(/[&<>"']/g, m => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[m]));
    const ICONS = {
      folder: '<path d="M3 7h6l2 2h10v10H3z"/>',
      tag: '<path d="M3 3h8l10 10-8 8L3 11z"/><circle cx="7.5" cy="7.5" r="1"/>',
      star: '<path d="M12 3l3 6 7 1-5 5 1 7-6-3-6 3 1-7-5-5 7-1z"/>',
      people: '<path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/>',
      collection: '<path d="M3 7h18v14H3z"/><path d="M5 3h14"/><path d="M5 11h14"/>',
      logs: '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 9l3 3-3 3"/><path d="M13 15h4"/>',
      copy: '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
      more: '<circle cx="5" cy="12" r="1.5"/><circle cx="12" cy="12" r="1.5"/><circle cx="19" cy="12" r="1.5"/>',
      plus: '<path d="M12 5v14"/><path d="M5 12h14"/>',
      refresh: '<path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/>',
      external: '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/><path d="M15 3h6v6"/><path d="M10 14L21 3"/>'
    };

    function svgIco(name, sm = false) {
      return `<svg class="ico ${sm ? 'ico-sm' : ''}" viewBox="0 0 24 24">${ICONS[name] || ''}</svg>`;
    }

function collections({history,status,showPreview,cleanup,digikam,location,scan,historyFor,catalog,readStatistic,statistics,format}){
    const page=element("main","",{class:"collections-v2 main"});
    page.innerHTML=`        <!-- A · 页面头部与主操作区 -->
        <div class="page-head">
          <div>
            <h1>本地合集</h1>
            <div class="small muted">管理本地图片目录、入库自动化策略与图库数据；长任务暂停/恢复与发布审核请前往「日志」页</div>
          </div>
          <div class="row" id="headerActions"></div>
        </div>

        <!-- 条件式全局状态横幅 -->
        <section id="globalBanner"></section>

        <!-- B · 全库概览三段式工作台汇总条 -->
        <section class="card overview-strip" id="overviewStrip" aria-label="全库概览"></section>

        <!-- C · 已配置合集核心工作区 (Master-Detail) -->
        <section class="workspace-grid" id="collectionsWorkspace">
          <!-- 左栏：合集列表 -->
          <div class="card" style="overflow:hidden">
            <div class="card-head">
              <div class="row">
                <h2>已配置合集</h2>
                <span class="chip" id="colCountChip">—</span>
              </div>
              <div class="row">
                <span class="tiny muted" id="visibleCount"></span>
              </div>
            </div>
            <div class="list-toolbar" id="listToolbar">
              <div class="search-box">
                <svg class="ico ico-sm" viewBox="0 0 24 24"><circle cx="11" cy="11" r="7"/><path d="M21 21l-4.35-4.35"/></svg>
                <input type="search" id="colSearch" placeholder="按合集名称或本地路径筛选…" />
              </div>
              <div class="filter-pills" id="colFilterPills"></div>
              <select id="colSort" class="col-sort" aria-label="排序方式">
                <option value="default">默认排序</option>
                <option value="count">按入库图片数降序</option>
                <option value="recent">按最近同步</option>
              </select>
            </div>
            <div class="col-list" id="colList"></div>
          </div>

          <!-- 右栏：粘性合集详情检验器（桌面宽屏常驻） -->
          <aside class="card inspector inspector-desktop" id="desktopInspector" aria-label="合集详情检验器"></aside>
        </section>

        <!-- D · 下方辅助控制区（低频维护 + 最近合集操作） -->
        <section class="secondary-grid" id="secondaryArea">
          <!-- 左栏：3 个克制紧凑的工具卡 -->
          <div class="stack">
            <div class="card" id="digikamCard"></div>
            <div class="card" id="storageCard"></div>
            <div class="card" id="maintenanceCard"></div>
          </div>

          <!-- 右栏：最近合集操作（业务结果活动流） -->
          <div class="card" id="activityCard"></div>
        </section>
`;
    const $=id=>page.querySelector("#"+id);
    const state={collections:[],filter:"all",online:false,checkStatus:"unchecked"};
    const menu=element("div","",{class:"menu-popover",popover:"auto"});
    page.append(menu);
    status.className="status";
    $("globalBanner").before(status);
    $("activityCard").append(history);
    const find=id=>state.collections.find(c=>c.id===id);
    const spaces=new Map(), locks=new Set();
    let policyWrite,activity, revision="",serial=0,drawer,menuTarget;
    const coverageKey="collection_scan_coverage";
    const phases={OFFLINE:"目录不可访问",DISABLED:"已停用",WORKER_OFFLINE:"等待后台",FULL_SCAN:"重新扫描中",
        FULL_SCAN_QUEUED:"等待扫描",SYNCING:"同步中",SYNC_QUEUED:"等待同步",PENDING:"待同步",
        WAITING_INITIAL:"等待首次入库",INITIAL_IMPORT:"首次入库",RECONCILING:"正在核对",RETRYING:"重试中",INCOMPLETE:"入库未完成",
        WATCHING:"监听中",IDLE:"等待变化"};
    function getCollectionBadge(c){
        if(!state.online)return ["状态未知",""];
        if(c.offline&&!c.task)return ["目录不可访问","red"];
        if(c.task){
            const info=taskInfo(c.task,activity);
            if(info[0]==="运行中"&&c.task.overview&&c.task.in_flight)info[0]="补扫进行中";
            return info;
        }
        if(!c.enabled)return ["已停用",""];
        if(c.issue)return ["同步异常","amber"];
        if(c.gapCount>0)return ["存在标签缺口",""];
        if(c.gapCount===0&&c.total>0)return ["标签已就绪","green"];
        return [phases[c.phase]||"已登记",""];
    }
    const statsKnown=c=>Number.isFinite(c.total);
    const busyCol=c=>c.tasks.some(t=>t.state!=="PARTIAL");
    const getAutoLabel=(c,type)=>(type==="tag"?c.autoTag:c.autoFace)?{cls:"",text:"已启用"}:{cls:"off",text:"已关闭"};
    const getPrimaryAction=c=>c.task?{fn:"goToLogs",label:"查看任务"}:
        !c.enabled?{fn:"triggerRescan",label:"重新启用"}:
        c.gapCount>0&&!c.offline?{fn:"triggerRescanTag",label:"补扫标签"}:{fn:"details",label:"查看详情"};
    function renderHeaderActions() {
      const checkBtnLabel = state.checkStatus === 'checking' ? '正在统计…' :
        state.checkStatus === 'unchecked' ? '检查扫描完成度' : '重新检查完成度';
      const bgShort = !state.online ? '连接不可用' :
        { unknown:'状态未知',running:'调度开启', draining: '正在暂停', paused: '已暂停', exception: '定向放行' }[state.globalBg];

      $('headerActions').innerHTML = `
        <button class="btn-primary" ${!state.online ? 'disabled' : ''} data-action="openAddCollectionModal">
          ${svgIco('plus', true)} 添加合集
        </button>
        <button ${!state.online || state.checkStatus === 'checking' ? 'disabled' : ''} data-action="runCompletenessCheck">
          ${svgIco('refresh', true)} ${checkBtnLabel}
        </button>
        <button class="btn-quiet" data-action="goToLogs">
          查看后台任务（${bgShort}） ${svgIco('external', true)}
        </button>
      `;
    }

    function renderGlobalBanner() {
      const el=$('globalBanner'), broken=state.collections.filter(c=>c.offline);
      const banners=[];
      const banner=(color,icon,title,desc,action='')=>`<div class="banner ${color}"><div class="banner-top"><div class="banner-ico">${icon}</div><div class="banner-copy"><h2>${title}</h2><p>${desc}</p></div>${action}</div></div>`;
      if(!state.online){el.innerHTML=banner('red','?',state.loaded?'后台连接不可用 · 历史快照':'后台连接不可用','无法确认当前调度与执行状态。写入操作禁用；不能据此判断后台已停止。',`<button data-action="reload">重新连接</button>`);return;}
      const jump=`<button data-action="goToLogs">前往日志页 ↗</button>`;
      if(state.globalBg==='draining') banners.push(banner('amber','◷','后台正在暂停 · 等待在途步骤结算','普通新派发已停止，已在途步骤仍可能提交成果。合集自动化配置保持不变。',jump));
      if(state.globalBg==='paused') banners.push(banner('gray','Ⅱ','普通后台已暂停','当前未见普通在途作业或定向放行；单任务审核阶段独立保留。实际安全退出与维护准入以后台核验为准。',jump));
      if(state.globalBg==='exception') banners.push(banner('amber','↻','普通队列暂停 · 指定任务获准执行','存在定向许可，符合阶段及执行条件时仍可派发；这不是暂停收尾。其他合集保持原有策略。',jump));
      if(state.globalBg==='unknown') banners.push(banner('amber','?','后台未连接','调度服务不可用，暂时无法确认执行状态。',jump));
      if(broken.length) banners.push(banner('red','!',`${broken.length} 个合集目录不可访问`,`「${esc(broken[0].name)}」无法读取，请核对磁盘和路径。不要据此清理预测或缺失记录。`,`<button data-action="selectCollection" data-id="${esc(broken[0].id)}">定位合集</button>`));
      el.innerHTML=banners.join('');
    }

    function renderOverview(){
      const el=$("overviewStrip"),totalCols=state.loaded?state.collections.length:null;
      const o=(state.coverage||{}).overview,isKnown=!!o,globalKnown=(o||{}).total>0;
      const tagPct=globalKnown&&o.tags_available?(100*o.tags_completed/o.total).toFixed(1):null;
      const facePct=globalKnown?(100*o.people_completed/o.total).toFixed(1):null;
      const checkChip=`<span class="chip ${state.checkStatus==="checked"?"green":"amber"}">${!state.online?"连接不可用":({
          checking:"正在统计…",unchecked:"尚未统计",failed:"统计失败",stale:"历史统计可能过期",checked:"统计于 "+state.when
      })[state.checkStatus]}</span>`;

      el.className = `card overview-strip ${!state.online ? 'stale-dim' : ''}`;
      el.innerHTML = `
        <div class="ov-seg">
          <div class="ov-label">
            <span>合集与资产范围</span>
            <span class="chip">${state.loaded?"启用 "+state.collections.filter(c=>c.enabled).length+"/"+totalCols:"读取中"}</span>
          </div>
          <div class="ov-main-row">
            <div>
              <div class="ov-num">${nf(totalCols)} <span class="small muted" style="font-weight:400">个合集</span></div>
            </div>
            <div>
              <div class="ov-num">${isKnown ? nf(o.total) : '—'} <span class="small muted" style="font-weight:400">张去重资产</span></div>
            </div>
          </div>
          <div class="ov-sub">
            ${totalCols === 0 ? '添加本地文件夹后开始统计资产' :
              isKnown ? `各合集已知登记项 ${nf(state.coverage.items.reduce((n,c)=>n+c.total,0))} 项（非全库去重数）` :
              '去重入库图片数需点击「检查扫描完成度」按需统计，不默认显示为 0'}
          </div>
        </div>

        <div class="ov-seg">
          <div class="ov-label">
            <span>全库识别覆盖概览</span>
            ${checkChip}
          </div>
          <div class="ov-bars">
            <div class="ov-bar-row">
              <span class="muted">标签全来源就绪</span>
              <div class="bar ${globalKnown ? '' : 'gray'}"><i style="width:${tagPct!=null ? tagPct : 0}%"></i></div>
              <strong>${tagPct!=null ? tagPct + '%' : '—'}</strong>
            </div>
            <div class="ov-bar-row">
              <span class="muted">人物检测完成</span>
              <div class="bar ${globalKnown ? 'green' : 'gray'}"><i style="width:${globalKnown ? facePct : 0}%"></i></div>
              <strong>${globalKnown ? facePct + '%' : '—'}</strong>
            </div>
          </div>
          <div class="ov-sub">
            已发布索引来源覆盖 ${nf((activity&&activity.tag_index||{}).searchable_assets)} 张 · 独立投影快照
          </div>
        </div>

        <div class="ov-seg">
          <div class="ov-label">
            <span>PVI 内部数据与缓存</span>
            <button class="btn-quiet btn-sm" style="padding:1px 6px" data-action="storage">管理存储 ↓</button>
          </div>
          <div class="ov-main-row">
            <div class="ov-num">${state.storageTotal ? state.storageTotal : '按需估算'}</div>
          </div>
          <div class="ov-sub">内部存储独立按需估算，不含原始图片目录</div>
        </div>
      `;
    }
    function getDisplayCollections() {
      let list = [...state.collections];
      const q = ($('colSearch').value || '').trim().toLowerCase();
      if (q) {
        list = list.filter(c => c.name.toLowerCase().includes(q) || c.path.toLowerCase().includes(q));
      }
      if (state.filter === 'activeTask') {
        list = list.filter(c => c.hasLinkedTask);
      } else if (state.filter === 'issues') {
        list = list.filter(c => !c.accessible || c.missingCount > 0 || (statsKnown(c)&&c.gapCount>0) || c.issue || (c.task||{}).state==='PARTIAL');
      } else if (state.filter === 'autoOn') {
        list = list.filter(c => c.autoTag || c.autoFace);
      }

      const sort = $('colSort').value || 'default';
      if (sort === 'count') list.sort((a,b)=>(b.total==null?-1:b.total)-(a.total==null?-1:a.total));
      if (sort === 'recent') list.sort((a, b) => b.lastSync.localeCompare(a.lastSync));
      return list;
    }

    function renderCollections() {
      const list = getDisplayCollections();
      $('colCountChip').textContent = `${state.collections.length} 个`;
      $('visibleCount').textContent = `显示 ${list.length} / ${state.collections.length}`;

      const pills = [
        ['all', '全部'],
        ['activeTask', '关联任务'],
        ['issues', '缺口/异常'],
        ['autoOn', '自动化开启']
      ];
      $('colFilterPills').innerHTML = pills.map(([k, l]) => `
        <button class="filter-pill" aria-pressed="${state.filter === k}" data-filter="${k}">${l}</button>
      `).join('');

      const el = $('colList');
      const oldScroll=el.scrollTop;
      if (state.collections.length === 0) {
        el.innerHTML = `
          <div class="empty-state">
            <div class="col-folder-ico" style="margin:0 auto;width:44px;height:44px">${svgIco('collection')}</div>
            <h3>尚未配置任何本地合集</h3>
            <p>添加你的本地图片文件夹后，Vistara-pvi 将建立本地目录监听，并按你设定的自动化策略执行 AI 标签预测与人物扫描。</p>
            <div class="row" style="justify-content:center">
              <button class="btn-primary" data-action="openAddCollectionModal">${svgIco('plus', true)} 添加第一个本地合集</button>
              <button data-action="openDigikamModal">从 digiKam 导入合集</button>
            </div>
          </div>`;
        return;
      }

      if (list.length === 0) {
        el.innerHTML = `<div class="empty-state"><p>没有匹配当前搜索或筛选条件的合集。</p><button data-action="reset">清空筛选</button></div>`;
        return;
      }

      const isChecked = !!state.coverage;

      const html = list.map(col => {
        const [badgeText, badgeCls] = getCollectionBadge(col);
        const primary = getPrimaryAction(col);
        const tagPct = col.total ? Math.round((col.dualReady / col.total) * 100) : 0;
        const facePct = col.total ? Math.round((col.faceDone / col.total) * 100) : 0;
        const tagAuto = getAutoLabel(col, 'tag');
        const faceAuto = getAutoLabel(col, 'face');
        const selected = state.selectedId === col.id;

        return `
          <article data-id="${esc(col.id)}" class="col-item ${selected ? 'selected' : ''} ${col.offline ? 'error-item' : ''}" data-action="selectCollection" tabindex="0" aria-current="${selected?'true':'false'}">
            <div class="col-item-top">
              <div class="col-identity">
                <div class="col-folder-ico">${svgIco('folder')}</div>
                <div style="min-width:0;flex:1">
                  <div class="col-title-row">
                    <span class="col-name">${esc(col.name)}</span>
                    <span class="chip ${badgeCls}">${esc(badgeText)}</span>
                    <span class="tiny muted">${nf(col.total)} 张入库 · ${col.lastSync ? "同步于 "+col.lastSync.slice(5) : "暂无同步记录"}</span>
                  </div>
                  <div class="col-path-row">
                    <span class="col-path mono truncate" title="${esc(col.path)}">${esc(col.path)}</span>
                    <button class="btn-quiet btn-icon" style="width:22px;height:22px" title="复制本地路径" data-action="copyCollectionPath" data-id="${esc(col.id)}">${svgIco('copy', true)}</button>
                  </div>
                </div>
              </div>

              <div class="col-actions-compact" >
                <button class="btn-sm" aria-label="${esc(col.name)} · ${primary.label}" ${!state.online ? "disabled":""} data-action="${primary.fn}">${primary.label}</button>
                <button class="btn-icon" aria-label="更多操作" title="更多操作" data-action="toggleActionMenu" data-id="${esc(col.id)}">${svgIco('more', true)}</button>
              </div>
            </div>

            <div class="col-item-bottom">
              <div class="mini-metrics">
                ${isChecked && col.total>0 && col.dualReady!=null ? `
                  <div class="mini-bar-wrap" title="${col.models.length===2?"标签双来源就绪":"标签全来源就绪"}率（合集范围）">
                    <span class="muted">标签</span>
                    <div class="bar ${col.hasLinkedTask && state.globalBg === 'draining' ? 'amber' : ''}"><i style="width:${tagPct}%"></i></div>
                    <strong>${tagPct}%</strong>
                  </div>
                  <div class="mini-bar-wrap" title="人物检测完成率（合集范围）">
                    <span class="muted">人物</span>
                    <div class="bar green"><i style="width:${facePct}%"></i></div>
                    <strong>${facePct}%</strong>
                  </div>
                  ${state.checkStatus==="stale" ? `<span class="tiny muted">上次统计待补 ${nf(col.gapCount)} 张</span>` :
                      col.gapCount > 0 ? `<span class="tiny muted">标签待补 ${nf(col.gapCount)} 张</span>` : `<span class="tiny" style="color:var(--green)">标签无已知缺口</span>`}
                ` : `<span class="tiny muted">覆盖率待核验 · 使用完成度检查</span>`}
              </div>

              <div class="auto-summary">
                <span class="auto-tag ${tagAuto.cls}">自动标签：${tagAuto.text}</span>
                <span class="auto-tag ${faceAuto.cls}">自动人脸：${faceAuto.text}</span>
              </div>
            </div>
          </article>`;
      }).join('');
      if(el.snapshot!==html||!el.querySelector(".col-item")){
          el.innerHTML=el.snapshot=html;
          el.scrollTop=oldScroll;
      }
    }

    function buildInspectorHTML(col) {
      if (!col) {
        return `<div class="empty-state"><p>请选择左侧任意合集查看详细状态、自动化策略与空间占用。</p></div>`;
      }
      const [badgeText, badgeCls] = getCollectionBadge(col);
      const isChecked = !!state.coverage;
      const tagAuto = getAutoLabel(col, 'tag');
      const faceAuto = getAutoLabel(col, 'face');

      let linkedTaskHtml = '';
      if (col.hasLinkedTask) {
        const cls=badgeCls||'gray';
        const statusDesc = col.task.state==="PARTIAL"&&state.online?"部分完成 · 点击补扫标签后，由后台复核原检查点与已保存成果。":!state.online?'以下为上次账本快照，无法确认任务当前状态。': `${badgeText} · ${col.pendingPublish==null?'具体进度请查看日志。':`已知待发布 ${nf(col.pendingPublish)} 对（非冻结范围）。实际作业、检查点及审核请查看日志。`}`;
        linkedTaskHtml = `
          <div class="ins-section">
            <div class="ins-title"><span>关联后台任务</span><span class="chip ${badgeCls}">${esc(badgeText)}</span></div>
            <div class="task-link-box ${cls}">
              <div class="row between" style="margin-bottom:5px">
                <strong>${esc(col.taskName)}</strong>
                <button class="btn-sm" data-action="goToLogs" data-id="${esc(col.id)}">前往日志页 ${svgIco('external', true)}</button>
              </div>
              <div class="small muted">${statusDesc}</div>
            </div>
          </div>`;
      }

      let spaceHtml = '';
      if (col.spaceState === 'idle') {
        spaceHtml = `
          <div class="row between">
            <span class="small muted">空间占用按需计算，避免自动扫描拖慢磁盘。</span>
            <button class="btn-sm" ${!state.online ? 'disabled' : ''} data-action="calcCollectionSpace" data-id="${esc(col.id)}">计算空间占用</button>
          </div>`;
      } else if (col.spaceState === 'loading') {
        spaceHtml = `<div class="small muted">正在统计该合集的缩略图与预览缓存占用…</div>`;
      } else if (col.spaceState === 'error') {
        spaceHtml = `
          <div class="notice-box red" style="margin:0">
            读取空间统计失败。
            <div style="margin-top:6px"><button class="btn-sm" data-action="calcCollectionSpace" data-id="${esc(col.id)}">重试计算</button></div>
          </div>`;
      } else {
        const sp = col.spaceData;
        spaceHtml = `
          <div class="stat-grid">
            <div class="stat-cell"><div class="k">缩略图缓存</div><div class="v">${sp.thumb}</div><div class="s">PVI 内部缓存</div></div>
            <div class="stat-cell"><div class="k">预览缓存</div><div class="v">${sp.preview}</div><div class="s">可常规清理重建</div></div>
            <div class="stat-cell"><div class="k">标签结果</div><div class="v">${sp.indexEst}</div><div class="s">含历史预测</div></div>
            <div class="stat-cell"><div class="k">原图登记大小</div><div class="v" style="font-size:12.5px">${sp.rawRef}</div><div class="s">按最近入库记录</div></div>
          </div>`;
      }

      return `
        <div class="card-head">
          <div style="min-width:0">
            <div class="row"><h3>${esc(col.name)}</h3><span class="chip ${badgeCls}">${esc(badgeText)}</span></div>
            <div class="tiny muted" style="margin-top:2px">最近同步：${col.lastSync || '暂无同步记录'}</div>
          </div>
          <button class="btn-sm" data-action="copyCollectionPath" data-id="${esc(col.id)}">${svgIco('copy', true)} 复制路径</button>
        </div>

        <div class="ins-section">
          <div class="ins-title"><span>本地目录与监听状态</span><span>${!state.online ? '状态未知' : phases[col.phase]||"未核实"}</span></div>
          <div class="mono tiny" style="word-break:break-all;background:var(--bg);padding:7px 9px;border-radius:6px;border:1px solid var(--line)">${esc(col.path)}</div>
        </div>

        ${linkedTaskHtml}
        ${col.tasks.slice(1).map(t=>`<button class="btn-sm" data-action="goToLogs" data-job="${esc(t.id)}">${esc(t.title)} · ${esc(taskInfo(t,activity)[0])}</button>`).join("")}
        <div class="ins-section">
          <div class="ins-title"><span>合集操作</span></div>
          <div class="row" style="margin-bottom:10px">
            <button class="btn-sm" ${!state.online || col.offline || busyCol(col) ? 'disabled' : ''} data-action="triggerRescan" data-id="${esc(col.id)}">${col.enabled?'重新扫描':'重新启用'}</button>
            <button class="btn-sm" ${!state.online || col.offline || busyCol(col) ? 'disabled' : ''} ${!col.enabled?"disabled":""} data-action="triggerRescanTag" data-id="${esc(col.id)}">补扫标签</button>
            <button class="btn-sm" data-action="openHistoryDrawer" data-id="${esc(col.id)}">查看补扫记录</button>
            <button class="btn-sm" ${!state.online || !col.accessible ? 'disabled' : ''} data-action="reuseDigikamManifest" data-id="${esc(col.id)}">${col.imported?"撤销 digiKam 导入":col.catalog?"关闭清单复用并入库":"复用 digiKam 清单"}</button>
            ${col.catalog?`<button class="btn-sm" data-action="browse">浏览合集图片</button>`:""}
          </div>
        </div>

        <div class="ins-section">
          <div class="ins-title"><span>自动化入库策略</span><span class="tiny">仅用于后续入库</span></div>
          <div class="policy-row">
            <div>
              <div class="small" style="font-weight:600">入库后自动标签预测</div>
              <div class="tiny muted">${tagAuto.text}</div>
            </div>
            <label class="switch">
              <input type="checkbox" aria-label="入库后自动标签预测" ${col.autoTag ? 'checked' : ''} ${!state.online ? "disabled":""} data-policy="autoTag" />
              <span class="switch-track"></span>
            </label>
          </div>
          <div class="policy-row">
            <div>
              <div class="small" style="font-weight:600">入库后自动人脸扫描</div>
              <div class="tiny muted">${faceAuto.text}</div>
            </div>
            <label class="switch">
              <input type="checkbox" aria-label="入库后自动人脸扫描" ${col.autoFace ? 'checked' : ''} ${!state.online ? "disabled":""} data-policy="autoFace" />
              <span class="switch-track"></span>
            </label>
          </div>
          <div class="tiny muted" style="margin-top:6px">开关是后续自动化策略，不是暂停、取消或清理已有任务的按钮。</div>
        </div>

        <div class="ins-section">
          <div class="ins-title">
            <span>合集入库统计</span>
            ${state.online && col.enabled && col.faceDone<col.total && col.faceDone!=null?'<button class="btn-sm" data-action="faces">补扫人脸</button>':''}
            ${!isChecked ? `<button class="btn-quiet btn-sm" style="padding:1px 6px" data-action="runCompletenessCheck">检查完成度</button>` : `<span class="tiny">${state.checkStatus==="checked"?"合集范围":"历史快照"}</span>`}
          </div>
          <div class="stat-grid">
            <div class="stat-cell"><div class="k">可用入库图片</div><div class="v">${nf(col.total)}</div><div class="s">去重资产 · 同步缺失 ${nf(col.missingCount)}</div></div>
            <div class="stat-cell"><div class="k">${col.models.length===2?"标签双来源就绪":"标签全来源就绪"}</div><div class="v">${isChecked && statsKnown(col) ? nf(col.dualReady) : '—'}</div><div class="s">${isChecked && statsKnown(col) ? `${col.models.map(m=>esc(m.name)+" "+nf(m.completed)).join(" · ")||"未启用来源"}` : '尚未检查'}</div></div>
            <div class="stat-cell"><div class="k">人物检测完成</div><div class="v">${isChecked && statsKnown(col) ? nf(col.faceDone) : '—'}</div><div class="s">${isChecked && statsKnown(col) ? `按入库图片计` : '尚未检查'}</div></div>
            <div class="stat-cell"><div class="k">已知标签缺口</div><div class="v">${isChecked && statsKnown(col) ? nf(col.gapCount) : '—'}</div><div class="s">${col.pendingPublish!=null ? `待发布 ${col.pendingPublish} 对` : '以核验快照为准'}</div></div>
          </div>
        </div>

        <div class="ins-section">
          <div class="ins-title">
            <span>合集空间占用</span>
            ${col.spaceState === 'loaded' ? `<button class="btn-quiet btn-sm" style="padding:1px 6px" data-action="calcCollectionSpace" data-id="${esc(col.id)}">重新计算</button>` : ''}
          </div>
          ${spaceHtml}
          <details class="local-cleanup"><summary class="small muted">清理本合集数据</summary></details>
        </div>

<div class="ins-section"><div class="ins-title">登记管理</div>
          <div style="padding-top:10px;border-top:1px solid var(--line);display:flex;justify-content:space-between;align-items:center">
            <span class="tiny muted">移除登记可能影响图库引用与索引；原图不删除</span>
            <button class="btn-danger btn-sm" ${!state.online ? 'disabled' : ''} data-action="openRemoveModal" data-id="${esc(col.id)}">移除合集</button>
          </div>
        </div>

      `;
    }

    function secondary(){
        const panel=$("digikamCard");
        panel.innerHTML=`<div class="card-head"><h3>digiKam 集成</h3></div><div class="pad"></div>`;
        digikam(panel);
        const storage=$("storageCard");
        storage.innerHTML=`<div class="card-head"><h3>图库数据与存储位置</h3><span class="tiny muted">仅含 PVI 内部数据</span></div>
            <div class="pad"><div class="notice-box"><strong>路径区分</strong> · 迁移内部数据目录不会移动原始图片文件夹。</div></div>`;
        location(storage.querySelector(".pad"),value=>{state.storageTotal=value;renderOverview();});
        $("maintenanceCard").innerHTML=`<div class="card-head">
          <h3>维护与清理</h3>
          <span class="tiny muted">按风险分级确认</span>
        </div>
        <div class="pad">
          <div class="tool-row">
            <div><strong class="small">清理预览缓存</strong><div class="tiny muted">释放预览图缓存空间，后续浏览时按需重建</div></div>
            <button class="btn-sm" data-kind="previews">清理</button>
          </div>
          <div class="tool-row">
            <div><strong class="small">清理缺失图片登记</strong><div class="tiny muted">核验并清理数据库中已不存在于磁盘的文件记录（不删磁盘文件）</div></div>
            <button class="btn-sm" data-kind="missing">核验清理</button>
          </div>

          <details class="danger-details">
            <summary>
              <span>重置识别数据（高影响危险操作区）</span>
              <span class="tiny">默认收起 · 展开操作</span>
            </summary>
            <div class="danger-body">
              <div class="tool-row">
                <div><strong class="small" style="color:var(--red)">清理标签预测</strong><div class="tiny muted">重置 AI 标签预测数据，需重新触发补扫计算</div></div>
                <button class="btn-danger btn-sm" data-kind="tags">重置…</button>
              </div>
              <div class="tool-row">
                <div><strong class="small" style="color:var(--red)">清理人脸数据</strong><div class="tiny muted">重置人脸检测与人物聚类结果，需重新扫描</div></div>
                <button class="btn-danger btn-sm" data-kind="people">重置…</button>
              </div>
            </div>
          </details>
        </div>`;
        const actions=cleanup("all",status,clearStats);
        $("maintenanceCard").querySelectorAll("button").forEach(placeholder=>{
            const b=actions.querySelector(`[data-cleanup="${placeholder.dataset.kind}"]`);
            b.className=placeholder.className;
            b.textContent=placeholder.textContent;
            placeholder.replaceWith(b);
        });
    }
    function clearStats(){
        spaces.clear();
        statistics.delete(coverageKey);
        state.coverage=null;
        state.checkStatus="unchecked";
        state.storageTotal=null;
        render();
    }
    function render(){
        if(!page.isConnected)return;
        const stats=new Map(state.coverage&&state.coverage.items.map(x=>[x.library_id,x]));
        for(const col of state.collections){
            const entry=stats.get(col.id), models=(entry||{}).models||[];
            const total=(entry||{}).total, dualReady=models.length?entry.tags_completed:null;
            Object.assign(col,{total,models,dualReady,faceDone:(entry||{}).people_completed,
                gapCount:dualReady!=null?total-dualReady:null,spaceState:"idle"},spaces.get(col.id));
        }
        renderHeaderActions();
        renderGlobalBanner();
        renderOverview();
        renderCollections();
        if(!state.loaded){
            $("colList").textContent="合集信息暂不可用";
            $("colCountChip").textContent="—";
            $("visibleCount").textContent="";
        }
        const c=find(state.selectedId);
        inspector($("desktopInspector"),c);
        if((drawer||{}).open)inspector(drawer.querySelector(".overlay-body"),c);
        $("secondaryArea").inert=!state.online;
        if($("addPathInput")){
            $("confirmAddBtn").disabled=!state.online||!$("addPathInput").value.trim();
            $("addPathHint").textContent=state.online?"提交后由后台核验实际路径。":"当前连接不可用，已保留输入。";
        }
        if(menu.matches(":popover-open")&&(!state.online||!valid(menuTarget))){
            menu.hidePopover();
            if(state.online)status.textContent="合集配置已变化，请重新核对操作目标。";
        }
    }
    function valid(c){
        const current=find(c.id);
        return current&&c.path===current.path&&c.revision===current.revision&&
            c.catalog===current.catalog&&c.imported===current.imported&&
            (c.task||{}).id===(current.task||{}).id;
    }
    function inspector(node,c){
        const html=buildInspectorHTML(c);
        if(node.snapshot===html&&node.dataset.id===((c||{}).id||""))return;
        const top=node.scrollTop, same=node.dataset.id===(c||{}).id;
        const open=same&&(node.querySelector(".local-cleanup")||{}).open;
        node.dataset.id=(c||{}).id||"";
        node.innerHTML=node.snapshot=html;
        if(!c)return;
        if(policyWrite===c.id)node.querySelectorAll("[data-policy]").forEach(x=>x.disabled=true);
        const details=node.querySelector(".local-cleanup");
        details.open=!!open;
        details.append(cleanup(c.id,status,clearStats));
        details.inert=!state.online;
        node.scrollTop=same?top:0;
    }
    async function check(){
        if(state.checkStatus==="checking")return;
        state.checkStatus="checking";render();
        const before=revision;
        try{
            const result=await readStatistic(coverageKey);
            const entry=statistics.get(coverageKey);
            if(!entry||entry.data!==result)return;
            state.coverage=result;
            state.when=entry.time;
            entry.revision=before;
            state.checkStatus=before===revision?"checked":"stale";
        }catch(e){state.checkStatus="failed";status.textContent=e.message;}
        render();
    }
    async function refresh(){
        const current=++serial;
        try{
            const [{items},modes,sync,active]=await Promise.all(["libraries","digikam_catalog_status",
                "collection_sync_status","system_activity"].map(name=>call(name)));
            if(current!==serial||!page.isConnected)return;
            activity=active;
            state.online=true;
            state.globalBg=!active.worker_online?"unknown":!active.background_paused?"running":
                active.selective?"exception":active.in_flight?"draining":"paused";
            revision=[sync.catalog_revision,sync.prediction_revision,sync.people_revision,
                items.map(l=>[l.library_id,l.revision]).join()].join("/");
            const cached=statistics.get(coverageKey);
            const finished=state.collections.some(c=>c.tasks.some(t=>t.overview&&t.state!=="PARTIAL"&&
                !active.items.some(next=>next.id===t.id)));
            if((cached||{}).data&&!["checking","failed"].includes(state.checkStatus)){
                state.coverage=cached.data;state.when=cached.time;
                state.checkStatus=cached.revision===revision?"checked":"stale";
            }
            const byId=new Map(sync.items.map(x=>[x.library_id,x]));
            const prev=find(state.selectedId);
            state.collections=items.map(l=>{
                const id=l.library_id,row=byId.get(id)||{},phase=row.phase;
                const tasks=active.items.filter(t=>t.library_id===id);
                if(row.partial_tag_operation&&!tasks.some(t=>t.overview||t.id===row.partial_tag_operation)){
                    tasks.push({id:row.partial_tag_operation,state:"PARTIAL",title:"精准补扫标签"});
                }
                const task=tasks.find(t=>t.overview)||tasks[0],v=(task||{}).overview;
                const date=row.last_success_at?new Date(row.last_success_at):null;
                return Object.assign({},l,{id,name:l.display_name,path:l.root,phase,task,tasks,taskName:(task||{}).title,hasLinkedTask:!!task,
                    pendingPublish:(v||{}).pending==null?null:v.pending+(v.historical_pending||0),
                    autoTag:l.auto_tags,autoFace:l.auto_people,offline:phase==="OFFLINE",accessible:l.enabled&&phase!=="OFFLINE",
                    issue:["INCOMPLETE","RETRYING"].includes(phase)||row.failed>0,missingCount:row.state?row.missing:null,
                    catalog:Object.hasOwn(modes.libraries,id),imported:(modes.imported||[]).includes(id),
                    lastSync:date?date.toLocaleString("sv-SE").slice(0,16).replaceAll("-","/"):""});
            });
            if(!state.loaded||state.selectedId===undefined)state.selectedId=(items[0]||{}).library_id;
            if(prev&&prev.path!==(find(prev.id)||{}).path){
                state.selectedId=null;
                if(drawer)drawer.close();
                status.textContent="合集已变化，请重新选择并核对路径。";
            }
            state.loaded=true;
            if(finished&&state.checkStatus==="stale")void check();
        }catch(e){
            if(current!==serial)return;
            state.online=false;
        }
        render();
    }
    function overlay(title,side,html){
        const d=element("dialog","",{class:"collections-v2"+(side?" side":""),"aria-label":title});
        d.innerHTML=html;
        page.append(d);d.onclose=()=>d.remove();d.showModal();
        return d;
    }
    function select(id,show=false){
        state.selectedId=id;
        if(show||matchMedia("(max-width:1180px)").matches){
            drawer=overlay("合集详情",true,`<div class="overlay-head"><h2>合集详情</h2><button class="btn-quiet btn-sm" data-action="closeOverlay">✕</button></div><div class="overlay-body" style="padding:0"></div>`);
        }
        render();
    }
    function more(c,anchor){
        menuTarget=c;
        menu.dataset.id=c.id;
        menu.replaceChildren();
        for(const [action,label] of [["triggerRescan",c.enabled?"重新扫描":"重新启用"],
            ["triggerRescanTag","补扫标签"],["openHistoryDrawer","查看补扫记录"],
            ["reuseDigikamManifest",c.imported?"撤销 digiKam 导入":c.catalog?"关闭清单复用并入库":"复用 digiKam 清单"],
            ["copyCollectionPath","复制路径"],["space","查看空间占用"],["details","查看详情"],
            ["goToLogs","查看关联后台任务"],["openRemoveModal","移除合集…"]]){
            if(action==="goToLogs"&&!c.task)continue;
            if(action==="openRemoveModal")menu.append(element("div","",{class:"menu-sep"}));
            const item=element("button",label,{class:"menu-item"+(action==="openRemoveModal"?" danger":"")});
            item.dataset.action=action;
            item.disabled=(["triggerRescan","triggerRescanTag"].includes(action)&&(busyCol(c)||c.offline))||
                (["triggerRescanTag","reuseDigikamManifest"].includes(action)&&!c.accessible);
            menu.append(item);
        }
        const b=anchor.getBoundingClientRect();
        menu.showPopover();
        menu.style.left=Math.max(0,b.right-menu.offsetWidth)+"px";
        menu.style.top=Math.max(0,Math.min(b.bottom+4,innerHeight-menu.offsetHeight-6))+"px";
    }
    function add(){
        const d=overlay("添加本地合集",false,`        <div class="overlay-head">
          <div>
            <h2>添加本地合集</h2>
            <div class="tiny muted">登记本地图片文件夹并配置入库后自动化策略</div>
          </div>
          <button class="btn-quiet btn-sm" data-action="closeOverlay">✕</button>
        </div>
        <div class="overlay-body">
          <div class="field">
            <label for="addPathInput">本地文件夹绝对路径</label>
            <div class="row">
              <input type="text" id="addPathInput" aria-label="合集目录" class="mono" placeholder="例如：本地文件夹绝对路径" />
              <button data-action="pick">选择文件夹</button>
            </div>
            <div id="addPathHint" class="tiny muted" style="margin-top:6px">请输入或粘贴本机存在的文件夹绝对路径。</div>
          </div>

          <div class="field">
            <label style="display:flex;align-items:center;gap:7px;font-weight:500;cursor:pointer">
              <input type="checkbox" id="addReuseDigikam" />
              <span>复用 digiKam 扫描清单（若存在匹配记录）</span>
            </label>
          </div>

          <div class="policy-row">
            <div><div class="small" style="font-weight:600">入库后自动标签预测</div><div class="tiny muted">新图片入库后自动纳入标签预测队列</div></div>
            <label class="switch"><input type="checkbox" id="addAutoTag" aria-label="入库后自动标签预测" /><span class="switch-track"></span></label>
          </div>
          <div class="policy-row">
            <div><div class="small" style="font-weight:600">入库后自动人脸扫描</div><div class="tiny muted">新图片入库后自动纳入人物检测队列</div></div>
            <label class="switch"><input type="checkbox" id="addAutoFace" aria-label="入库后自动人脸扫描" /><span class="switch-track"></span></label>
          </div>

          <div class="notice-box" style="margin-top:12px;margin-bottom:0">
            核对范围并确认后将登记合集并提交入库扫描任务，图片索引与 AI 推理不会在点击瞬间完成，可在「日志」页查看真实执行进度。
          </div>
        </div>
        <div class="overlay-foot">
          <button data-action="closeOverlay">取消</button>
          <button class="btn-primary" id="confirmAddBtn" disabled data-action="submitAddCollection">预览添加</button>
        </div>
`);
        const input=$("addPathInput"),submit=$("confirmAddBtn");
        input.oninput=()=>{submit.disabled=!state.online||!input.value.trim();};
        input.onkeydown=e=>{if(e.key==="Enter"&&!e.isComposing)submit.click();};
        input.focus();
    }
    async function run(e){
        const b=e.target.closest("[data-action],[data-filter]");
        if(!b||!page.contains(b)||b.disabled)return;
        if(b.dataset.filter){state.filter=b.dataset.filter;renderCollections();return;}
        const action=b.dataset.action,id=(b.closest("[data-id]")||page).dataset.id;
        const c=find(id), d=b.closest("dialog"), key=id||action;
        if(menu.contains(b)){
            menu.hidePopover();
            if(!valid(menuTarget)){status.textContent="合集已变化，请重新核对。";return;}
        }
        if(locks.has(key)||id&&!c)return;
        if(action==="closeOverlay"){d.close();return;}
        if(action==="reload"){await refresh();return;}
        if(action==="goToLogs"){
            const job=b.dataset.job||(c&&c.task||{}).id;
            if(d)d.close();router.show(job?"/system?"+new URLSearchParams({q:job}):"/system");return;
        }
        if(c&&["triggerRescan","triggerRescanTag"].includes(action)&&(busyCol(c)||c.offline)){
            status.textContent="当前合集有在途任务或目录离线，请核对后再操作。";return;
        }
        if(action==="selectCollection"||action==="details"){select(id,action==="details");return;}
        if(!state.online){
            status.textContent="后台连接不可用，请重新连接。";
            if(d&&d.querySelector("#addPathHint"))d.querySelector("#addPathHint").textContent=status.textContent;
            return;
        }
        locks.add(key);
        status.textContent="";
        try{
            switch(action){
            case "reset":$("colSearch").value="";state.filter="all";renderCollections();break;
            case "storage":$("storageCard").scrollIntoView({behavior:"smooth"});break;
            case "toggleActionMenu":more(c,b);break;
            case "copyCollectionPath":await navigator.clipboard.writeText(c.path);status.textContent="已复制路径。";break;
            case "openAddCollectionModal":add();break;
            case "openDigikamModal":$("digikamCard").querySelectorAll("button")[1].click();break;
            case "pick":{
                const {folder}=await call("pick_folder");
                if(folder&&d.open){$("addPathInput").value=folder;$("addPathInput").oninput();}
                break;
            }
            case "submitAddCollection":
                await showPreview({action:"add",root:$("addPathInput").value.trim(),digikam_catalog:$("addReuseDigikam").checked,
                    auto_tags:$("addAutoTag").checked,auto_people:$("addAutoFace").checked},d);break;
            case "runCompletenessCheck":await check();break;
            case "triggerRescan":await showPreview(c.enabled?{action:"rescan",library_id:id}:{action:"add",root:c.path});break;
            case "triggerRescanTag":case "faces":await scan(c,action==="faces"?"faces":"tags",status);await refresh();break;
            case "openHistoryDrawer":await historyFor(c);break;
            case "reuseDigikamManifest":case "browse":await catalog(c,action==="browse");break;
            case "openRemoveModal":await showPreview({action:"remove",library_id:id,background:true});break;
            case "space":{
                select(id);
                const panel=drawer&&drawer.open?drawer:$("desktopInspector");
                panel.querySelector(".local-cleanup").parentElement.scrollIntoView({block:"center"});
                break;
            }
            case "calcCollectionSpace":{
                spaces.set(id,{spaceState:"loading"});render();
                try{
                    const r=await call("collection_storage",id);
                    spaces.set(id,{spaceState:"loaded",spaceData:{thumb:format(r.thumbnail_bytes),preview:format(r.preview_bytes),
                        indexEst:format(r.tag_result_bytes),rawRef:format(r.original_bytes)}});
                }catch(e){spaces.set(id,{spaceState:"error"});throw e;}
                finally{render();}
            }
            }
        }catch(err){
            status.textContent=err.message;
            if((d||{}).open)(d.querySelector("#addPathHint")||d.querySelector(".overlay-head")).prepend(element("span",err.message,{role:"alert"}));
        }finally{locks.delete(key);}
    }
    page.addEventListener("click",run);
    page.addEventListener("keydown",e=>{
        if(e.target.matches(".col-item")&&["Enter"," "].includes(e.key)){
            e.preventDefault();select(e.target.dataset.id);
        }
    });
    page.addEventListener("change",async e=>{
        const input=e.target,field=input.dataset.policy;
        if(!field)return;
        const id=input.closest("[data-id]").dataset.id,c=find(id);
        if(!state.online||!c||policyWrite||locks.has(id)){input.checked=!input.checked;return;}
        locks.add(id);
        policyWrite=id;
        page.querySelectorAll("[data-policy]").forEach(x=>x.disabled=true);
        try{
            const values=Object.assign({},c,{[field]:input.checked});
            await call("collection_automation",id,{expected_revision:c.revision,auto_tags:!!values.autoTag,auto_people:!!values.autoFace});
            status.textContent="已保存自动处理设置。";
        }catch(error){status.textContent=error.message;input.checked=!input.checked;}
        finally{policyWrite=null;locks.delete(id);$("desktopInspector").snapshot=null;if((drawer||{}).open)drawer.querySelector(".overlay-body").snapshot=null;await refresh();}
    });
    $("colSearch").oninput=renderCollections;
    $("colSort").onchange=renderCollections;
    $("colList").append(element("div","正在读取合集…",{class:"empty-state",role:"status"}));
    secondary();
    $("secondaryArea").inert=true;
    return {page,refresh};
}
module.exports={collections};
