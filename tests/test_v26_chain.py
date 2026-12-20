"""V26 回归（统一消息中枢 Phase 2 批次五）：D4 执行链三级显式化。
覆盖：render_solution_context 工具 KB 摘要注入（命中注入/无 workspace 不注入/
未沉淀提示）、param_preview 参数预览（固定值>引擎建议>消息实体>未取到、
validation/values 校验）、l3_status 授权状态（ready/blocked/missing）、
chain_of 三级读时推导、/inbox/detail 详情页（L1/L2/L3 卡片、参数预览表、
回复草稿、需人工介入横幅、咨询类无执行链、列表钻入链接）、
E2E 引擎上下文含工具知识库摘要（pipeline 真实链路捕获）。
运行：./.venv/bin/python tests/test_v26_chain.py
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
BCP = (f"### 改签履约-审计汇总-告警定时播报{_now.strftime('%Y-%m-%d %H:%M')}\n\n"
       "**今日未完结:1个，其中**待接手1;待反馈0;逾期0\n\n-----\n\n"
       "**1.<font color=#FF0000 >【高危场景】</font>【BCP】【交通】"
       "[国际改签状态流转基础信息审计(TRP_INTER_MODIFY_STATUS_ADUIT)]"
       "(http://bcp.alibaba-inc.com/rules/errorlist?ruleCode=TRP_INTER_MODIFY_STATUS_ADUIT)**\n\n"
       f"**告警时间:** {_now.strftime('%Y-%m-%d %H:%M:%S')}\n\n"
       "**告警状态:** 未处理\n\n"
       "**规则owner:** @华扬")

BCP_UNK = ("### 改签履约-审计汇总-告警定时播报2026-12-20 11:30\n\n"
           "**今日未完结:1个，其中**待接手1;待反馈0;逾期0\n\n-----\n\n"
           "**1.【BCP】【交通】[国内改签费用审计(FLIGGY_ATFLIGHT_CHANGE_FEE_ADUIT)]"
           "(http://bcp.alibaba-inc.com/rules/errorlist?ruleCode=FLIGGY_ATFLIGHT_CHANGE_FEE_ADUIT)**\n\n"
           "**告警时间:** 2026-12-20 06:25:08\n\n"
           "**规则owner:** @华扬")


async def main():
    from localagent import inbox as ib
    from localagent import solutions as solmod
    from localagent import toolkb
    ws = os.path.join(REPO, "tmp", "v26_ws")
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

    sols = solmod.load_solutions(ws)
    tools = toolkb.load_tools(ws)
    act = next(a for a in solmod.normalize_actions(sols[0])
               if a["type"] == "ateye_write")
    tool = toolkb.resolve(act, tools)

    # ---------- 0. 工具 KB 摘要注入（引擎上下文） ----------
    ctx = solmod.render_solution_context(sols, ws)
    check("命中方案注入工具摘要", "工具知识库" in ctx and "invoker=修改改签单subStatus" in ctx)
    check("参数说明与取值约束注入", "参数 modifyId：改签单号" in ctx
          and "取值约束：61=与 orderStatus=改签成功" in ctx
          and "校验 ^\\d{6,20}$" in ctx)
    check("前置条件与复核方法注入", "前置条件：先取证核对" in ctx
          and "复核方法：订正后复核查询改签单状态一致性" in ctx)
    ctx2 = solmod.render_solution_context(sols)
    check("无 workspace 不注入工具段", "工具知识库" not in ctx2)
    kb_ws = os.path.join(ws, "kb")
    os.rename(os.path.join(kb_ws, "tools.yaml"), os.path.join(ws, "tools.bak"))
    try:
        ctx3 = solmod.render_solution_context(sols, ws)
        check("tool_id 未沉淀提示", "未在工具知识库沉淀" in ctx3)
    finally:
        os.rename(os.path.join(ws, "tools.bak"), os.path.join(kb_ws, "tools.yaml"))

    # ---------- 1. param_preview 单元 ----------
    intent = {"entities": {"modify_ids": ["9985903660001"]}}
    pv = ib.param_preview(act, tool, intent, [])
    d = {p["key"]: p for p in pv}
    check("固定值优先（subStatus=61）", d["subStatus"]["value"] == "61"
          and d["subStatus"]["source"] == "方案固定值" and d["subStatus"]["valid"])
    check("消息实体兜底（modifyId）", d["modifyId"]["value"] == "9985903660001"
          and d["modifyId"]["source"] == "消息实体（modify_ids）")
    sug = [{"feature": act["feature"], "params": {"modifyId": "91234567890"}}]
    pv = ib.param_preview(act, tool, {}, sug)
    d = {p["key"]: p for p in pv}
    check("引擎建议次优（实体缺失时）", d["modifyId"]["value"] == "91234567890"
          and d["modifyId"]["source"] == "引擎建议")
    pv = ib.param_preview(act, tool, {"entities": {}}, [])
    d = {p["key"]: p for p in pv}
    check("未取到标注截断", d["modifyId"]["value"] == "" and not d["modifyId"]["valid"]
          and "未取到" in d["modifyId"]["note"])
    bad_fix = dict(act)
    bad_fix["fixed_params"] = {"subStatus": "61", "modifyId": "abc"}
    pv = ib.param_preview(bad_fix, tool, {}, [])
    d = {p["key"]: p for p in pv}
    check("KB 校验未通过标注", not d["modifyId"]["valid"]
          and "未通过校验" in d["modifyId"]["note"], str(d["modifyId"]))
    bad_fix2 = dict(act)
    bad_fix2["fixed_params"] = {"subStatus": "99", "modifyId": "91234567890"}
    pv = ib.param_preview(bad_fix2, tool, {}, [])
    d = {p["key"]: p for p in pv}
    check("取值白名单外标注", not d["subStatus"]["valid"]
          and "白名单" in d["subStatus"]["note"], str(d["subStatus"]))

    # ---------- 2. l3_status 单元 ----------
    lvl, reason = ib.l3_status(db, cfg, act, tool,
                               {"modifyId": "9985903660001", "subStatus": "61"},
                               "audit_broadcast")
    check("L3 ready（条目启用且校验通过）", lvl == "ready", f"{lvl} {reason}")
    lvl, reason = ib.l3_status(db, cfg, act, tool,
                               {"modifyId": "abc", "subStatus": "61"}, "audit_broadcast")
    check("L3 blocked（白名单不通过）", lvl == "blocked" and "whitelist" in reason)
    lvl, reason = ib.l3_status(db, cfg, {"write_entry_id": "no-such"}, None, {}, "alert")
    check("L3 missing（条目不存在）", lvl == "missing")

    # ---------- 3. chain_of 读时推导 ----------
    def seed_msg(mid, group, text, rule, run_id=None, conv=None, intent=None):
        db.insert("messages", ignore=True, msg_id=mid, group_name=group, sender="同事A",
                  received_at=now(), matched_entry_id="e", matched_rule=rule,
                  run_id=run_id, source_text=text, conversation_type=conv,
                  intent_type=(intent or {}).get("type"),
                  intent_json=json.dumps(intent, ensure_ascii=False) if intent else None)

    seed_msg("v26-a1", "底座测试群", BCP, "audit:TRP")
    m = db.one("SELECT * FROM messages WHERE msg_id='v26-a1'")
    ch = ib.chain_of(db, cfg, dict(m))
    check("L1 命中方案", len(ch["l1"]) == 1 and ch["l1"][0]["code"] == "TRP_INTER_MODIFY_STATUS_ADUIT"
          and ch["l1"][0]["enabled"])
    check("L2 工具解析命中", len(ch["l2"]) == 1 and ch["l2"][0]["tool"]["id"] == "trp-ateye-modify-substatus"
          and not ch["l2"][0]["legacy"])
    pv = {p["key"]: p for p in ch["l2"][0]["params"]}
    check("L2 参数预览（subStatus 固定值）", pv["subStatus"]["value"] == "61")
    check("L3 状态挂接（无 run 参数缺失 → blocked）",
          ch["l2"][0]["l3_level"] == "blocked" and "whitelist" in ch["l2"][0]["l3_reason"],
          str(ch["l2"][0]["l3_level"]))
    seed_msg("v26-a2", "底座测试群", BCP_UNK, "kw:验价失败")
    m2 = db.one("SELECT * FROM messages WHERE msg_id='v26-a2'")
    ch2 = ib.chain_of(db, cfg, dict(m2))
    check("L1 未命中返回 miss 码", ch2["l1"] == []
          and ch2["l1_miss"] == ["FLIGGY_ATFLIGHT_CHANGE_FEE_ADUIT"], str(ch2["l1_miss"]))
    check("L1 未命中无 L2", ch2["l2"] == [])

    # ---------- 4. E2E：pipeline 审计链路（引擎上下文注入 + 报告侧车） ----------
    from localagent import engine as engmod
    captured = {"text": ""}
    orig_analyze = engmod.analyze

    async def spy_analyze(c, d2, context, run_id):
        captured["text"] = context.get("text", "")
        return await orig_analyze(c, d2, context, run_id)
    engmod.analyze = spy_analyze
    try:
        r = await app.pipeline.process({"msg_id": "v26-e1", "group": "底座测试群",
                                        "sender": "同事B", "text": BCP,
                                        "at_me": False, "conv_type": "group",
                                        "conv_id": "cidA1", "reply_target": "同事B"})
    finally:
        engmod.analyze = orig_analyze
    check("审计链路 run 产出", r.get("handled") is True and r.get("run_id"), str(r))
    check("引擎上下文含方案指令", "沉淀解决方案" in captured["text"]
          and "TRP_INTER_MODIFY_STATUS_ADUIT" in captured["text"])
    check("引擎上下文含工具知识库摘要", "工具知识库" in captured["text"]
          and "参数 modifyId：改签单号" in captured["text"]
          and "复核方法" in captured["text"])
    m3 = db.one("SELECT * FROM messages WHERE msg_id='v26-e1'")
    ch3 = ib.chain_of(db, cfg, dict(m3))
    pv3 = {p["key"]: p for p in ch3["l2"][0]["params"]}
    check("E2E 参数预览：modifyId 引擎建议", pv3["modifyId"]["source"] == "引擎建议"
          and pv3["modifyId"]["value"] == "91234567890", str(pv3["modifyId"]))
    check("E2E 报告侧车建议被读取", ch3["report"] is not None
          and ch3["report"].get("suggestions"), str(bool(ch3["report"])))

    # ---------- 5. /inbox/detail 详情页 ----------
    from localagent import webapp
    w = webapp.build_app(app)
    routes = {getattr(rt, "path", ""): rt for rt in w.routes}
    h = routes["/inbox/detail"].endpoint(msg_id="v26-e1").body.decode()
    check("详情页渲染标题与返回", "消息详情" in h and "返回消息中枢" in h)
    check("L1 卡片渲染", "方案命中" in h and "TRP_INTER_MODIFY_STATUS_ADUIT" in h
          and "写门禁开" in h)
    check("L2 工具卡片渲染", "执行链（L1 方案 → L2 工具 → L3 授权）" in h
          and "修改改签单 subStatus" in h and "trp·ateye·online" in h)
    check("L2 参数预览表", "KB 校验" in h and "方案固定值" in h and "引擎建议" in h)
    check("L3 授权状态与解锁入口", "L3 授权" in h and "已就绪" in h and "去授权清单" in h)
    check("复核方法渲染", "复核方法：订正后复核查询" in h)
    check("原文与意图渲染", "原文与实体" in h and "[execute]" in h)
    check("结论与报告链接", "分析结论与证据" in h and "完整分析报告" in h)
    h = routes["/inbox/detail"].endpoint(msg_id="v26-a1").body.decode()
    check("无 run 消息详情可渲染", "消息详情" in h and "暂无分析结论" in h)
    h = routes["/inbox/detail"].endpoint(msg_id="ghost").body.decode()
    check("不存在消息提示", "消息不存在" in h)

    # 咨询类无执行链 + 待回复草稿 + 需人工横幅
    r2 = await app.pipeline.process({"msg_id": "v26-e2", "group": "私聊:李四",
                                     "sender": "李四", "text": "咨询一下 reShop 是否支持指定仓位报价",
                                     "at_me": False, "conv_type": "private",
                                     "conv_id": "cidP2", "reply_target": "李四"})
    check("私聊咨询 run 产出", r2.get("handled") is True and r2.get("run_id"))
    h = routes["/inbox/detail"].endpoint(msg_id="v26-e2").body.decode()
    check("咨询类无执行链卡片", "执行链（L1" not in h and "回复草稿" in h)
    db.exec("UPDATE messages SET msg_id='v26-e2' WHERE msg_id='v26-e2'")
    h = routes["/inbox"].endpoint().body.decode()
    check("列表卡片含详情链接", "/inbox/detail?msg_id=" in h)

    # 单条 BCP 告警格式（真实生产格式）回退提取规则码 + 详情页未命中卡片
    BCP_ONE = ("###  【BCP】【交通】国内国际改签-BC单基础信息一致性审计"
               "(CHANGE_BC_ORDER_BASIC_INFO_CONSISTENCE_CHECK)\n\n"
               "2026-12-20 12:06:08 [BCP业务监控]业务规则:国内国际改签-BC单基础信息一致性审计"
               "(CHANGE_BC_ORDER_BASIC_INFO_CONSISTENCE_CHECK),环境:线上环境, 截止目前全量还有 "
               "**8157** 条错误数据未处理;[查看错误数据详情]"
               "(http://bcp.alibaba-inc.com/rules/errorlist?processStatus=0&"
               "ruleCode=CHANGE_BC_ORDER_BASIC_INFO_CONSISTENCE_CHECK)\n\n"
               "**来源系统:** BCP")
    seed_msg("v26-a3", "底座测试群", BCP_ONE, "kw:告警")
    m3x = db.one("SELECT * FROM messages WHERE msg_id='v26-a3'")
    ch3x = ib.chain_of(db, cfg, dict(m3x))
    check("单条 BCP 格式回退提取规则码", ch3x["l1_miss"] == ["CHANGE_BC_ORDER_BASIC_INFO_CONSISTENCE_CHECK"],
          str(ch3x["l1_miss"]))
    h3x = routes["/inbox/detail"].endpoint(msg_id="v26-a3").body.decode()
    check("单条 BCP 未命中呈现执行链卡片", "执行链（L1" in h3x and "未命中方案" in h3x
          and "CHANGE_BC_ORDER_BASIC_INFO_CONSISTENCE_CHECK" in h3x)

    # 需人工介入横幅：写执行 failed 的消息详情置顶标红
    db.insert("runs", run_id="run-v26-5", task_id="t", trigger_type="dingtalk_alert",
              source="底座测试群", status="success", engine="mock-qoder", engine_version="1.0",
              started_at=now(), finished_at=now(), report_path=None, error_msg=None,
              source_text="报警文本")
    seed_msg("v26-m5", "底座测试群", "订单 9985903660009 退款失败需订正", "kw:退款失败",
             run_id="run-v26-5")
    db.insert("auth_exec", entry_id="ateye-write-modify-substatus", run_id="run-v26-5",
              action_type="ateye_write", matched=1, reject_reason="Aone 鉴权失败",
              exec_result="failed", ts=now())
    h = routes["/inbox/detail"].endpoint(msg_id="v26-m5").body.decode()
    check("需人工介入横幅置顶标红", "需人工介入" in h and "Aone 鉴权失败" in h
          and h.find("需人工介入") < h.find("消息详情"), "banner should precede title")

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
