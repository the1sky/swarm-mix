"use strict";
const insights=(()=>{
  const $=id=>document.getElementById(id);
  const {render,task,choose,state,save,stamp,names,number,pct,quality,make,line}=dispatchPanel;
  const form=$("scenario"), trend=$("trend-view"), preview=$("preview-view");
  let data, view, timer, groups=[], simController, trendController, lastResult="";
  const signed=n=>Number.isFinite(n)?(n>0?"+":"")+number(n,7):"—";
  const values = obj=>Object.entries(obj).filter(([,v])=>v).map(([k,v])=>(quality[k]||k)+" "+v+" 次").join(" · ");
  const conditions={risk:"风险",complexity:"复杂度",deadline_seconds:"时限",max_cost_units:"成本上限",
    min_context:"上下文",skills:"能力画像",signals_unavailable:"部分条件未采集",throughput:"吞吐需求",precision:"精度需求"};
  const reasons={stable:"未变",task_conditions_changed:"任务条件变化",feedback_observed:"同期有反馈",mixed_metric_inputs:"含多种影响因素",
    calibration_changed:"权重校准变化",unattributed:"来源未确定"};
  const statuses={insufficient_data:"可对比快照不足",missing_score:"起点或终点未评分",incompatible_scoring:"评分口径不一致",
    mixed_conditions:"任务条件变化，分差不能直接代表能力变化",comparable:"同条件快照"};
  function error(container,copy,action){
    const retry=make("button","重试");
    retry.onclick=()=>{retry.disabled=true;action()};
    container.replaceChildren(line(copy,"warning"),retry);
  }
  async function request(path,query,controller){
    const limit=setTimeout(()=>controller.abort(),30000);
    try{
      const response=await modelRequest("api/"+path+"?"+new URLSearchParams(query),{signal:controller.signal,cache:"no-store"});
      if(!response.ok)throw Error(String(response.status));
      return await response.json();
    }finally{clearTimeout(limit)}
  }
  function scenario(delay=0,background=false){
    if(!data)return;
    clearTimeout(timer);
    simController?.abort();
    const controller=simController=new AbortController();
    const review=$("preview-filter").value==="cross_verify";
    $("author").hidden=!review;
    form.elements.author_family.disabled=!review;
    const scopeEnabled=data.host==="codex" && $("preview-filter").value!=="monitor";
    $("tool-scope").hidden=!scopeEnabled;
    form.elements.scope.disabled=!scopeEnabled;
    const fields=Object.fromEntries(new FormData(form));
    save({scenario:fields});
    if(!background){preview.replaceChildren();lastResult=""}
    if(!form.checkValidity()){
      preview.replaceChildren();
      $("sim-status").textContent="请检查输入范围，目标耗时和成本须大于零。";
      return;
    }
    if(!background)$("sim-status").textContent="正在核对宿主目录与执行记录…";
    timer=setTimeout(async()=>{
      try{
        const result=await request("simulate",{host:data.host,...fields},controller);
        if(controller!==simController)return;
        const s=result.snapshot;
        const warnings=result.warnings||[];
        $("sim-status").textContent=[...warnings,"使用已同步的执行记录。刷新数据可同步近期执行。"].join(" ");
        if(!s){lastResult="";error(preview,"暂时无法计算，请检查宿主状态。",scenario);return}
        const key=JSON.stringify(s,(k,v)=>k==="as_of"?undefined:v);
        if(key!==lastResult){render(preview,null,s);lastResult=key}
      }catch(e){
        if(controller!==simController)return;
        lastResult="";
        $("sim-status").textContent="";
        error(preview,e.message==="400"?"条件超出范围，请调整后重算。":"未能获取模拟结果，请重试。",scenario);
      }
    },delay);
  }
  function table(head,rows){
    const wrap=make("div",null,"scroll-table"), t=make("table");
    for(const [i,fields] of [head,...rows].entries()){
      const row=make("tr");
      for(const v of fields)row.append(make(i?"td":"th",v));
      t.append(row);
    }
    wrap.append(t); return wrap;
  }
  function trendDetail(){
    const group=groups.find(g=>g.key===$("trend-model").value);
    if(!group)return;
    save({trendModel:group.key});
    const {change:c,execution:x,quality:q}=group;
    const summary=make("div",null,"decision trend-head");
    summary.append(make("code",group.model,"chosen-name"),line([task(group.task),group.effort==="unknown"?"档位未知":group.effort,group.channel==="unknown"?"通道未知":group.channel].join(" · ")));
    const times=[c.from_at,c.to_at].filter(Boolean);
    if(times.length){
      const change=c.score_delta==null?"":"　变化 "+signed(c.score_delta);
      summary.append(line(c.from_at===c.to_at?"快照得分 "+number(c.to_score,6):
        "首末快照 "+number(c.from_score,6)+" → "+number(c.to_score,6)+change,"score-change"));
      summary.append(line([...new Set(times)].map(stamp).join(" → ")+" · 本地时间"));
    }
    const note=(c.conditions_changed||[]).map(k=>conditions[k]||k).join("、");
    summary.append(line(statuses[c.status]+(note?" · "+note:""),c.status==="comparable"?"caption":"warning"));
    const stats=make("div",null,"trend-stats");
    for(const [label,value] of [["评分快照",c.scored_snapshots],["执行尝试",x.attempts],["调用成功率",pct(x.success_rate)],
      ["已验收",q.assessed],["首过率",pct(q.first_pass_rate)],["成功平均耗时",x.elapsed_mean==null?"—":number(x.elapsed_mean,2)+" 秒"]]){
      const col=make("div");col.append(make("span",label),make("strong",value));stats.append(col);
    }
    const fragment=document.createDocumentFragment();
    fragment.append(summary,stats,line(["重试 "+x.retries+" 次","成功待验收 "+q.unassessed+" 次",values(q.verdicts),
      x.cost_mean==null?"费用未知":"均费 $"+number(x.cost_mean,6),x.tokens_mean==null?"Token 未采集":"平均 "+number(x.tokens_mean,0)+" tokens"].filter(Boolean).join(" · ")));
    if(c.drivers.length){
      const lead=c.drivers[0];
      const dominant=Math.abs(lead.weight_effect)>Math.abs(lead.metric_effect)?"权重":"指标";
      fragment.append(make("h3",lead.delta?"分差最大的是"+names[lead.dimension]+"项 · "+signed(lead.delta)+"，主要来自"+dominant+"变化":"六项贡献未变"));
      if(lead.dimension==="quality" && lead.metric_effect===0 && lead.weight_effect!==0){
        fragment.append(line("质量归一分未变。其他维度调整后，质量在总分中的占比发生变化。"));
      }
      fragment.append(line("权重与指标分别计算贡献。同期反馈仅作核对，不能单独证明因果。"));
      const drivers=make("div",null,"drivers");
      for(const d of c.drivers){
        const details=make("details");
        const title=make("summary");
        const label=d.reason==="unattributed" && d.metric_effect===0 && d.weight_effect!==0
          ?"权重占比变化":reasons[d.reason]||"未确定";
        title.append(make("strong",names[d.dimension]),make("code",signed(d.delta)),make("span",label));
        const e=d.evidence;
        details.append(title,line("权重贡献 "+signed(d.weight_effect)+" · 指标贡献 "+signed(d.metric_effect)),
          line(["样本 "+number(e.snapshot_samples_before,0)+" → "+number(e.snapshot_samples_after,0),
            "同期新增观察 "+(e.new_observations??"—"),values(e.verdicts||{})].filter(Boolean).join(" · ")));
        drivers.append(details);
      }
      fragment.append(drivers);
    }
    fragment.append(make("h3","每日记录"),line("仅列有记录的日期。日均综合分取自当天候选快照，未采集显示为 —。"));
    fragment.append(table(["日期","日均分","评分次数","选中","执行","已验收","冷却"],
      [...group.points].reverse().map(p=>[p.day,p.mixed_scoring?"口径不同":number(p.score,6),p.samples,p.dispatches,p.execution.attempts,p.quality.assessed,p.cooling])));
    trend.replaceChildren(fragment);
  }
  async function loadTrend(){
    if(!data)return;
    trendController?.abort();
    const controller=trendController=new AbortController();
    const taskId=$("trend-task").value, days=$("period").value;
    save({trendTask:taskId,days});
    const menu=$("trend-model");
    menu.disabled=true;
    menu.replaceChildren();
    trend.replaceChildren(line("正在读取历史快照…"));
    try{
      const report=await request("trends",{host:data.host,task:taskId,days},controller);
      if(controller!==trendController)return;
      groups=report.groups.map(g=>({...g,key:JSON.stringify([g.host,g.task,g.model,g.effort,g.channel])}));
      const priority=g=>Number(g.change.score_delta!=null)*2+Number(g.execution.attempts>0);
      groups.sort((a,b)=>priority(b)-priority(a)||b.execution.attempts-a.execution.attempts||b.change.scored_snapshots-a.change.scored_snapshots);
      if(!groups.length){trend.replaceChildren(line("此宿主和任务在所选时段内暂无记录。可切换任务或扩大时间范围。","empty-state"));return}
      choose(menu,groups.map(g=>[g.key,[taskId==="all"?task(g.task):null,g.model,g.effort==="unknown"?"档位未知":g.effort,g.channel==="unknown"?"通道未知":g.channel,g.change.scored_snapshots+" 次评分 / "+g.execution.attempts+" 次执行"].filter(Boolean).join(" · ")]));
      if(groups.some(g=>g.key===state.trendModel))menu.value=state.trendModel;
      menu.disabled=false;
      trendDetail();
    }catch{
      if(controller===trendController)error(trend,"无法读取评分变化。",loadTrend);
    }
  }
  function activate(page,background=false){
    view=page;
    if(view==="routes")scenario(0,background);
    if(view==="trends")loadTrend();
  }
  form.oninput=()=>scenario(320);
  form.onsubmit=e=>{e.preventDefault();scenario()};
  form.onreset=()=>setTimeout(()=>{form.elements.task.value="frontend_ui";scenario()},0);
  $("trend-model").onchange=trendDetail;
  $("trend-task").onchange=$("period").onchange=loadTrend;
  function update(next){
    const initial=!data, same=data?.host===next.host;
    data=next;
    const tasks=Object.keys({...next.recommendations,...next.dispatches,...next.previews});
    if(!tasks.length)tasks.push("frontend_ui","backend_refactor","scout_daemon","architecture","algorithm_state","cross_verify");
    choose($("preview-filter"),tasks.map(t=>[t,task(t)]));
    const available=new Set(next.history.filter(e=>e.host===next.host).map(e=>e.task));
    choose($("trend-task"),[["all","全部任务"],...[...available].map(t=>[t,task(t)])]);
    if(initial){
      if(tasks.includes("frontend_ui"))form.elements.task.value="frontend_ui";
      for(const [name,v] of Object.entries(state.scenario||{})){
        if(form.elements[name] && (name!=="task" || tasks.includes(v)))form.elements[name].value=v;
      }
      if(available.has(state.trendTask))$("trend-task").value=state.trendTask;
      if(state.days)$("period").value=state.days;
    }
    activate(location.hash.slice(1),same);
  }
  return {update,activate};
})();
