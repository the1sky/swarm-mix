"""Score a hypothetical native dispatch against the host's current routing evidence."""

import math
import os
from pathlib import Path
import re
import sqlite3
import subprocess
from threading import Lock
from time import monotonic

import models_data
import model_router as mr
import swarm_dispatch


AUTHOR_ALIASES = {"claude": "anthropic", "gemini": "google", "codex": "openai", "gpt": "openai"}
AUTHOR_FAMILIES = {"anthropic", "deepseek", "google", "openai", "openai-oss", "other"}
FIELDS = {"host", "task", "risk", "complexity", "deadline_seconds", "max_cost_units",
          "min_context", "author_family", "scope"}
CATALOG_ERRORS = (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError)


class _ProbeCache:
    """Coalesce concurrent requests and briefly retain a host probe result."""

    def __init__(self):
        self._lock = Lock()
        self._entry = None

    def read(self, key, probe):
        with self._lock:
            if self._entry is None or self._entry[0] != key or self._entry[1] <= monotonic():
                value = probe()
                self._entry = (key, monotonic() + 15, value)
            return self._entry[2]


_PROBES = {host: _ProbeCache() for host in swarm_dispatch.HOSTS}


def _read_catalog(codex_home):
    def probe():
        try:
            return models_data.read_catalog_rows()
        except CATALOG_ERRORS:
            return None

    key = codex_home, os.environ.get("SWARM_MIX_SESSION_CATALOG")
    rows = _PROBES["codex"].read(key, probe)
    if rows is None:
        raise OSError("Codex model catalog unavailable")
    return rows


def _inputs(params):
    if set(params) - FIELDS:
        raise ValueError("包含未知模拟参数。")
    if any(not isinstance(value, str) for value in params.values()):
        raise ValueError("模拟参数必须使用字符串。")
    fields = {key: value.strip() for key, value in params.items()}
    host = fields.get("host") or "codex"
    task = fields.get("task") or "backend_refactor"
    risk = fields.get("risk") or "normal"
    family = (fields.get("author_family") or "").lower()
    family = AUTHOR_ALIASES.get(family, family)
    if host not in swarm_dispatch.HOSTS:
        raise ValueError("未知宿主。")
    scope = fields.get("scope") or "native"
    if scope not in ("native", "scoped", "text") or (scope != "native" and (host != "codex" or task == "monitor")):
        raise ValueError("此任务不支持所选权限范围。")
    if task not in mr.load_priors()["task_profiles"] and (task, host) != ("monitor", "codex"):
        raise ValueError("此宿主不支持所选任务。")
    if risk not in {"low", "normal", "high"}:
        raise ValueError("未知风险等级。")
    if family and family not in AUTHOR_FAMILIES:
        raise ValueError("未知作者模型家族。")

    values = {}
    for field, label in (("complexity", "复杂度"), ("deadline_seconds", "时限"), ("max_cost_units", "成本上限")):
        raw = fields.get(field)
        try:
            value = float(raw) if raw else None
        except ValueError:
            raise ValueError(f"{label}必须是数字。") from None
        if value is not None:
            valid = 0 <= value <= 1 if field == "complexity" else math.isfinite(value) and value > 0
            if not valid:
                bounds = "在 0 到 1 之间" if field == "complexity" else "为正且有限"
                raise ValueError(f"{label}必须{bounds}。")
        values[field] = value

    raw_min_context = fields.get("min_context") or "0"
    if not re.fullmatch(r"[0-9]{1,16}", raw_min_context) or int(raw_min_context) >= 2**53:
        raise ValueError("最小上下文必须是可精确表示的非负整数。")
    return {"host": host, "task": task, "risk": risk, "author_family": family or None,
            "min_context": int(raw_min_context), "scope": scope, **values}


def simulate(codex_home: Path, params: dict[str, str]):
    """Use production ranking and eligibility without committing a decision or trial."""
    inputs = _inputs(params)
    host, task = inputs["host"], inputs["task"]
    context = {key: inputs[key] for key in ("risk", "complexity", "deadline_seconds", "max_cost_units")}
    constraints = {"author_family": inputs["author_family"], "min_context": inputs["min_context"],
                   "context": context, "read_only": True}
    warnings = []
    if host == "codex":
        view = models_data.get_model_view(codex_home, catalog_reader=lambda: _read_catalog(codex_home),
                                          text_only=inputs["scope"]=="text", scoped_tools=inputs["scope"]=="scoped",
                                          **constraints)
        warnings.extend(view["warnings"])
        result = view["dispatches"].get(task)
        snapshot = view["previews"].get(task)
    else:
        live_agy, blocked = _PROBES[host].read(host, lambda: swarm_dispatch.native_probe(host))
        if blocked:
            warnings.append(
                "Claude Code 未登录或不可用。"
                if host == "claude" else "Antigravity 实时模型目录不可用。"
            )
        try:
            plan = mr.compute_routing_plan(host, live_agy=live_agy, **constraints)
        except (OSError, sqlite3.Error, ValueError, subprocess.SubprocessError):
            warnings.append("Swarm Mix 路由暂不可用。")
            return {"snapshot": None, "result": None, "inputs": inputs, "warnings": warnings, "evidence_synced": False}
        result, snapshot = swarm_dispatch.preflight(
            plan, task, context=context, min_context=inputs["min_context"], blocked=blocked,
            include_unavailable=True,
        )
    if result and result["basis"] == "unavailable":
        warnings.append("当前条件下没有合格的原生候选。")
    return {"snapshot": snapshot, "result": result, "inputs": inputs, "warnings": warnings, "evidence_synced": False}
