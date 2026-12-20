"""D5 工具知识库（Tool KB，设计 §4.2）：本地沉淀「业务可用写工具」完整语义。

三库解耦互相引用：solutions.yaml 回答「什么场景做什么」（何时用）；tools.yaml
回答「动作用什么工具做」——工具名/所属应用/平台/环境、参数怎么构造（来源/
语义/取值/校验）、前置条件、副作用、复核方法（现状缺失、本设计沉淀的核心）；
auth_list.yaml 回答「允不允许执行」（授权语义，终检）。

Phase 2 批次四范围：schema + 加载/校验/CRUD + /tools 页 + 首条迁移
（ateye 工具从现有唯一方案命令模板反解）+ solutions action.tool_id 引用
（并存过渡：有 tool_id 时 L2 从 KB 解析，无则走现状 write_entry_id 直连——
本批次不改执行行为，解析逻辑批次五落地）。
"""
import os
from datetime import datetime

import yaml

REL = os.path.join("kb", "tools.yaml")
TOOL_TYPES = ("command", "skill")
RISK_LEVELS = ("read", "write")


def load_tools(workspace):
    p = os.path.join(workspace, REL)
    if not os.path.exists(p):
        return []
    try:
        with open(p, encoding="utf-8") as f:
            return (yaml.safe_load(f) or {}).get("tools", []) or []
    except Exception:
        return []


def save_tools(workspace, tools):
    p = os.path.join(workspace, REL)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        yaml.safe_dump({"tools": tools}, f, allow_unicode=True, sort_keys=False)


def get_tool(tools, tid):
    return next((t for t in (tools or []) if t.get("id") == tid), None)


def resolve(action, tools):
    """L2 解析入口（并存过渡）：action 有 tool_id 且 KB 命中返回条目，否则 None
    （调用方走现状 write_entry_id 直连，行为不变）。"""
    tid = (action or {}).get("tool_id")
    return get_tool(tools, tid) if tid else None


def validate_tool(t, tools=None, skills=None):
    """保存前 schema 校验（设计 §9：编辑错误直接影响执行参数构造，须拒绝）。
    tools 给定时校验 id 唯一（编辑场景由调用方先剔除自身）；skills 给定
    （注册表名列表）时校验 skill 类工具防幻觉。返回错误列表，空即通过。"""
    errs = []
    if not isinstance(t, dict):
        return ["工具必须是 YAML 对象"]
    for k in ("id", "name", "type", "exec_channel"):
        if not t.get(k):
            errs.append(f"缺少必填字段 {k}")
    if t.get("type") not in TOOL_TYPES:
        errs.append(f"type 须为 {' 或 '.join(TOOL_TYPES)}")
    if t.get("risk") is not None and t.get("risk") not in RISK_LEVELS:
        errs.append(f"risk 须为 {' 或 '.join(RISK_LEVELS)}")
    if t.get("type") == "skill" and not t.get("skill"):
        errs.append("type=skill 必须提供 skill 字段（反查 skillregistry）")
    if t.get("type") == "skill" and t.get("skill") and skills is not None:
        if t["skill"] not in skills:
            errs.append(f"skill「{t['skill']}」不在本机注册表中（防幻觉校验）")
    params = t.get("params")
    if params is not None:
        if not isinstance(params, list):
            errs.append("params 须为列表")
        else:
            for i, p in enumerate(params):
                if not isinstance(p, dict) or not p.get("key"):
                    errs.append(f"params[{i}] 须为对象且含 key")
    if tools is not None and t.get("id") and get_tool(tools, t["id"]) is not None:
        errs.append(f"工具 id「{t['id']}」已存在")
    return errs


def channel_status(entry, db=None):
    """L3 授权条目状态灯（列表页展示，非终检——执行仍走 check_write 全量校验）。
    返回 (cls, label)：ok=已启用 / err=停用·过期·条目不存在 / warn=次数耗尽。"""
    if entry is None:
        return "err", "条目不存在"
    if not entry.get("enabled", False):
        return "err", "已停用"
    expiry = entry.get("expiry")
    if expiry and datetime.now().astimezone().isoformat() > str(expiry):
        return "err", "已过期"
    max_exec = entry.get("maxExecutions")
    if db is not None and max_exec is not None and db.count_exec(entry["id"]) >= max_exec:
        return "warn", "次数耗尽"
    return "ok", "已启用"


def params_table(tool):
    """详情页参数表数据：[{key, desc, source, values, validation}]（values 键转 str）。"""
    out = []
    for p in (tool.get("params") or []):
        if not isinstance(p, dict):
            continue
        vals = p.get("values")
        if isinstance(vals, dict):
            vals = {str(k): v for k, v in vals.items()}
        out.append({"key": p.get("key", ""), "desc": p.get("desc", ""),
                    "source": p.get("source", ""),
                    "values": vals or {}, "validation": p.get("validation", "")})
    return out
