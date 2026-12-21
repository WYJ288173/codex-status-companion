"""V20 回归（PRD-V5 #2 Phase 1 批次三）：开发集成模式 B——登记为 Aone 需求。
覆盖：草稿生成（零外部写）、确认→write 门禁 pending_confirm（授权前不发起
引擎调用红线）、防幻觉拒绝、read 直跑、授权后 mock 执行回写 aone 链接闭环、
失败重试、紧急开关。
运行：./.venv/bin/python tests/test_v20_dev_requests.py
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
    ws = os.path.join(tempfile.mkdtemp(), "v20_ws")
    os.makedirs(os.path.join(ws, "config"))
    os.makedirs(os.path.join(ws, "reports"))
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml", "reply_policy.yaml",
              "skill_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    # 独立 skill 目录 fixture（不依赖真实 ~/.qoder/skills，测试可复现）
    skill_dir = os.path.join(ws, "skills")
    os.makedirs(os.path.join(skill_dir, "aone-requirement-create"))
    open(os.path.join(skill_dir, "aone-requirement-create", "SKILL.md"), "w").write(
        "---\nname: aone-requirement-create\ndescription: 在 Aone 项目空间创建需求工作项\n---\n")
    os.makedirs(os.path.join(skill_dir, "change-refund-knowledge-query"))
    open(os.path.join(skill_dir, "change-refund-knowledge-query", "SKILL.md"), "w").write(
        "---\nname: change-refund-knowledge-query\ndescription: 改签退票业务规则与实现线索检索\n---\n")
    sreg.SKILL_DIR = skill_dir
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db
    cfg = app.cfg

    # ---------- 0. 配置与基础设施 ----------
    names = [e.get("name") for e in cfg.engines.get("list", [])]
    check("引擎档案含只读 task 档", "qodercli-task" in names)
    check("引擎档案含写 task 档", "qodercli-task-write" in names)
    check("task 只读档用 default 权限（非交互等价只读沙箱）",
          cfg.engine_cmd("qodercli-task")[-1] == "default")
    check("task 写档用 auto 权限", cfg.engine_cmd("qodercli-task-write")[-1] == "auto")
    dvc = cfg.agent.get("dev", {})
    check("Q1 默认空间与指派配置", dvc.get("aone_space") == "交通-退改需求履约空间"
          and dvc.get("aone_assignee") == "华扬")

    # ---------- 1. 分析 run fixture（含报告 JSON 侧车） ----------
    run_id = "run-v20-dev1"
    rep_rel = "reports/2026-12-20/run-v20-dev1.md"
    os.makedirs(os.path.join(ws, "reports", "2026-12-20"), exist_ok=True)
    open(os.path.join(ws, rep_rel), "w").write("# mock report")
    rep_json = {"run_id": run_id, "normal": False, "summary": "订单 9985903660001 验价失败",
                "conclusion": "【域内问题】ServiceProxy.java:2422 失败分支裸 return，行业错误码丢失导致 NPE",
                "evidence": [{"action": "flyeye-log-query 查 trace", "finding": "NPE at CreatePnrAdapterServiceImpl",
                              "source_type": "log", "source_ref": "trace-123", "strength": "A"}],
                "anomalies": [{"severity": "P2", "summary": "验价 NPE 5 次"}],
                "suggestions": [{"app": "change-flight-tp", "feature": "验价失败分支错误码透传",
                                 "action_type": "tech_requirement",
                                 "action": "修复失败分支裸 return，透传行业错误码"}],
                "skills_used": ["flyeye-log-query"]}
    open(os.path.join(ws, rep_rel[:-3] + ".json"), "w").write(json.dumps(rep_json, ensure_ascii=False))
    # /alerts 默认窗口为最近 2 小时：fixture 时间相对 now 生成，避免随日期推移失效
    from datetime import datetime as _dt, timedelta as _td
    from localagent.dingtalk import CST as _CST
    _t = _dt.now(_CST) - _td(minutes=3)
    db.insert("runs", run_id=run_id, task_id="dingtalk-read-monitor-msg",
              trigger_type="dingtalk", source="改签底座质量监控", status="success",
              engine="mock-qoder", engine_version="1.0",
              started_at=_t.strftime("%Y-%m-%d %H:%M:%S"),
              finished_at=(_t + _td(minutes=2)).strftime("%Y-%m-%d %H:%M:%S"),
              report_path=rep_rel, error_msg=None,
              source_text="订单9985903660001 验价失败报警")
    db.insert("alerts", alert_id="al-v20-1", run_id=run_id, source_group="改签底座质量监控",
              severity="P2", summary="订单 9985903660001 验价失败", detail="",
              status="pending", created_at=_t.strftime("%Y-%m-%d %H:%M:%S"),
              acked_at=None, ignore_until=None, reopen_at=None)

    # ---------- 2. prompt 与契约提取 ----------
    prompt = srun.compose_task_prompt("aone-requirement-create", "在 Aone 创建需求工作项",
                                      "创建需求到空间 X", "上下文：验价失败")
    check("任务 prompt 含 skill 与指令", "aone-requirement-create" in prompt and "创建需求到空间 X" in prompt)
    check("任务 prompt 含上下文与输出契约", "上下文：验价失败" in prompt
          and '"status"' in prompt and "artifacts" in prompt and "严格只输出一个 JSON" in prompt)
    raw = ('前置说明\n{"normal": true, "conclusion": "无关分析JSON"}\n'
           '{"status": "success", "skill": "aone-requirement-create", "summary": "已创建", '
           '"artifacts": [{"type": "link", "name": "Aone 需求", '
           '"ref": "https://project.aone.alibaba-inc.com/x/requirement/123456"}], '
           '"next_hint": "", "error": ""}')
    c = srun.extract_contract(raw)
    check("契约提取区分于分析 JSON", c and c["skill"] == "aone-requirement-create", str(c))
    check("aone_id 从链接提取", srun.aone_id_of(c) == "123456")
    check("无契约时返回 None", srun.extract_contract('{"normal": true}') is None)

    # ---------- 3. 报警中心入口 ----------
    from localagent import webapp
    w = webapp.build_app(app)
    routes = {}
    for r in w.routes:
        routes[getattr(r, "path", "")] = r

    def html_of(path, **kw):
        j = routes[path].endpoint(**kw)
        if inspect.isawaitable(j):
            j = asyncio.get_event_loop().run_until_complete(j)
        return j.body.decode()
    h = html_of("/alerts")
    check("报警中心含登记为需求按钮", "登记为需求" in h and f"devReq('{run_id}')" in h)
    check("未登记前无闭环标记", "需求已登记" not in h)

    # ---------- 3b. V28 意图闸：通知类/无问题 run 拒绝登记 ----------
    def _mk_run(rid, rep_extra, report=None):
        rel = f"reports/2026-12-20/{rid}.md"
        open(os.path.join(ws, rel), "w").write("# t")
        if report is not None:
            open(os.path.join(ws, rel[:-3] + ".json"), "w").write(
                json.dumps(report, ensure_ascii=False))
        db.insert("runs", run_id=rid, task_id="t", trigger_type="dingtalk",
                  source="改签底座质量监控", status="success", engine="mock-qoder",
                  engine_version="1.0", started_at=_t.strftime("%Y-%m-%d %H:%M:%S"),
                  finished_at=_t.strftime("%Y-%m-%d %H:%M:%S"), report_path=rel,
                  error_msg=None, source_text="通知类消息")
        db.insert("alerts", alert_id=f"al-{rid}", run_id=rid,
                  source_group="改签底座质量监控", severity="P3", summary="通知", detail="",
                  status="pending", created_at=_t.strftime("%Y-%m-%d %H:%M:%S"),
                  acked_at=None, ignore_until=None, reopen_at=None)

    _mk_run("run-v20-normal", None,
            {"normal": True, "summary": "正常通知", "conclusion": "无问题",
             "suggestions": []})
    j = await routes["/api/dev_request/create"].endpoint(
        FakeReq({"run_id": "run-v20-normal"}))
    check("normal=True 通知类 run 拒绝登记", "不满足登记技术需求条件" in (j.get("error") or ""), str(j))
    _mk_run("run-v20-notify", None,
            {"normal": False, "summary": "外部域通知", "conclusion": "外部域问题",
             "suggestions": [{"app": "外部系统", "feature": "x",
                              "action_type": "manual_follow", "action": "人工跟进"}]})
    j = await routes["/api/dev_request/create"].endpoint(
        FakeReq({"run_id": "run-v20-notify"}))
    check("无 tech_requirement 建议的 run 拒绝登记", "不含本域技术需求" in (j.get("error") or ""), str(j))
    check("被拒 run 零草稿落库", db.one(
        "SELECT COUNT(*) c FROM dev_requests WHERE source_run_id IN "
        "('run-v20-normal','run-v20-notify')")["c"] == 0)
    h = html_of("/alerts")
    check("报警中心通知类 run 不渲染登记按钮（占位符）",
          "仅判定有问题且建议含本域技术需求的 run 可登记" in h)

    # ---------- 4. 草稿生成（零外部写红线） ----------
    j = await routes["/api/dev_request/create"].endpoint(FakeReq({"run_id": run_id}))
    check("草稿创建返回 id 与标题", j.get("id") == 1 and "技术需求" in j.get("title", ""), str(j))
    row = db.one("SELECT * FROM dev_requests WHERE id=1")
    check("草稿状态 draft", row["status"] == "draft")
    check("草稿含现象/根因/证据三段", "## 现象" in row["draft_md"]
          and "## 根因" in row["draft_md"] and "## 证据" in row["draft_md"])
    check("草稿引用分析结论与证据", "ServiceProxy" in row["draft_md"]
          and "flyeye-log-query" in row["draft_md"])
    check("草稿生成零引擎调用零授权记录",
          db.one("SELECT COUNT(*) c FROM skill_invocations")["c"] == 0
          and db.one("SELECT COUNT(*) c FROM auth_exec WHERE action_type='skill_task'")["c"] == 0)
    j2 = await routes["/api/dev_request/create"].endpoint(FakeReq({"run_id": run_id}))
    check("重复登记被拦截", "error" in j2, str(j2))
    j3 = await routes["/api/dev_request/create"].endpoint(FakeReq({"run_id": "run-none"}))
    check("不存在的 run 报错", "error" in j3, str(j3))

    h = html_of("/dev")
    check("开发需求页渲染草稿", "草稿待编辑" in h and "dt_1" in h and "dm_1" in h)
    check("草稿可改空间与指派（Q1 单次可改）", "ds_1" in h and "da_1" in h
          and "交通-退改需求履约空间" in h and "华扬" in h)
    check("确认按钮与写门禁提示", "确认并创建 Aone 需求" in h and "仍需在授权清单二次确认" in h)
    check("skill 观测表存在", "skill 调用观测" in h)

    # ---------- 5. 确认草稿 → write 门禁（授权前不发起引擎调用） ----------
    CONFIRM = routes["/api/dev_request/{rid}/confirm"].endpoint
    j = await CONFIRM(1, FakeReq(
        {"title": "[技术需求] 验价失败修复", "draft_md": row["draft_md"],
         "space": "交通-退改需求履约空间", "assignee": "华扬"}))
    check("确认返回待授权", j.get("status") == "pending_user", str(j))
    row = db.one("SELECT * FROM dev_requests WHERE id=1")
    check("需求状态置 confirmed/awaiting_auth", row["status"] == "confirmed"
          and row["current_step"] == "awaiting_auth")
    ae = db.one("SELECT * FROM auth_exec WHERE action_type='skill_task' "
                "AND exec_result='pending_confirm'")
    check("落 pending_confirm 授权记录", ae is not None and "aone-requirement-create" in ae["entry_id"])
    pl = json.loads(ae["payload"])
    check("授权 payload 契约完整", pl.get("step_type") == "skill_task"
          and pl.get("skill") == "aone-requirement-create"
          and "交通-退改需求履约空间" in pl.get("instruction", "")
          and pl.get("request_id") == "1")
    check("授权前零引擎调用（红线）",
          db.one("SELECT COUNT(*) c FROM skill_invocations")["c"] == 0)
    check("critical 提醒已发送",
          db.one("SELECT 1 FROM audit_logs WHERE action='critical_notice'") is not None)

    # ---------- 6. 防幻觉与紧急开关 ----------
    out = srun.submit_task(cfg, db, app.notifier, "no-such-skill", "x", "y", "999")
    check("未注册 skill 拒绝调用", out["status"] == "denied", str(out))
    cfg.agent["writes_disabled"] = True
    out = srun.submit_task(cfg, db, app.notifier, "aone-requirement-create", "x", "y", "998")
    check("紧急开关拦截 write 任务", out["status"] == "denied", str(out))
    cfg.agent["writes_disabled"] = False

    # ---------- 7. read 风险直跑（无需授权） ----------
    out = srun.submit_task(cfg, db, app.notifier, "change-refund-knowledge-query",
                           "检索验价失败规则", "上下文", "997")
    check("read 任务直接提交", out["status"] == "submitted", str(out))
    ok = wait_until(lambda: db.one(
        "SELECT 1 FROM skill_invocations WHERE request_id='997' "
        "AND skill='change-refund-knowledge-query' AND status!='running'") is not None)
    check("read 任务后台执行完成（mock）", ok)
    inv = db.one("SELECT * FROM skill_invocations WHERE request_id='997'")
    check("read 走只读档案并落观测", inv["engine"] == "qodercli-task"
          and inv["status"] == "success" and inv["mode"] == "task")
    check("read 任务不产生授权记录",
          db.one("SELECT COUNT(*) c FROM auth_exec WHERE action_type='skill_task' "
                 "AND exec_result='pending_confirm'")["c"] == 1)

    # ---------- 8. 授权执行 → 闭环回写 ----------
    AUTHCONF = routes["/api/auth_exec/{exec_id}/confirm"].endpoint
    j = AUTHCONF(ae["id"])
    check("授权确认接口受理", "已授权执行" in str(j), str(j))
    ok = wait_until(lambda: db.one(
        "SELECT 1 FROM dev_requests WHERE id=1 AND status='created'") is not None)
    check("授权后 mock 执行并回写 created", ok)
    row = db.one("SELECT * FROM dev_requests WHERE id=1")
    check("aone 链接与编号回写", row["aone_url"].startswith("https://project.aone.alibaba-inc.com/mock/")
          and row["aone_id"].isdigit(), f"{row['aone_url']} | {row['aone_id']}")
    ae2 = db.one("SELECT * FROM auth_exec WHERE id=?", ae["id"])
    check("授权记录置 executed", ae2["exec_result"] == "executed")
    inv = db.one("SELECT * FROM skill_invocations WHERE request_id='1' "
                 "AND skill='aone-requirement-create'")
    check("写任务走 task-write 档案", inv["engine"] == "qodercli-task-write"
          and inv["status"] == "success")
    check("dev_request_created 审计", db.one(
        "SELECT 1 FROM audit_logs WHERE action='dev_request_created'") is not None)
    h = html_of("/dev")
    check("开发需求页显示已创建与链接", "已创建" in h and row["aone_url"] in h)
    h = html_of("/alerts")
    check("报警中心闭环标记", "需求已登记" in h and row["aone_url"] in h)
    CONFIRM = routes["/api/dev_request/{rid}/confirm"].endpoint
    j = await CONFIRM(1, FakeReq({}))
    check("已创建需求拒绝重复确认", "error" in j, str(j))

    # ---------- 9. 失败可重试 ----------
    run2 = "run-v20-dev2"
    rel2 = f"reports/2026-12-20/{run2}.md"
    open(os.path.join(ws, rel2), "w").write("# t")
    open(os.path.join(ws, rel2[:-3] + ".json"), "w").write(json.dumps(
        {"run_id": run2, "normal": False, "summary": "订单9985903660002 退款失败",
         "conclusion": "退款链路失败", "suggestions": [
             {"app": "flyrp", "feature": "退款失败修复", "action_type": "tech_requirement",
              "action": "修复退款失败"}]}, ensure_ascii=False))
    db.insert("runs", run_id=run2, task_id="t", trigger_type="dingtalk",
              source="改签底座质量监控", status="success", engine="mock-qoder",
              engine_version="1.0", started_at="2026-12-20 11:00:00",
              finished_at="2026-12-20 11:02:00", report_path=rel2, error_msg=None,
              source_text="订单9985903660002 退款失败")
    j = await routes["/api/dev_request/create"].endpoint(FakeReq({"run_id": run2}))
    rid2 = j["id"]
    await CONFIRM(rid2, FakeReq(
        {"title": "[技术需求] 退款失败", "draft_md": "描述", "space": "s", "assignee": "a"}))
    ae3 = db.one("SELECT * FROM auth_exec WHERE action_type='skill_task' "
                 "AND exec_result='pending_confirm'")
    orig_mc = srun._mock_contract
    srun._mock_contract = lambda skill, instruction, request_id: {
        "status": "failed", "skill": skill, "summary": "", "artifacts": [],
        "next_hint": "", "error": "Aone 鉴权失败（mock 注入）"}
    AUTHCONF(ae3["id"])
    ok = wait_until(lambda: db.one(
        f"SELECT 1 FROM dev_requests WHERE id={rid2} AND status='failed'") is not None)
    check("skill 失败回写 failed 与错误", ok)
    row2 = db.one("SELECT * FROM dev_requests WHERE id=?", rid2)
    check("失败原因入库", "Aone 鉴权失败" in (row2["error"] or ""), str(row2["error"]))
    ae4 = db.one("SELECT * FROM auth_exec WHERE id=?", ae3["id"])
    check("失败授权记录留痕", ae4["exec_result"] == "failed"
          and "Aone 鉴权失败" in ae4["reject_reason"])
    h = html_of("/dev")
    check("失败草稿保留可重试入口", "重试并创建" in h and "上次失败" in h)
    srun._mock_contract = orig_mc
    await CONFIRM(rid2, FakeReq(
        {"title": "[技术需求] 退款失败", "draft_md": "描述", "space": "s", "assignee": "a"}))
    ae5 = db.one("SELECT * FROM auth_exec WHERE action_type='skill_task' "
                 "AND exec_result='pending_confirm'")
    check("重试生成新授权记录", ae5 is not None and ae5["id"] != ae3["id"])
    AUTHCONF(ae5["id"])
    ok = wait_until(lambda: db.one(
        f"SELECT 1 FROM dev_requests WHERE id={rid2} AND status='created'") is not None)
    check("重试后创建成功闭环", ok)
    check("两次调用两次观测行",
          db.one("SELECT COUNT(*) c FROM skill_invocations WHERE request_id=?", str(rid2))["c"] == 2)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
