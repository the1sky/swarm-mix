"""Resolve scored models against the active Codex catalog and real role bindings."""

import re

ROLE_FIELDS = re.compile(r"""^\s*(name|model|model_reasoning_effort)\s*=\s*(["'])([^"']+)\2\s*(?:#.*)?$""")
MODEL_VARIANT = re.compile(r"^(.*?) \((low|medium|high|xhigh|max|ultra|minimal|none)\)$")
# Responsibility boundaries, not model assignments. Other agents must opt in.
DEFAULT_CAPABILITIES = {"std-author": "author", "luna-worker": "author",
                        "fast-scout": "scout", "monitor": "monitor", "deepseek-worker": "scout"}


def read_profiles(agents_dir, bundled_dir):
    profiles = {}
    for path in sorted(agents_dir.glob("*.toml")):
        try:
            fields = {}
            capability = DEFAULT_CAPABILITIES.get(path.stem)
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.lstrip().startswith(("[", "developer_instructions")):
                    break
                marker = re.fullmatch(r"# swarm-mix: (author|scout|monitor|review)", line.strip())
                if marker:
                    capability = marker[1]
                match = ROLE_FIELDS.match(line)
                if match:
                    fields[match[1]] = match[3]
        except (OSError, UnicodeError):
            continue
        if capability and all(fields.get(k) for k in ("name", "model", "model_reasoning_effort")):
            profiles[fields["name"]] = {"model": fields["model"], "effort": fields["model_reasoning_effort"],
                                       "capability": capability}
    return profiles


def task_policy(task, profile):
    if task == "monitor":
        return "monitor", "low"
    if profile.get("require_heterogeneous_family") or task == "cross_verify":
        return "review", profile.get("preferred_effort", "medium")
    if profile.get("tier") == "l3" or task == "scout_daemon":
        return "scout", "low"
    return "author", profile.get("preferred_effort", "medium")


def select_dispatches(plan, catalog, profiles, *, family=None, model=None, text_only=False, exclude=(), requested_effort=None,
                      choose=None, capture=None, scoped_tools=False):
    live = None if catalog is None else {row["id"]: row for row in catalog if not row["hidden"]}
    candidates = {(m["channel"], m["id"]): m for m in plan["models"] if m.get("available", True)}
    selections = {}
    tasks = dict(plan.get("task_profiles") or plan["recommendations"])
    if "scout_daemon" in tasks:
        tasks["monitor"] = tasks["scout_daemon"]
    for task, profile in tasks.items():
        key = "scout_daemon" if task == "monitor" else task
        role, effort = task_policy(task, profile)
        effort = requested_effort or effort
        route = plan["recommendations"].get(key, {})
        primary, fallback = route.get("recommended_model"), route.get("fallback_model")
        ranked = plan.get("rankings", {}).get(key)
        # Older router versions supply only two choices and require a matching named role.
        order = ranked if ranked is not None else [
            {"channel": "native", "id": x} for x in (primary, fallback) if x]
        result = {"basis": "unavailable", "recommended_model": primary, "fallback_model": fallback,
                  "catalog_status": "unknown" if live is None else "checked"}
        options = []
        for item in order:
            variant = item["id"]
            candidate = candidates.get((item["channel"], variant))
            if not candidate or item["channel"] != "native":
                continue
            match = MODEL_VARIANT.fullmatch(variant)
            name = match[1] if match else variant
            if ranked is not None and match and match[2] != effort:
                continue
            vendor = candidate.get("vendor")
            if (family and vendor != family) or (model and name != model) or name in exclude:
                continue
            if role == "review" and (not vendor or vendor == "other" or
                    vendor.removesuffix("-oss") == plan.get("author_family_assumed", "openai").removesuffix("-oss")):
                continue
            if name.startswith("swarm/") and (role == "monitor" or not (text_only or scoped_tools)):
                continue
            if role in ("scout", "monitor") and candidate.get("tier") == "l1" and not model:
                continue
            if live is not None and (name not in live or effort not in live[name]["efforts"]):
                continue
            agent = next((r for r, p in profiles.items()
                          if p.get("capability", DEFAULT_CAPABILITIES.get(r)) == role
                          and p["model"] == name and p["effort"] == effort), None)
            if not agent:
                if ranked is None or live is None or role == "monitor":
                    continue
                agent = "worker" if role == "author" else "explorer"
            if any(o["model"] == name for o in options):
                continue
            options.append({"agent_type": agent, "model": name, "effort": effort,
                            "scope_required": bool(scoped_tools and name.startswith("swarm/")),
                            "basis": "primary" if variant == primary else "fallback" if variant == fallback else "ranked",
                            "channel": "native", "transport": "agy-cli" if name.startswith("swarm/") else "provider",
                            "evidence": item, "override": agent in ("worker", "explorer")})
        if options:
            index = 0
            if choose and not model and live is not None and role != "monitor":
                index, result["exploration"] = choose(task, options)
            result.update(options[index])
            if result.get("exploration", {}).get("trial"):
                result["basis"] = "trial"
            result["alternatives"] = [o["model"] for i,o in enumerate(options) if i != index][:3]
        if capture is not None:
            capture[task] = [o["evidence"] for o in options]
        selections[task] = result
    return selections
