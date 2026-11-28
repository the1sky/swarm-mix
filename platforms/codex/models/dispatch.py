"""Resolve a Swarm Mix recommendation to a runnable Codex agent profile."""

import re


TASK_ROLES = {
    "backend_refactor": ("medium", ("std-author", "luna-worker")),
    "frontend_ui": ("medium", ("std-author", "luna-worker")),
    "scout_daemon": ("low", ("fast-scout",)),
    "monitor": ("low", ("monitor",)),
}
ROLE_FIELDS = re.compile(r'''^\s*(model|model_reasoning_effort)\s*=\s*(["'])([^"']+)\2\s*(?:#.*)?$''')
MODEL_VARIANT = re.compile(r"^(.*?) \((?:low|medium|high|xhigh|max|ultra|minimal|none)\)$")


def read_profiles(agents_dir, bundled_dir):
    role_names = dict.fromkeys(role for _, roles in TASK_ROLES.values() for role in roles)
    profiles = {}
    for role in role_names:
        local = agents_dir / f"{role}.toml"
        path = local if local.is_file() else bundled_dir / local.name
        try:
            fields = {}
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.lstrip().startswith("[") or line.split("=", 1)[0].strip() == "developer_instructions":
                    break
                field = ROLE_FIELDS.match(line)
                if field:
                    fields[field[1]] = field[3]
        except (OSError, UnicodeError):
            continue
        if fields.get("model") and fields.get("model_reasoning_effort"):
            profiles[role] = {"model": fields["model"], "effort": fields["model_reasoning_effort"]}
    return profiles


def select_dispatches(plan, catalog, profiles):
    """Use the router's order, constrained by task-compatible native roles and their own effort."""
    native_candidates = {model["id"] for model in plan["models"] if model["channel"] == "native"}
    catalog_by_id = None if catalog is None else {model["id"]: model for model in catalog}
    selections = {}
    for task, (effort, task_roles) in TASK_ROLES.items():
        route_task = "scout_daemon" if task == "monitor" else task
        route = plan["recommendations"].get(route_task, {})
        candidates = []
        for role in task_roles:
            profile = profiles.get(role)
            if not profile or profile["effort"] != effort:
                continue
            if catalog_by_id is not None:
                entry = catalog_by_id.get(profile["model"])
                if not entry or entry["hidden"] or effort not in entry["efforts"]:
                    continue
            candidates.append({"agent_type": role, **profile})

        selected = None
        basis = "unavailable"
        for choice, key in (("primary", "recommended_model"), ("fallback", "fallback_model")):
            variant = route.get(key)
            if variant not in native_candidates:
                continue
            match = MODEL_VARIANT.fullmatch(variant)
            model_id = match[1] if match else variant
            selected = next((item for item in candidates if item["model"] == model_id), None)
            if selected:
                basis = choice
                break
        if selected is None and candidates:
            selected = candidates[0]
            basis = "role_default"
        selections[task] = {
            **(selected or {}),
            "basis": basis,
            "recommended_model": route.get("recommended_model"),
            "fallback_model": route.get("fallback_model"),
            "catalog_status": "unknown" if catalog is None else "checked",
        }
    return selections
