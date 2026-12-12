"""Decision-time facts only. Never persist messages, task bodies, auth or tool output."""
import json
import os
import re
import time
from model_router import evidence_db, PAREN_EFFORT_RE, trial_identity, adjustments, load_priors, channel_host


def snapshot(plan, task, selected, eligible, *, external=False, catalog=None, family=None,
             model=None, text_only=False, scoped_tools=False, exclude=(), effort=None, min_context=0, context=None, retry_of=None,
             channel_filter=None, exclusions=None):
    key = "scout_daemon" if task == "monitor" else task
    profile = plan["task_profiles"][key]
    context = context or {}
    ranks = plan["rankings"].get(key, [])
    scores = {(s["channel"],s["id"]): s for s in ranks}
    ids = {s["id"]: i+1 for i,s in enumerate(eligible)}
    live = {m["id"]:m for m in catalog or []}
    rows = []
    for m in plan["models"]:
        mid, channel = m["id"],m["channel"]
        slug = PAREN_EFFORT_RE.sub("",mid)
        score = scores.get((channel,mid))
        why = list((exclusions or {}).get(mid,[]))
        if not m["available"]:
            why.append("通道冷却" if m.get("unavailable_reason") else "额度耗尽")
        if min_context > m["context_window"]:
            why.append("上下文不足")
        if context.get("max_cost_units") is not None and m["cost_units"] > context["max_cost_units"]:
            why.append("超出成本上限")
        if channel_filter != "auto" and channel != (channel_filter or ("agy-cli" if external else "native")):
            why.append("非本次执行通道")
        if effort and m["effort"] != effort:
            why.append("档位不符")
        if family and m["vendor"] != family:
            why.append("指定其他家族")
        if model and model != slug:
            why.append("指定其他模型")
        if slug in exclude:
            why.append("手动排除")
        if not external and channel == "native" and plan.get("host","codex")=="codex":
            if not model and task in ("scout_daemon", "monitor") and m["tier"] == "l1":
                why.append("检索与巡检仅使用 L2 / L3")
            if slug.startswith("swarm/") and (not (text_only or scoped_tools) or task=="monitor"):
                why.append("需要独立文本或指定工具范围，不能承担巡检")
            if catalog is not None:
                if slug not in live or live[slug]["hidden"]:
                    why.append("目录缺失或隐藏")
                elif m["effort"] not in live[slug]["efforts"]:
                    why.append("目录不支持档位")
        if profile.get("require_heterogeneous_family") and (m["vendor"]=="other" or
                m["vendor"].removesuffix("-oss")==plan["author_family_assumed"].removesuffix("-oss")):
            why.append("无法确认跨家族")
        fit = sum(m["scores"].get(k,0)*v for k,v in profile["weights"].items())
        if fit < context.get("min_fit",0):
            why.append("能力低于下限")
        if not score and not why:
            why.append("近期执行失败冷却")
        if mid not in ids and not why:
            why.append("缺少匹配角色或职责限制")
        row = {k:m.get(k) for k in ("id","channel","execution_channel","identity","effort","scores","tier","vendor","quota_pct",
                                    "context_window","cost_units","prior_source","is_new","superseded_by")}
        row.update(rank=ids.get(mid), reasons=[] if mid in ids else why, fit=fit)
        if score:
            row.update({k:v for k,v in score.items() if k!="policy"})
        rows.append(row)
    rows.sort(key=lambda r:(r["rank"] or 100000, -r.get("score",-1)))
    choice = selected.get("evidence") or {}
    return {"task":task, "host":plan.get("host","codex"), "channel":choice.get("channel"), "score_version":"six-v1",
            "retry_of":retry_of, "scoped_tools":bool(scoped_tools), "text_only":bool(text_only),
            "policy":choice.get("policy") or (ranks[0]["policy"] if ranks else plan.get("policies",{}).get(key)),
            "skills":profile["weights"], "rows":rows, "selected":choice.get("id"),
            "recommended":plan["recommendations"].get(key,{}).get("recommended_model"),
            "trial":selected.get("exploration") or {}, "external":external,
            "basis":"unavailable" if not choice else "pinned" if model else "trial" if (selected.get("exploration") or {}).get("trial")
                    else "constrained" if family or (eligible and ranks and eligible[0]["id"] != ranks[0]["id"])
                    else "ranked"}


def persist(decision, session, snap, *, allow_replay=True):
    if not re.fullmatch(r"[\w.:-]{1,96}",decision):
        raise ValueError("Invalid dispatch ID")
    session = session or (os.getenv("CODEX_THREAD_ID") if snap["host"]=="codex" else None)
    if not re.fullmatch(r"[\w.:-]{1,96}", session or ""):
        session = None
    selected = next(r for r in snap["rows"] if r["id"] == snap["selected"] and r["rank"])
    now = time.time()
    with evidence_db() as db:
        db.execute("BEGIN IMMEDIATE")
        old = db.execute("SELECT * FROM decisions WHERE id=?", (decision,)).fetchone()
        if old:
            if (not allow_replay or old["task"] != snap["task"] or old["model"] != selected["id"]
                    or old["session"] != session or json.loads(old["snapshot"]).get("host","codex")!=snap["host"]):
                raise ValueError("Dispatch ID is already in use")
            return json.loads(old["snapshot"])
        counts = {}
        for name, effort, n in db.execute("SELECT model,effort,count(*) FROM decisions WHERE task=? AND trial=1 AND coalesce(json_extract(snapshot,'$.host'),'codex')=? GROUP BY model,effort",(snap["task"],snap["host"])):
            k = trial_identity(name), effort
            counts[k] = counts.get(k,0) + n
        for row in snap["rows"]:
            row["prior_trials"] = counts.get((trial_identity(row["id"]),row["effort"]),0)
        db.execute("INSERT INTO decisions VALUES (?,?,?,?,?,?,?,?)",
                   (decision,session,now,snap["task"],selected["id"],selected["effort"],
                    int(bool(snap["trial"].get("trial"))),json.dumps(snap,ensure_ascii=False)))
    return snap


def history():
    from feedback import summaries
    with evidence_db() as db:
        entries = {row["id"]:{**dict(row),"attempts":[]} for row in db.execute(
            "SELECT id,session,created,task,model,effort,trial,coalesce(json_extract(snapshot,'$.host'),'codex') AS host FROM decisions ORDER BY created DESC")}
        runs = [dict(r) for r in db.execute("""SELECT r.run_id,r.task,r.actual,r.effort,r.channel,r.status,
            r.finished,r.elapsed,r.planned,r.retry_of,r.cost,r.verdict,r.confirmed,a.decision,a.session,a.tokens,t.summary
            FROM runs r LEFT JOIN attempts a ON a.run_id=r.run_id LEFT JOIN tool_steps t ON t.run_id=r.run_id
            ORDER BY r.finished""")]
        reports = summaries(db)
        for run in runs:
            run["steps"] = json.loads(run.pop("summary") or "[]")
            if run["run_id"] in reports:
                run["feedback"] = reports[run["run_id"]]
        ids = {r["run_id"]:r for r in runs}
        now = time.time()
        cfg = load_priors()
        peers = {}
        for r in runs:
            if r["status"]!="cancelled" and r["finished"] >= now-180*86400:
                peers.setdefault((r["task"],r["actual"],r["effort"],r["channel"]),[]).append(r)
        for r in runs:
            key = r["decision"]
            if (key not in entries or not key or entries[key]["task"] != r["task"]
                    or entries[key]["host"] != channel_host(r["channel"])):
                key = "legacy/" + r["run_id"]
                entries[key] = {"id":key,"created":r["finished"],"task":r["task"],"session":r["session"],
                                "legacy":True,"host":channel_host(r["channel"]),"model":r["actual"],"attempts":[]}
            r["group"] = key
            item = entries[key]
            item["session"] = item["session"] or r["session"]
            item["attempts"].append(r)
            if not item.get("legacy") and r["status"]!="cancelled" and r["finished"]>=now-180*86400:
                group = peers[(r["task"],r["actual"],r["effort"],r["channel"])]
                settings = {**cfg.get("bayesian_config",{}), **cfg.get("task_profiles",{}).get(r["task"],{}).get("feedback",{})}
                without = adjustments([p for p in group if p is not r],settings,now)
                current = adjustments(group,settings,now)
                r["effect"] = {k:round(current[k]-without[k],6) for k in ("quality","reliability","latency","cost")}
        for r in runs:
            if r["retry_of"] in ids:
                prev = ids[r["retry_of"]]
                r["previous"] = prev["group"]
                prev.setdefault("retries",[]).append(r["group"])
        return sorted(entries.values(),key=lambda x:x["created"],reverse=True)


def read_snapshot(key):
    with evidence_db() as db:
        row = db.execute("SELECT snapshot FROM decisions WHERE id=?", (key,)).fetchone()
        return json.loads(row["snapshot"]) if row else None
