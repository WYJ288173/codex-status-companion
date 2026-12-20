"""V27 回归（统一消息中枢 Phase 2 批次六）：P5 方案草稿沉淀闭环。
覆盖：引擎 prompt 契约（candidate_solution 节点+草稿规范）、mock 引擎草稿产出
与「命中方案抑制」、报告侧车 candidate_solution、/inbox/detail 草稿预览与
沉淀按钮（含 enabled: false 门禁展示）、POST /api/inbox/solution_draft
（入库 enabled=False + 审计 + 闭环后 L1 命中 + 重复拒绝 + tool_id 幻觉拒绝 +
消息不存在）、无草稿消息详情、命中方案消息不出现按钮。
运行：./.venv/bin/python tests/test_v27_draft.py
"""
import asyncio
import json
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

from datetime import datetime, timedelta

_now = datetime.now() - timedelta(minutes=2)
# 审计汇总播报格式（含未注册告警码 REFUND_FEE_MISMATCH）→ 未命中方案
BCP_DRAFT = (f"### 改签履约-审计汇总-告警定时播报{_now.strftime('%Y-%m-%d %H:%M')}\n\n"
             "**今日未完结:1个，其中**待接手1;待反馈0;逾期0\n\n-----\n\n"
             "**1.<font color=#FF0000 >【高危场景】</font>【BCP】【交通】"
             "[退票费金额一致性审计(REFUND_FEE_MISMATCH)]"
             "(http://bcp.alibaba-inc.com/rules/errorlist?ruleCode=REFUND_FEE_MISMATCH)**\n\n"
             f"**告警时间:** {_now.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
             "**告警状态:** 未处理\n\n"
             "**规则owner:** @华扬")
# 命中方案（TRP_INTER_MODIFY_STATUS_ADUIT）的播报，不出现沉淀按钮
BCP_TRP = (f"### 改签履约-审计汇总-告警定时播报{_now.strftime('%Y-%m-%d %H:%M')}\n\n"
           "**今日未完结:1个，其中**待接手1;待反馈0;逾期0\n\n-----\n\n"
           "**1.<font color=#FF0000 >【高危场景】</font>【BCP】【交通】"
           "[国际改签状态流转基础信息审计(TRP_INTER_MODIFY_STATUS_ADUIT)]"
           "(http://bcp.alibaba-inc.com/rules/errorlist?ruleCode=TRP_INTER_MODIFY_STATUS_ADUIT)**\n\n"
           f"**告警时间:** {_now.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
           "**告警状态:** 未处理\n\n"
           "**规则owner:** @华扬")


class FakeReq:
    def __init__(self, payload):
        self._p = payload

    async def json(self):
        return self._p


async def main():
    from localagent import inbox as ib
    from localagent import solutions as solmod
    ws = os.path.join(REPO, "tmp", "v27_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "kb"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml",
              "skill_policy.yaml", "reply_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    shutil.copy(os.path.join(REPO, "workspace", "kb", "tools.yaml"),
                os.path.join(ws, "kb", "tools.yaml"))
    import yaml as _y
    from localagent import configsync
    ap = os.path.join(ws, "config", "agent.yaml")
    ad = _y.safe_load(open(ap)) or {}
    ad.setdefault("dingtalk", {})["listen_all"] = True
    ad.setdefault("notify", {})["aggregate_minutes"] = 0
    _y.safe_dump(ad, open(ap, "w"), allow_unicode=True, sort_keys=False)
    configsync.save_groups(ws, [
        {"name": "答疑群", "mode": "at_me", "id": "", "enabled": True},
        {"name": "底座测试群", "mode": "alert", "id": "cidAlert1", "enabled": True},
    ])
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db
    cfg = app.cfg
    from localagent.db import now

    # ---------- 0. 引擎 prompt 契约 ----------
    from localagent import engine as engmod
    tpl = engmod.PROMPT_TEMPLATE
    check("prompt 含 candidate_solution 节点", '"candidate_solution"' in tpl
          and "write_entry_id" in tpl)
    check("prompt 含方案草稿规范", "enabled=false" in tpl and "禁止在草稿里发明 tool_id" in tpl
          and "ateye_write|dingtalk_reply" in tpl)

    # ---------- 1. mock 引擎草稿产出/命中抑制 ----------
    out = engmod._mock_analyze("订单 9985903660001 退票费金额不一致", "alert")
    cand = out.get("candidate_solution")
    check("mock 未命中产出草稿", isinstance(cand, dict) and cand["code"] == "REFUND_FEE_MISMATCH"
          and cand["name"] and cand["actions"][0]["write_entry_id"] == "flyrp-write-fix-fee",
          str(cand))
    check("mock 草稿动作不带 tool_id", "tool_id" not in cand["actions"][0])
    out2 = engmod._mock_analyze("【沉淀解决方案】REFUND_FEE_MISMATCH 订单金额不一致", "alert")
    check("mock 命中方案抑制草稿", "candidate_solution" not in out2)

    # ---------- 2. E2E：未命中草稿产出 + 详情页预览/按钮 ----------
    r = await app.pipeline.process({"msg_id": "v27-e1", "group": "底座测试群",
                                    "sender": "同事B", "text": BCP_DRAFT,
                                    "at_me": False, "conv_type": "group",
                                    "conv_id": "cidA1", "reply_target": "同事B"})
    check("未命中 run 产出", r.get("handled") is True and r.get("run_id"), str(r))
    m = db.one("SELECT * FROM messages WHERE msg_id='v27-e1'")
    run = db.one("SELECT * FROM runs WHERE run_id=?", m["run_id"])
    with open(os.path.join(ws, run["report_path"][:-3] + ".json"), encoding="utf-8") as f:
        rep = json.load(f)
    check("报告侧车含 candidate_solution", rep.get("candidate_solution", {}).get("code")
          == "REFUND_FEE_MISMATCH", str(rep.get("candidate_solution")))

    from localagent import webapp
    w = webapp.build_app(app)
    routes = {getattr(rt, "path", ""): rt for rt in w.routes}
    h = routes["/inbox/detail"].endpoint(msg_id="v27-e1").body.decode()
    check("详情页未命中卡片", "未命中方案" in h and "REFUND_FEE_MISMATCH" in h)
    check("详情页草稿预览（enabled false 门禁）", "方案草稿预览" in h
          and "沉淀为方案" in h and "enabled: false" in h and "退票费金额不一致订正" in h)
    check("详情页沉淀按钮 JS", "/api/inbox/solution_draft" in h and "sdraft(" in h)
    check("未命中不渲染纯回复型文案", "命中方案无写类动作" not in h)

    # miss 码去重（真实播报同码多条）
    BCP_DUP = BCP_DRAFT + "\n\n-----\n\n" + BCP_DRAFT.split("-----\n\n", 1)[1]
    db.insert("messages", ignore=True, msg_id="v27-d1", group_name="底座测试群",
              sender="同事A", received_at=now(), matched_entry_id="e", matched_rule="audit:DUP",
              run_id=None, source_text=BCP_DUP, conversation_type="group",
              intent_type="execute", intent_json=None)
    chd = ib.chain_of(db, cfg, dict(db.one("SELECT * FROM messages WHERE msg_id='v27-d1'")))
    check("miss 码去重", chd["l1_miss"] == ["REFUND_FEE_MISMATCH"], str(chd["l1_miss"]))

    # ---------- 3. API 入库闭环 ----------
    res = await routes["/api/inbox/solution_draft"].endpoint(FakeReq({"msg_id": "v27-e1"}))
    check("草稿入库成功", res.get("ok") is True and res.get("code") == "REFUND_FEE_MISMATCH", str(res))
    sols = solmod.load_solutions(ws)
    s = solmod.get_solution(sols, "REFUND_FEE_MISMATCH")
    check("方案库新增且门禁默认关", s is not None and s.get("enabled") is False, str(s))
    au = db.one("SELECT * FROM audit_logs WHERE action='solution_draft_added' AND target=?",
                "REFUND_FEE_MISMATCH")
    check("审计记录 solution_draft_added", au is not None and m["msg_id"] in (au["detail"] or ""),
          str(dict(au) if au else None))
    ch = ib.chain_of(db, cfg, dict(m))
    check("闭环后 L1 命中（门禁关）", len(ch["l1"]) == 1
          and ch["l1"][0]["code"] == "REFUND_FEE_MISMATCH" and not ch["l1"][0]["enabled"])
    h = routes["/inbox/detail"].endpoint(msg_id="v27-e1").body.decode()
    check("闭环后详情页方案命中且无按钮", "方案命中" in h and "写门禁关" in h
          and "沉淀为方案" not in h)

    # ---------- 4. 重复沉淀拒绝 ----------
    res = await routes["/api/inbox/solution_draft"].endpoint(FakeReq({"msg_id": "v27-e1"}))
    check("重复沉淀拒绝", "已存在" in (res.get("error") or ""), str(res))

    # ---------- 5. 命中抑制闭环（同码新消息走引擎） ----------
    r2 = await app.pipeline.process({"msg_id": "v27-e2", "group": "底座测试群",
                                     "sender": "同事B", "text": BCP_DRAFT,
                                     "at_me": False, "conv_type": "group",
                                     "conv_id": "cidA1", "reply_target": "同事B"})
    check("同码消息 run 产出", r2.get("handled") is True and r2.get("run_id"), str(r2))
    m2 = db.one("SELECT * FROM messages WHERE msg_id='v27-e2'")
    run2 = db.one("SELECT * FROM runs WHERE run_id=?", m2["run_id"])
    with open(os.path.join(ws, run2["report_path"][:-3] + ".json"), encoding="utf-8") as f:
        rep2 = json.load(f)
    check("命中方案后引擎不再产出草稿", not rep2.get("candidate_solution"),
          str(rep2.get("candidate_solution")))
    ch2 = ib.chain_of(db, cfg, dict(m2))
    check("同码消息 L1 命中", len(ch2["l1"]) == 1 and ch2["l1"][0]["code"] == "REFUND_FEE_MISMATCH")

    # ---------- 6. tool_id 幻觉拒绝 ----------
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    ghost_cand = {"code": "GHOST_TOOL_CODE", "name": "幻觉工具方案",
                  "diagnose": ["d"], "steps": ["s"],
                  "actions": [{"type": "ateye_write", "name": "写动作", "tool_id": "ghost-tool-1",
                               "write_entry_id": "flyrp-write-fix-fee", "app": "flyrp",
                               "feature": "f", "params": ["a"]}]}
    json.dump({"candidate_solution": ghost_cand},
              open(os.path.join(ws, "reports", "run-v27-g.json"), "w", encoding="utf-8"),
              ensure_ascii=False)
    open(os.path.join(ws, "reports", "run-v27-g.md"), "w").write("# t")
    db.insert("runs", run_id="run-v27-g", task_id="t", trigger_type="dingtalk_alert",
              source="底座测试群", status="success", engine="mock-qoder", engine_version="1.0",
              started_at=now(), finished_at=now(), report_path="reports/run-v27-g.md",
              error_msg=None, source_text="报警文本")
    db.insert("messages", ignore=True, msg_id="v27-g1", group_name="底座测试群",
              sender="同事A", received_at=now(), matched_entry_id="e", matched_rule="kw:告警",
              run_id="run-v27-g", source_text="GHOST_TOOL_CODE 告警", conversation_type="group",
              intent_type="execute", intent_json=None)
    res = await routes["/api/inbox/solution_draft"].endpoint(FakeReq({"msg_id": "v27-g1"}))
    check("tool_id 未沉淀拒绝", "ghost-tool-1" in (res.get("error") or "")
          and "未沉淀" in (res.get("error") or ""), str(res))
    check("幻觉方案未入库", solmod.get_solution(solmod.load_solutions(ws), "GHOST_TOOL_CODE") is None)

    # ---------- 7. 消息不存在 / 无 run ----------
    res = await routes["/api/inbox/solution_draft"].endpoint(FakeReq({"msg_id": "ghost"}))
    check("消息不存在拒绝", "消息不存在" in (res.get("error") or ""), str(res))
    db.insert("messages", ignore=True, msg_id="v27-n1", group_name="底座测试群",
              sender="同事A", received_at=now(), matched_entry_id="e", matched_rule="kw:告警",
              run_id=None, source_text="REFUND_FEE_MISMATCH 未分析告警", conversation_type="group",
              intent_type="execute", intent_json=None)
    res = await routes["/api/inbox/solution_draft"].endpoint(FakeReq({"msg_id": "v27-n1"}))
    check("无 run 拒绝", "无分析记录" in (res.get("error") or ""), str(res))

    # ---------- 8. 命中方案消息不出现按钮（TRP 既注册方案） ----------
    db.insert("messages", ignore=True, msg_id="v27-t1", group_name="底座测试群",
              sender="同事A", received_at=now(), matched_entry_id="e", matched_rule="audit:TRP",
              run_id=None, source_text=BCP_TRP, conversation_type="group",
              intent_type="execute", intent_json=None)
    h = routes["/inbox/detail"].endpoint(msg_id="v27-t1").body.decode()
    check("命中方案消息无沉淀按钮", "方案命中" in h and "TRP_INTER_MODIFY_STATUS_ADUIT" in h
          and "沉淀为方案" not in h and "方案草稿预览" not in h)
    check("无草稿提示不渲染", "引擎未产出方案草稿" not in h)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
