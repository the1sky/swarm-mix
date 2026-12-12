"use strict";
const dispatchPanel = (() => {
  const $ = id => document.getElementById(id);
  const make = (tag, text, cls) => {
    const n = document.createElement(tag);
    if (text != null) n.textContent = String(text);
    if (cls) n.className = cls;
    return n;
  };
  const line = (text, cls="caption") => make("p", text, cls);
  const names = {fit:"匹配",quality:"质量",reliability:"可靠性",latency:"速度",cost:"成本",capacity:"容量"};
  const traits = {architecture_refactor:"架构",algorithm_state:"算法",frontend_multimodal:"前端",bug_hunting:"缺陷识别",throughput_efficiency:"吞吐"};
  const taskNames = {frontend_ui:"前端开发",backend_refactor:"模块编码",architecture:"架构设计",algorithm_state:"状态与算法",cross_verify:"独立审查",scout_daemon:"只读检索",monitor:"巡检",transport_smoke:"连通性测试"};
  const status = {success:"调用成功",timeout:"超时",auth:"认证失败",error:"调用失败",cancelled:"已取消"};
  const quality = {first_pass:"首次通过",reworked:"已返工",confirmed_clean:"确认无缺陷",confirmed_defect:"缺陷已核实",false_positive:"误报",missed_defect:"漏报"};
  const task = t => taskNames[t] || t;
  const hostName = id => ({codex:"Codex",agy:"Antigravity",claude:"Claude Code"})[id]||"Codex";
  const number = (v,n=4) => Number.isFinite(v) ? String(Number(v.toFixed(n))) : "—";
  const pct = v => Number.isFinite(v) ? (100*v).toFixed(1)+"%" : "—";
  const date = v => new Date(v*1000);
  const stamp = v => date(v).toLocaleString("zh-CN",{hour12:false});
  const localDay = v => { const d=date(v); return new Date(d.getTime()-d.getTimezoneOffset()*60000).toISOString().slice(0,10); };
  const terms = (obj,labels,format) => Object.entries(obj||{}).map(([k,v]) => (labels[k]||k)+" "+format(v)).join("  ·  ");
  const choose = (select, rows) => {
    const saved = select.value;
    select.replaceChildren(...rows.map(([key,title])=>new Option(title,key)));
    if (rows.some(r=>r[0]===saved)) select.value=saved;
  };
  let data, serial=0, lastKey="", lastPreview="";
  function navigate() {
    const pages=["history","routes","runs","catalog"];
    const view=pages.includes(location.hash.slice(1)) ? location.hash.slice(1) : "history";
    for (const id of pages) {
      $(id).hidden=view!==id;
      document.querySelector('nav a[href="#'+id+'"]').setAttribute("aria-current",view===id?"page":"false");
    }
    window.scrollTo(0,0);
  }
  window.addEventListener("hashchange",navigate);
  navigate();
  function linkRun(target,label) {
    const button=make("button",label,"inline-link");
    button.onclick=()=>{ reset(); $("decision-filter").value=target; show(); };
    return button;
  }
  function execution(entry) {
    const box=make("div",null,"attempts");
    if (!entry.attempts.length) box.append(line("已保存决策，尚未匹配到执行记录。"));
    for (const r of entry.attempts) {
      const row=make("div",null,"attempt");
      row.append(make("strong",status[r.status]||r.status,r.status==="success"?"ok":"warning"),
                 make("code",r.actual+" · "+r.effort),make("span",r.elapsed==null?"耗时未知":number(r.elapsed,3)+" 秒"));
      box.append(row, line([r.channel, r.tokens==null?"Token 未采集":r.tokens.toLocaleString()+" tokens",
        r.cost==null?"费用未知":"$"+number(r.cost,6),quality[r.verdict]||"质量未确认"].join("  ·  ")));
      if (r.planned && r.planned!==r.actual) box.append(line("计划与实派不同 · "+r.planned+" → "+r.actual,"warning"));
      const inWindow=Date.now()/1000-r.finished<180*86400 && r.status!=="cancelled";
      const note=r.task==="transport_smoke"?"仅计入连通性测试，不参与业务任务排名":
        !inWindow?"不在当前统计窗口内":r.verdict?"可靠性与已确认质量可用于后续同类评分":
        r.status==="success"?"可用于后续可靠性与耗时校准，未计入质量":"记录通道可靠性，未计入质量";
      box.append(line(note+"  ·  "+stamp(r.finished)));
      if(r.effect){
        const effect=Object.entries(r.effect).filter(([,v])=>v!==0)
          .map(([k,v])=>names[k]+" "+(v>0?"+":"")+number(v,6)).join(" · ");
        box.append(line("本条记录对当前同类指标的影响（加权前）  "+(effect||"暂无变化")));
      }
      if(r.steps?.length){
        const tools=make("details");
        const labels={read:"读取文件",search:"搜索",test:"运行测试",apply_patch:"修改文件",command:"命令",mcp:"MCP",other:"其他工具"};
        tools.append(make("summary","工具调用 · "+r.steps.length+" 次"));
        r.steps.forEach((step,i)=>tools.append(line([i+1,labels[step.tool],status[step.status]||"状态未知",
          step.exit_code!=null?"退出码 "+step.exit_code:null,step.seconds!=null?step.seconds+" 秒":null].filter(Boolean).join("  ·  "))));
        box.append(tools);
      }
      const detail=make("details"); detail.append(make("summary","执行编号"),make("code",r.run_id));
      if (r.retry_of) detail.append(line("重试来源 "+r.retry_of));
      box.append(detail);
      if (r.previous) {
        const prev=data.history.find(item=>item.id===r.previous);
        const attempt=prev?.attempts.find(a=>a.run_id===r.retry_of);
        if(attempt) box.append(line("重试来源 "+attempt.actual+" · "+status[attempt.status]+" → "+r.actual));
        box.append(linkRun(r.previous,"查看前次失败或重试来源 ↗"));
      }
      for (const key of r.retries||[]) box.append(linkRun(key,"查看后续重试 ↗"));
    }
    return box;
  }
  function weightView(s) {
    const p=s.policy, box=make("div",null,"weight-zone");
    if (!p) {box.append(line("没有符合条件的候选。"));return box;}
    const a=p.signals;
    box.append(make("h3","本次决策权重"),line([
      ({low:"低风险",normal:"一般风险",high:"高风险"})[a.risk],"复杂度 "+a.complexity,
      a.deadline_seconds?"目标 "+a.deadline_seconds+" 秒":"未设时限",
      a.max_cost_units?"相对成本上限 "+a.max_cost_units:"未设成本上限",a.min_context?"最少 "+a.min_context+" 上下文":null
    ].filter(Boolean).join("  ·  ")));
    const grid=make("div",null,"weight-grid");
    for (const [k,v] of Object.entries(p.weights)) {
      const col=make("div"), bar=make("meter");
      bar.min=0; bar.max=1; bar.value=v; bar.setAttribute("aria-label",names[k]);
      col.append(make("span",names[k]),make("strong",pct(v)),bar);
      const adj=p.calibration[k];
      col.append(make("small",p.observations[k] ? "校准 "+(adj>0?"+":"")+pct(adj) : "任务先验"));
      grid.append(col);
    }
    const why=make("details");
    why.append(make("summary","查看权重依据与五维能力画像"),
      line("复杂度与能力需求影响匹配，风险影响质量和可靠性，交付时间影响速度，限额影响成本，上下文需求影响容量。每项按同类反馈校准，再归一化。"),
      line("历史样本  ·  "+terms(p.observations,names,String)),
      line("匹配分内部的五项占比  ·  "+terms(s.skills,traits,pct)));
    box.append(grid,why);
    return box;
  }
  function breakdown(r,s) {
    const box=make("div",null,"breakdown");
    if (r.reasons.length) box.append(line(r.reasons.join(" · "),"warning"));
    box.append(line("五维能力  ·  "+terms(r.scores,traits,v=>number(v,3))),
      line("能力匹配 "+number(r.fit)+"  ·  "+(r.prior_source==="card"?"内置画像":"推断画像")+"  ·  上下文 "+(r.context_window??"未知")+"  ·  额度 "+pct(r.quota_pct)));
    if (!r.components) { box.append(line("硬约束未通过，未计算综合排名。")); return box; }
    const raw=r.raw;
    const inputs={fit:number(r.capability),quality:r.assessed?raw.positive+"/"+r.assessed:"未验收",
      reliability:r.samples?raw.successes+"/"+r.samples:"未知",latency:raw.elapsed_mean==null?"未知":number(raw.elapsed_mean,1)+" s",
      cost:raw.cost_mean==null?"估算 "+number(r.cost_units):"$"+number(raw.cost_mean),
      capacity:r.context_window?.toLocaleString()??"未知"};
    const table=make("table",null,"metric-table"), head=make("tr");
    for(const title of ["维度","原始值","归一分","权重","贡献"]) head.append(make("th",title));
    table.append(head);
    for(const [k,name] of Object.entries(names)){
      const tr=make("tr");
      for(const val of [name,inputs[k],number(r.normalized[k],5),pct(s.policy.weights[k]),String(r.components[k])]) tr.append(make("td",val));
      table.append(tr);
    }
    const wrap=make("div",null,"scroll-table"); wrap.append(table);
    box.append(wrap,line("匹配分调整  ·  "+terms(r.fit_adjustments,{tier:"层级",effort:"档位",generation:"代际"},v=>number(v))),
      line("本任务同档位历史试用 "+(r.prior_trials??"未采集")+" · "+(r.samples?"已积累样本":r.trial_eligible&&!r.superseded?"暂无样本，低风险派单可评估试用资格":"暂无样本，当前不参与试用")),
      line("实际执行 "+r.samples+" 次  ·  已验收 "+r.assessed+" 次  ·  历史数据权重 "+pct(raw.confidence)+"（衰减后样本占比）"),
      line("试用不加分，按队列保留名额。原始总分 "+r.score+"  ·  "+r.execution_channel));
    return box;
  }
  function comparison(s) {
    const group=make("div",null,"comparison"), valid=s.rows.filter(r=>r.rank), excluded=s.rows.filter(r=>!r.rank);
    group.append(make("h3","候选对比 · "+valid.length+" 个入围"),line("各列为加权贡献。展开模型可核对原始值、归一分和历史数据。"));
    function table(rows,filtered){
      const wrap=make("div",null,"scroll-table"), t=make("table",null,"compare-table"), head=make("tr");
      const labels=filtered?["模型与档位","通道","筛除原因"]:["排名 / 模型与档位","总分",...Object.values(names),"执行 / 验收"];
      for (const label of labels) head.append(make("th",label));
      t.append(head);
      for (const r of rows) {
        const row=make("tr",null,r.id===s.selected?"selected":""), cell=make("td"), btn=make("button",null,"model-toggle");
        const chosen=r.id===s.selected;
        btn.append(make("strong",(r.rank?r.rank+"  ":"")+r.id),make("small",[r.channel, r.effort, chosen?"选中":null,
            r.samples===0?"无同类样本":null].filter(Boolean).join(" · ")));
        cell.append(btn);row.append(cell);
        const values=filtered?[r.channel,r.reasons.join(" · ")]:[String(r.score),...Object.keys(names).map(k=>number(r.components[k],4)),r.samples+" / "+r.assessed];
        for (const v of values) row.append(make("td",v));
        const drawer=make("tr"), detail=make("td"); detail.colSpan=labels.length; drawer.hidden=true;drawer.append(detail);
        btn.setAttribute("aria-expanded","false");btn.onclick=()=>{
          if (!detail.childElementCount) detail.append(breakdown(r,s));
          drawer.hidden=!drawer.hidden;btn.setAttribute("aria-expanded",String(!drawer.hidden));
        };
        t.append(row,drawer);
      }
      wrap.append(t);return wrap;
    }
    if(valid.length) group.append(table(valid,false));
    const dropped=make("details",null,"excluded");
    dropped.append(make("summary","未入围 · "+excluded.length+" 个候选及原因"),table(excluded,true));
    group.append(dropped);return group;
  }
  function describe(s,entry){
    const block=make("div",null,"decision"), selected=s.rows.find(r=>r.id===s.selected);
    const runner=s.rows.find(r=>r.rank && r!==selected);
    const basis={pinned:"明确指定",trial:"新模型试用",constrained:"约束筛选后排名第一",ranked:"综合评分第一"};
    const heading=make("div",null,"decision-head");
    heading.append(make("span",entry?"历史快照":"实时预检","tag"),make("span",task(s.task)),make("span",hostName(s.host)+(s.external?" · CLI 调用":s.scoped_tools?" · 限定工具":" · 原生派单")));
    block.append(heading,make("h3",s.selected||"无合格模型","chosen-name"));
    if(selected){
      block.append(line([basis[s.basis],selected.channel,"得分 "+selected.score, s.recommended!==s.selected?"路由首选 "+s.recommended:null].filter(Boolean).join("  ·  "),"reason"));
      if(runner){
        const delta=selected.score-runner.score;
        const f=Object.keys(names).sort((a,b)=>Math.abs(selected.components[b]-runner.components[b])-Math.abs(selected.components[a]-runner.components[a]))[0];
        const gap=selected.components[f]-runner.components[f];
        block.append(line("与 "+runner.id+" 相比，总分差 "+(delta>0?"+":"")+number(delta,6)+"，差异最大的是"+names[f]+"（"+(gap>0?"+":"")+number(gap,6)+"）。"));
      }
      const tr=s.trial;
      const stage=tr.trial?"本次获得试用名额":selected.samples?"已有实际样本":selected.prior_trials?"曾获试用名额":"暂无同类执行样本";
      block.append(line([stage,selected.prior_trials!=null?"此前试用派单 "+selected.prior_trials+" 次":null,
       "同类执行 "+selected.samples+" 次","质量确认 "+selected.assessed+" 次",
       tr.interval?"每 "+tr.interval+" 次预留 1 次 · 本轮序号 "+tr.eligible_dispatch+" · 队列 "+tr.queue_length+" · 今日剩余 "+tr.remaining_today:null,
       tr.reason==="budget_exhausted"?"试用预算已用完":null].filter(Boolean).join("  ·  ")));
    }
    return block;
  }
  function render(container,entry,s){
    container.replaceChildren();
    if(entry) container.append(line(stamp(entry.created)+"  ·  "+entry.id+"  ·  会话 "+(entry.session||"未采集"),"metadata"));
    if(s) container.append(describe(s,entry));
    else container.append(line("历史决策快照未采集。仅展示执行事实，不套用当前权重。","empty-state"));
    if(entry) container.append(execution(entry));
    if(s) container.append(weightView(s),comparison(s));
  }
  async function show(){
    const id=$("decision-filter").value;
    const entry=data.history.find(x=>x.id===id);
    const key=JSON.stringify(entry)||"none";
    if(key===lastKey)return;
    const rev=++serial;
    const node=$("history-view");
    if(!entry){node.replaceChildren(line("当前筛选条件下暂无派单。","empty-state"));lastKey=key;return;}
    let snap=null;
    if(!entry.legacy){
      node.replaceChildren(line("正在读取派单时保存的快照…"));
      const response=await fetch("api/decision/"+encodeURIComponent(id),{cache:"no-store"});
      if(!response.ok)throw Error("history");
      snap=await response.json();
    }
    if(rev===serial){render(node,entry,snap);lastKey=key;}
  }
  function filter(){
    const session=$("session-filter").value, target=$("task-filter").value, day=$("day-filter").value;
    const host=$("host-filter").value;
    const rows=data.history.filter(x=>(!host||x.host===host)&&(!session||(x.session||"unknown")===session)&&(!target||x.task===target)&&(!day||localDay(x.created)===day));
    $("history-count").textContent=rows.length+" / "+data.history.length+" 条记录";
    choose($("decision-filter"),rows.map(x=>[x.id,[stamp(x.created),hostName(x.host),task(x.task),x.model,x.trial?"试用":null,x.legacy?"未采集快照":null].filter(Boolean).join(" · ")]));
    return show();
  }
  function reset(){
    for(const f of ["host-filter","session-filter","task-filter","day-filter"]) $(f).value="";
    return filter();
  }
  function preview(){
    const p=data.previews[$("preview-filter").value];if(!p){lastPreview="";$("preview-view").replaceChildren(line("未找到可用的原生派单通道。"));return;}
    const key=JSON.stringify(p);
    if(key!==lastPreview){render($("preview-view"),null,p);lastPreview=key;}
  }
  for(const f of ["host-filter","session-filter","task-filter","day-filter"]) $(f).onchange=filter;
  $("clear-filter").onclick=reset;$("decision-filter").onchange=show;$("preview-filter").onchange=preview;
  return {async update(next){
    const initial=!data;
    data=next;
    choose($("session-filter"),[["","全部会话"],...[...new Set(data.history.map(i=>i.session||"unknown"))].map(x=>[x,x==="unknown"?"未采集":x.slice(0,13)])]);
    choose($("task-filter"),[["","全部任务"],...[...new Set(data.history.map(i=>i.task))].map(x=>[x,task(x)])]);
    choose($("preview-filter"),Object.keys(data.previews).map(x=>[x,task(x)]));
    if(initial && data.previews.frontend_ui)$("preview-filter").value="frontend_ui";
    if(initial && !data.history.length && !location.hash)location.hash="routes";
    preview();await filter();
  }};
})();
