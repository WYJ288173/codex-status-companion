"""V25 回归（统一消息中枢 Phase 2 批次四）：D5 工具知识库基建。
覆盖：toolkb 模块（load/save/validate/channel_status/params_table/resolve）、
首条迁移（ateye 工具与 auth_list 命令模板/白名单对齐、solutions action.tool_id
引用并存过渡、build_execution_plan 行为不变）、/tools 页渲染（列表/状态灯/参数表/
语义字段/导航入口）、/api/tools CRUD（schema 校验含 skill 防幻觉、审计落库）、
/skills 页「已入工具库」标记。
运行：./.venv/bin/python tests/test_v25_toolkb.py
"""
import asyncio
import os
import shutil
import sys

os.environ["LOCALAGENT_MOCK"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


class FakeReq:
    def __init__(self, data):
        self._d = data

    async def json(self):
        return self._d


async def main():
    from localagent import toolkb
    ws = os.path.join(REPO, "tmp", "v25_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml",
              "skill_policy.yaml", "reply_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    # 首条迁移产物（ateye 工具）随配置一起复制进测试 ws
    shutil.copy(os.path.join(REPO, "workspace", "kb", "tools.yaml"),
                os.path.join(ws, "kb") if os.path.isdir(os.path.join(ws, "kb"))
                else (os.makedirs(os.path.join(ws, "kb"), exist_ok=True)
                      or os.path.join(ws, "kb", "tools.yaml")))
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db

    # ---------- 0. 首条迁移：KB 与 auth_list / solutions 三库对齐 ----------
    tools = toolkb.load_tools(ws)
    check("首条工具入库", len(tools) == 1 and tools[0]["id"] == "trp-ateye-modify-substatus",
          str([t.get("id") for t in tools]))
    t0 = tools[0]
    import yaml as _y
    entries = (_y.safe_load(open(os.path.join(ws, "config", "auth_list.yaml"))) or {})["entries"]
    ateye = next(e for e in entries if e["id"] == "ateye-write-modify-substatus")
    cmd = ateye["constraints"]["command"]
    check("KB invoker 与命令模板对齐", t0["invoker"] in cmd
          and "--invoker" in cmd, cmd)
    check("KB node_group/unit 与命令模板对齐", t0["node_group"] in cmd
          and t0["unit"] in cmd)
    wl = ateye["constraints"]["paramsWhitelist"]
    check("KB params 覆盖授权白名单键", set(wl) == {p["key"] for p in t0["params"]},
          f"{set(wl)} vs { {p['key'] for p in t0['params']} }")
    check("KB params 校验与白名单一致",
          {p["key"]: p["validation"] for p in t0["params"]} == wl)
    sols = (_y.safe_load(open(os.path.join(ws, "config", "solutions.yaml"))) or {})["solutions"]
    act = next(a for a in sols[0]["actions"] if a["type"] == "ateye_write")
    check("方案 action 含 tool_id 引用", act.get("tool_id") == "trp-ateye-modify-substatus")
    check("tool_id 命中 KB（resolve）",
          toolkb.resolve(act, tools)["id"] == "trp-ateye-modify-substatus")
    check("无 tool_id 走 write_entry_id 直连（resolve None）",
          toolkb.resolve({"write_entry_id": "x"}, tools) is None)

    from localagent import solutions as solmod
    plan = solmod.build_execution_plan(sols[0], [{"feature": act["feature"],
                                                  "params": {"modifyId": "9985903660001"}}])
    check("并存过渡：执行计划行为不变（直连 write_entry_id）",
          plan[0]["entry_id"] == "ateye-write-modify-substatus"
          and plan[0]["params"]["subStatus"] == "61"
          and plan[0]["missing"] == [], str(plan))

    # ---------- 1. 模块单元 ----------
    check("load 空 ws 返回空", toolkb.load_tools(os.path.join(ws, "empty")) == [])
    toolkb.save_tools(ws, tools)
    check("save/load 往返", toolkb.load_tools(ws)[0]["id"] == "trp-ateye-modify-substatus")
    check("get_tool 命中/未命中", toolkb.get_tool(tools, "trp-ateye-modify-substatus") is not None
          and toolkb.get_tool(tools, "nope") is None)
    errs = toolkb.validate_tool({"name": "x"}, tools=None)
    check("validate 必填缺失", any("id" in e for e in errs) and any("type" in e for e in errs), str(errs))
    errs = toolkb.validate_tool({"id": "a", "name": "x", "type": "http",
                                 "exec_channel": "c"}, tools=None)
    check("validate type 非法", any("type" in e for e in errs), str(errs))
    errs = toolkb.validate_tool({"id": "a", "name": "x", "type": "command",
                                 "exec_channel": "c", "risk": "high"}, tools=None)
    check("validate risk 非法", any("risk" in e for e in errs), str(errs))
    errs = toolkb.validate_tool({"id": "a", "name": "x", "type": "skill",
                                 "exec_channel": "c"}, tools=None)
    check("validate skill 缺 skill 字段", any("skill" in e for e in errs), str(errs))
    errs = toolkb.validate_tool({"id": "a", "name": "x", "type": "skill",
                                 "exec_channel": "c", "skill": "ghost"}, skills=["real-one"])
    check("validate skill 防幻觉", any("ghost" in e for e in errs), str(errs))
    errs = toolkb.validate_tool({"id": "a", "name": "x", "type": "command",
                                 "exec_channel": "c", "params": [{"desc": "无key"}]}, tools=None)
    check("validate params 缺 key", any("params[0]" in e for e in errs), str(errs))
    errs = toolkb.validate_tool({"id": "trp-ateye-modify-substatus", "name": "x",
                                 "type": "command", "exec_channel": "c"}, tools=tools)
    check("validate id 重复", any("已存在" in e for e in errs), str(errs))
    ok_tool = {"id": "a", "name": "x", "type": "skill", "exec_channel": "c",
               "skill": "real-one", "params": [{"key": "k", "desc": "d"}]}
    check("validate 合法通过", toolkb.validate_tool(ok_tool, tools=[], skills=["real-one"]) == [])

    check("channel 状态：条目不存在",
          toolkb.channel_status(None) == ("err", "条目不存在"))
    check("channel 状态：已停用",
          toolkb.channel_status({"id": "e", "enabled": False}) == ("err", "已停用"))
    check("channel 状态：已过期",
          toolkb.channel_status({"id": "e", "enabled": True,
                                 "expiry": "2020-01-01T00:00:00+08:00"}) == ("err", "已过期"))
    check("channel 状态：已启用",
          toolkb.channel_status(ateye, db) == ("ok", "已启用"))
    pt = toolkb.params_table(t0)
    check("params_table values 键转 str",
          pt[1]["values"] == {"61": "与 orderStatus=改签成功、payStatus=转交易成功 对齐的订正态"}
          and pt[1]["validation"] == "^[0-9A-Za-z_]{1,32}$", str(pt[1]))

    # ---------- 2. /tools 页渲染 ----------
    from localagent import webapp
    from localagent import skillregistry as skreg
    w = webapp.build_app(app)
    routes = {getattr(rt, "path", ""): rt for rt in w.routes}
    h = routes["/tools"].endpoint().body.decode()
    check("主导航含工具库入口", "工具库" in h and 'href="/tools"' in h)
    check("工具列表渲染", "trp-ateye-modify-substatus" in h and "修改改签单 subStatus" in h
          and "命令行" in h)
    check("授权通道状态灯", "ateye-write-modify-substatus" in h and "已启用" in h)
    check("参数语义渲染", "改签单号" in h and "消息实体" in h and "业务子状态码" in h)
    check("前置/副作用/复核渲染", "先取证核对" in h and "影响卖家出票流转" in h
          and "复核查询" in h)
    check("invoker/nodeGroup 渲染", "修改改签单subStatus" in h and "trphost_spe" in h)
    check("取值约束渲染", "61" in h and "orderStatus=改签成功" in h)

    # ---------- 3. /api/tools CRUD ----------
    from localagent.db import now
    real_skill = {"name": "aone-requirement-create", "description": "创建 Aone 需求工作项",
                  "dir": "aone-requirement-create", "path": "/tmp/x"}
    _orig_scan = skreg.scan
    skreg.scan = lambda *a, **k: [real_skill]
    try:
        sk_yaml = """
id: aone-requirement-create-task
name: 创建 Aone 需求工作项
type: skill
skill: aone-requirement-create
app: aone
platform: coop-mcp
env: prod
risk: write
exec_channel: skill-task-aone
params:
- key: space
  desc: Aone 项目空间名
  source: agent.yaml dev.aone_space（默认）或用户单次指定
"""
        j = await routes["/api/tools/add"].endpoint(FakeReq({"yaml": sk_yaml}))
        check("新增 skill 类工具入库", j.get("ok") is True, str(j))
        tools2 = toolkb.load_tools(ws)
        check("入库后共两条", len(tools2) == 2
              and toolkb.get_tool(tools2, "aone-requirement-create-task") is not None)
        row = db.one("SELECT * FROM audit_logs WHERE action='tool_added' ORDER BY log_id DESC")
        check("新增审计落库", row is not None and "aone-requirement-create-task" in (row["target"] or ""),
              str(row and row["target"]))
        j = await routes["/api/tools/add"].endpoint(FakeReq({"yaml": sk_yaml}))
        check("重复 id 拒绝", "已存在" in (j.get("error") or ""), str(j))
        j = await routes["/api/tools/add"].endpoint(FakeReq({"yaml": "id: x\nname: 幻觉工具\ntype: skill\nskill: no-such-skill\nexec_channel: c"}))
        check("skill 防幻觉拒绝", "防幻觉" in (j.get("error") or ""), str(j))
        j = await routes["/api/tools/add"].endpoint(FakeReq({"yaml": "id: bad\nname: 缺通道"}))
        check("缺必填拒绝", "exec_channel" in (j.get("error") or ""), str(j))
        h = routes["/tools"].endpoint().body.decode()
        check("skill 类工具渲染与注册表反查", "aone-requirement-create-task" in h
              and "Skill" in h and "注册表命中" in h and "触发场景" in h)
        h = routes["/skills"].endpoint().body.decode()
        check("/skills 页已入工具库标记", "已入工具库" in h, "mark missing")
        edit_yaml = sk_yaml.replace("env: prod", "env: prod2")
        j = await routes["/api/tools/edit/{tid}"].endpoint(
            "aone-requirement-create-task", FakeReq({"yaml": edit_yaml}))
        check("编辑工具保存", j.get("ok") is True, str(j))
        check("编辑生效 + updated_at 刷新",
              toolkb.get_tool(toolkb.load_tools(ws), "aone-requirement-create-task")["env"] == "prod2")
        row = db.one("SELECT * FROM audit_logs WHERE action='tool_edited' ORDER BY log_id DESC")
        check("编辑审计落库", row is not None
              and "aone-requirement-create-task" in (row["target"] or ""))
        j = await routes["/api/tools/edit/{tid}"].endpoint("ghost-id", FakeReq({"yaml": edit_yaml}))
        check("编辑不存在工具拒绝", "不存在" in (j.get("error") or ""), str(j))
        j = routes["/api/tools/delete/{tid}"].endpoint("aone-requirement-create-task")
        check("删除工具", j.get("ok") is True, str(j))
        check("删除后回一条", len(toolkb.load_tools(ws)) == 1)
        row = db.one("SELECT * FROM audit_logs WHERE action='tool_deleted' ORDER BY log_id DESC")
        check("删除审计落库", row is not None
              and "aone-requirement-create-task" in (row["target"] or ""))
        j = routes["/api/tools/delete/{tid}"].endpoint("ghost-id")
        check("删除不存在拒绝", "不存在" in (j.get("error") or ""))
    finally:
        skreg.scan = _orig_scan

    # ---------- 4. 三旧端点零回归 ----------
    h = routes["/solutions"].endpoint().body.decode()
    check("方案库照常渲染且含 tool_id 引用", "TRP_INTER_MODIFY_STATUS_ADUIT" in h
          and "trp-ateye-modify-substatus" in h)
    h = routes["/authlist"].endpoint().body.decode()
    check("授权清单照常渲染", "ateye" in h and "改签单subStatus订正" in h
          and "trp Ateye" in h)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
