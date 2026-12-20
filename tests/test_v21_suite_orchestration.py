"""V21 回归（PRD-V5 #2 Phase 2 批次四）：模式 C 退改开发套件四步编排。
覆盖：状态机推导与指令/上下文组装、done→brainstorm→design（read 后台直跑 +
on_done 回调推进）、branch 落 pending_confirm（授权前零引擎调用红线）→
授权后 branched、plan→planned 终态止步、失败回退可重试、紧急开关、执行中
阻塞、非 created 拒绝、Phase-1 列表产物兼容、页面渲染（步骤/按钮/计划就绪）。
运行：./.venv/bin/python tests/test_v21_suite_orchestration.py
"""
import asyncio
import inspect
import json
import os
import shutil
import sys
import tempfile
import time

os.environ["LOCALAGENT_MOCK"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def wait_until(fn, timeout=8):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if fn():
            return True
        time.sleep(0.1)
    return False


class FakeReq:
    def __init__(self, data):
        self._d = data

    async def json(self):
        return self._d


async def main():
    from localagent import skillregistry as sreg
    from localagent import skillrunner as srun
    from localagent import webapp
    ws = os.path.join(tempfile.mkdtemp(), "v21_ws")
    os.makedirs(os.path.join(ws, "config"))
    os.makedirs(os.path.join(ws, "reports"))
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml", "reply_policy.yaml",
              "skill_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    skill_dir = os.path.join(ws, "skills")
    for name, desc in [
            ("aone-requirement-create", "在 Aone 项目空间创建需求工作项"),
            ("change-refund-tech-brainstorm", "退改技术影响评估"),
            ("change-refund-tech-design", "退改技术方案编写"),
            ("change-refund-branch-prep", "退改开发分支准备"),
            ("change-refund-plan-writing", "退改实施计划拆分")]:
        os.makedirs(os.path.join(skill_dir, name))
        open(os.path.join(skill_dir, name, "SKILL.md"), "w").write(
            f"---\nname: {name}\ndescription: {desc}\n---\n")
    sreg.SKILL_DIR = skill_dir
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db
    cfg = app.cfg

    # ---------- 0. 状态机与指令组装 ----------
    from localagent.webapp import (_suite_next_step, _suite_instruction, _suite_ctx,
                                   _done_state, SUITE_STEPS)
    check("四步序列 brainstork/design/branch/plan",
          [k for k, *_r in SUITE_STEPS] == ["brainstorm", "design", "branch", "plan"])
    check("done → brainstorm", _suite_next_step("done")[0] == "brainstorm")
    check("brainstormed → design", _suite_next_step("brainstormed")[0] == "design")
    check("designed → branch(write)", _suite_next_step("designed")[0] == "branch"
          and _suite_next_step("designed")[2] == "write")
    check("branched → plan", _suite_next_step("branched")[0] == "plan")
    check("planned → None（计划就绪）", _suite_next_step("planned") is None)
    check("执行中不推进", _suite_next_step("brainstorming") is None
          and _suite_next_step("branching") is None)
    check("失败回退态可推进", _suite_next_step("suite_failed")[0] == "brainstorm")
    fake_req = {"title": "T", "draft_md": "D", "aone_url": "https://aone/1",
                "current_step": "done"}
    ins, base = _suite_instruction("brainstorm", fake_req)
    check("brainstorm 指令含评估与 handoff", "影响评估" in ins and "handoff" in ins.lower()
          and "T" in base)
    ins_b, _ = _suite_instruction("branch", fake_req)
    check("branch 指令声明只备分支不改业务代码", "分支" in ins_b and "不修改业务代码" in ins_b)
    ins_p, _ = _suite_instruction("plan", fake_req)
    check("plan 指令止步于计划", "计划" in ins_p and "不修改任何业务代码" in ins_p)
    ctx = _suite_ctx(fake_req, {"brainstorm": [{"type": "link", "name": "handoff",
                                                 "ref": "file:///h.md"}]})
    check("ctx 携带前序产物", "前序步骤产物" in ctx and "handoff" in ctx
          and "https://aone/1" in ctx)

    # ---------- 1. 基础设施与 fixture ----------
    w = webapp.build_app(app)
    routes = {}
    for r in w.routes:
        routes[getattr(r, "path", "")] = r

    def html_of(path, **kw):
        j = routes[path].endpoint(**kw)
        if inspect.isawaitable(j):
            j = asyncio.get_event_loop().run_until_complete(j)
        return j.body.decode()

    run_id = "run-v21-suite1"
    db.insert("runs", run_id=run_id, task_id="t", trigger_type="dingtalk",
              source="改签底座质量监控", status="success", engine="mock-qoder",
              engine_version="1.0", started_at="2026-12-21 10:00:00",
              finished_at="2026-12-21 10:02:00", report_path=None, error_msg=None,
              source_text="订单9985903660001 验价失败")
    aone_url = "https://project.aone.alibaba-inc.com/mock/req/100001"
    db.insert("dev_requests", ts="2026-12-21 10:05:00", source_run_id=run_id,
              title="[技术需求] 验价失败修复", draft_md="## 现象\n验价失败", status="created",
              aone_url=aone_url, aone_id="100001", current_step="done",
              # Phase-1 回写为列表：验证套件对列表产物的兼容
              step_artifacts_json='[{"type": "link", "name": "Aone 需求", "ref": "x"}]',
              error=None)
    rid = db.one("SELECT id FROM dev_requests WHERE source_run_id=?", run_id)["id"]

    # ---------- 2. 页面：套件编排卡（未开始） ----------
    h = html_of("/dev")
    check("套件编排卡渲染四步", "退改开发套件编排" in h and "影响评估" in h
          and "技术方案" in h and "开发分支" in h and "实施计划" in h)
    check("未开始显示第一步按钮（read 无需授权）",
          "执行下一步：影响评估" in h and f"suiteNext({rid})" in h)
    check("页脚声明止步于计划", "止步于计划就绪" in h)

    # ---------- 3. brainstorm（read 后台直跑） ----------
    SUITE = routes["/api/dev_request/{rid}/suite_next"].endpoint
    j = await SUITE(rid, FakeReq({}))
    check("brainstorm 提交成功", j.get("status") == "submitted"
          and j.get("step") == "brainstorm", str(j))
    row = db.one("SELECT * FROM dev_requests WHERE id=?", rid)
    check("current_step 置 brainstorming", row["current_step"] == "brainstorming")
    ok = wait_until(lambda: db.one(
        "SELECT current_step FROM dev_requests WHERE id=?", rid)["current_step"]
        == "brainstormed")
    check("brainstorm 完成回调推进 brainstormed", ok)
    row = db.one("SELECT * FROM dev_requests WHERE id=?", rid)
    arts = json.loads(row["step_artifacts_json"])
    check("brainstorm 产物入映射（列表被兼容重建）", isinstance(arts, dict)
          and "brainstorm" in arts)
    inv = db.one("SELECT * FROM skill_invocations WHERE request_id=? "
                 "AND skill='change-refund-tech-brainstorm'", str(rid))
    check("brainstorm 走只读档案并落观测", inv is not None
          and inv["engine"] == "qodercli-task" and inv["status"] == "success")
    check("brainstorm 无授权记录", db.one(
        "SELECT COUNT(*) c FROM auth_exec WHERE action_type='skill_task'")["c"] == 0)
    check("suite_step_done 审计", db.one(
        "SELECT 1 FROM audit_logs WHERE action='suite_step_done' "
        "AND target='brainstorm'") is not None)

    # ---------- 4. design（read，产物逐级传递） ----------
    j = await SUITE(rid, FakeReq({}))
    check("design 提交成功", j.get("step") == "design", str(j))
    ok = wait_until(lambda: db.one(
        "SELECT current_step FROM dev_requests WHERE id=?", rid)["current_step"]
        == "designed")
    check("design 完成推进 designed", ok)
    arts = json.loads(db.one("SELECT step_artifacts_json FROM dev_requests "
                             "WHERE id=?", rid)["step_artifacts_json"])
    check("产物累积（brainstorm+design）", "brainstorm" in arts and "design" in arts)

    # ---------- 5. branch（write：落 pending_confirm，授权前零引擎调用） ----------
    j = await SUITE(rid, FakeReq({}))
    check("branch 返回待授权", j.get("status") == "pending_user"
          and "写操作" in j.get("detail", ""), str(j))
    row = db.one("SELECT * FROM dev_requests WHERE id=?", rid)
    check("current_step 置 branching", row["current_step"] == "branching")
    ae = db.one("SELECT * FROM auth_exec WHERE action_type='skill_task' "
                "AND exec_result='pending_confirm'")
    check("branch 落独立授权记录", ae is not None
          and "change-refund-branch-prep" in ae["entry_id"])
    pl = json.loads(ae["payload"])
    check("授权 payload 携带 dev_step=branch", pl.get("dev_step") == "branch"
          and pl.get("skill") == "change-refund-branch-prep"
          and pl.get("request_id") == str(rid))
    check("授权 payload ctx 含前序产物", "前序步骤产物" in pl.get("ctx", ""))
    check("branch 授权前零引擎调用（红线）", db.one(
        "SELECT COUNT(*) c FROM skill_invocations WHERE "
        "skill='change-refund-branch-prep'")["c"] == 0)
    h = html_of("/dev")
    check("页面显示步骤执行中", "执行中" in h)

    # ---------- 6. 授权执行 → branched ----------
    AUTHCONF = routes["/api/auth_exec/{exec_id}/confirm"].endpoint
    j = AUTHCONF(ae["id"])
    check("授权受理", "已授权" in str(j), str(j))
    ok = wait_until(lambda: db.one(
        "SELECT current_step FROM dev_requests WHERE id=?", rid)["current_step"]
        == "branched")
    check("授权后 branched", ok)
    ae2 = db.one("SELECT * FROM auth_exec WHERE id=?", ae["id"])
    check("授权记录 executed", ae2["exec_result"] == "executed")
    inv = db.one("SELECT * FROM skill_invocations WHERE "
                 "skill='change-refund-branch-prep'")
    check("branch 走 task-write 档案", inv["engine"] == "qodercli-task-write"
          and inv["status"] == "success")
    row = db.one("SELECT * FROM dev_requests WHERE id=?", rid)
    check("branch 不改 status（仍 created）", row["status"] == "created"
          and row["aone_url"] == aone_url)
    arts = json.loads(row["step_artifacts_json"])
    check("branch 产物入映射", "branch" in arts)

    # ---------- 7. plan → planned 终态 ----------
    j = await SUITE(rid, FakeReq({}))
    check("plan 提交成功", j.get("step") == "plan", str(j))
    ok = wait_until(lambda: db.one(
        "SELECT current_step FROM dev_requests WHERE id=?", rid)["current_step"]
        == "planned")
    check("plan 完成 planned", ok)
    j = await SUITE(rid, FakeReq({}))
    check("planned 后拒绝再推进（止步于计划）", "error" in j
          and "计划就绪" in j["error"], str(j))
    h = html_of("/dev")
    check("页面显示计划就绪徽标", "计划就绪" in h and "编码实施" in h)
    check("计划就绪后无下一步按钮", "执行下一步" not in h)

    # ---------- 8. 失败回退与重试（design 步注入失败） ----------
    rid2 = db.one("SELECT id FROM dev_requests WHERE id=(SELECT MAX(id) FROM dev_requests)")["id"] + 1
    db.insert("dev_requests", ts="2026-12-21 11:00:00", source_run_id=run_id,
              title="[技术需求] 退款失败", draft_md="D2", status="created",
              aone_url="https://project.aone.alibaba-inc.com/mock/req/100002",
              aone_id="100002", current_step="brainstormed",
              step_artifacts_json='{"brainstorm": []}', error=None)
    orig_mc = srun._mock_contract
    srun._mock_contract = lambda skill, instruction, request_id: {
        "status": "failed", "skill": skill, "summary": "", "artifacts": [],
        "next_hint": "", "error": "skill 引擎超时（mock 注入）"}
    j = await SUITE(rid2, FakeReq({}))
    check("失败注入下 design 仍提交", j.get("step") == "design", str(j))
    ok = wait_until(lambda: db.one(
        "SELECT current_step FROM dev_requests WHERE id=?", rid2)["current_step"]
        == "brainstormed")
    check("design 失败回退 brainstormed", ok)
    row2 = db.one("SELECT * FROM dev_requests WHERE id=?", rid2)
    check("失败原因入库可重试", "引擎超时" in (row2["error"] or ""), str(row2["error"]))
    check("suite_step_failed 审计", db.one(
        "SELECT 1 FROM audit_logs WHERE action='suite_step_failed'") is not None)
    srun._mock_contract = orig_mc
    j = await SUITE(rid2, FakeReq({}))
    ok = wait_until(lambda: db.one(
        "SELECT current_step FROM dev_requests WHERE id=?", rid2)["current_step"]
        == "designed")
    check("重试 design 成功推进", ok)

    # ---------- 9. 紧急开关与前置校验 ----------
    rid3 = rid2 + 1
    db.insert("dev_requests", ts="2026-12-21 11:30:00", source_run_id=run_id,
              title="[技术需求] 生单失败", draft_md="D3", status="created",
              aone_url="https://project.aone.alibaba-inc.com/mock/req/100003",
              aone_id="100003", current_step="designed",
              step_artifacts_json='{}', error=None)
    cfg.agent["writes_disabled"] = True
    j = await SUITE(rid3, FakeReq({}))
    check("紧急开关拦截 branch", "error" in j and "紧急开关" in j["error"], str(j))
    row3 = db.one("SELECT * FROM dev_requests WHERE id=?", rid3)
    check("拦截后回退 designed", row3["current_step"] == "designed"
          and row3["error"])
    cfg.agent["writes_disabled"] = False
    db.insert("dev_requests", ts="2026-12-21 11:40:00", source_run_id=run_id,
              title="[技术需求] 草稿", draft_md="D4", status="draft",
              aone_url=None, aone_id=None, current_step="draft",
              step_artifacts_json=None, error=None)
    rid4 = rid3 + 1
    j = await SUITE(rid4, FakeReq({}))
    check("非 created 状态拒绝编排", "error" in j and "已创建" in j["error"], str(j))
    db.exec("UPDATE dev_requests SET current_step='designing' WHERE id=?", rid3)
    j = await SUITE(rid3, FakeReq({}))
    check("执行中阻塞再推进", "error" in j and "执行中" in j["error"], str(j))

    # ---------- 10. 观测统计 ----------
    c = db.one("SELECT COUNT(*) c FROM skill_invocations WHERE request_id=?",
               str(rid))["c"]
    check("完整链路四步各留观测行", c == 4, str(c))

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
