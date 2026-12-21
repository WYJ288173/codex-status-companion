"""V23 回归（统一消息中枢 Phase 1 批次二）：D3 意图分类。
覆盖：pre_classify 预判矩阵（报警/审计→execute、动词+单号→execute、问句→consult、
unknown）、finalize_intent 统一收敛（execute 需 confidence ≥ 0.8、低置信降级 consult、
引擎缺失回退预判低置信）、intent_of 兼容 NULL/损坏、skillregistry domain 选取
（domain 匹配优先、未打标签照常参与、其他 domain 过滤）、_skill_hints 预判意图
注入过滤、pipeline 全链路（预判随 extra 传入引擎、AI 覆盖预判、意图落库、
报告侧车一致、EngineUnavailable 回退预判）。
运行：./.venv/bin/python tests/test_v23_intent_classification.py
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


async def main():
    from localagent import configsync
    from localagent import intent as intentmod
    from localagent import skillregistry as sreg
    ws = os.path.join(REPO, "tmp", "v23_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml", "reply_policy.yaml",
              "skill_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    import yaml as _y
    ap = os.path.join(ws, "config", "agent.yaml")
    ad = _y.safe_load(open(ap)) or {}
    ad.setdefault("dingtalk", {})["listen_all"] = True
    ad.setdefault("notify", {})["aggregate_minutes"] = 0
    _y.safe_dump(ad, open(ap, "w"), allow_unicode=True, sort_keys=False)
    # fixture skill 补登记进测试 ws 的策略（_skill_hints 经 load_policy 读取）
    sp = os.path.join(ws, "config", "skill_policy.yaml")
    spd = _y.safe_load(open(sp)) or {}
    spd.setdefault("skills", {}).update({
        "biz-consult-skill": {"risk": "read", "domain": "consult-biz"},
        "forensic-skill": {"risk": "read", "domain": "forensics"},
        "plain-skill": {"risk": "read"}})
    _y.safe_dump(spd, open(sp, "w"), allow_unicode=True, sort_keys=False)
    configsync.save_groups(ws, [
        {"name": "答疑群", "mode": "at_me", "id": "", "enabled": True},
        {"name": "底座测试群", "mode": "alert", "id": "cidAlert1", "enabled": True},
    ])
    # 独立 skill fixture：consult-biz / forensics / 未打标签 三类
    skill_dir = os.path.join(ws, "skills")
    fixture_skills = [
        ("biz-consult-skill", "退改业务规则咨询解答", "consult-biz"),
        ("forensic-skill", "退改业务日志取证查询", "forensics"),
        ("plain-skill", "退改业务通用记忆", None),
    ]
    for name, desc, _dom in fixture_skills:
        os.makedirs(os.path.join(skill_dir, name), exist_ok=True)
        open(os.path.join(skill_dir, name, "SKILL.md"), "w").write(
            f"---\nname: {name}\ndescription: {desc}\n---\n")
    sreg.SKILL_DIR = skill_dir
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db

    # ---------- 0. pre_classify 预判矩阵 ----------
    check("报警解析命中 → execute", intentmod.pre_classify("x", parsed_alert={"app": "a"})[0] == "execute")
    check("审计解析命中 → execute", intentmod.pre_classify("x", audit_parsed={"items": []})[0] == "execute")
    check("报警时间格式命中 → execute",
          intentmod.pre_classify("[2026-12-21 10:00]change-flight-tp-验价_报警")[0] == "execute")
    check("动作动词+单号 → execute",
          intentmod.pre_classify("请订正订单 826126067190 的状态")[0] == "execute")
    check("问句特征 → consult", intentmod.pre_classify("改签为什么失败？")[0] == "consult")
    check("无显著特征 → unknown", intentmod.pre_classify("改签订单 826126067190")[0] == "unknown")
    check("空文本 → unknown", intentmod.pre_classify("")[0] == "unknown")

    # ---------- 1. finalize_intent 统一收敛（Q2 精确性原则） ----------
    t, j = intentmod.finalize_intent({"type": "execute", "confidence": 0.9})
    check("execute 达阈值保留", t == "execute" and json.loads(j)["confidence"] == 0.9)
    t, j = intentmod.finalize_intent({"type": "execute", "confidence": 0.6}, "execute", "r")
    d = json.loads(j)
    check("execute 低置信降级 consult", t == "consult" and "downgraded" in d
          and d.get("pre_type") == "execute")
    t, _ = intentmod.finalize_intent({"type": "execute"})
    check("execute 缺 confidence 视为 0 降级", t == "consult")
    t, j = intentmod.finalize_intent({"type": "consult", "confidence": 0.9}, "execute", "r")
    check("AI consult 覆盖预判 execute（AI 理解层为准）",
          t == "consult" and json.loads(j).get("pre_type") == "execute")
    t, j = intentmod.finalize_intent(None, "execute", "动词+单号")
    d = json.loads(j)
    check("引擎缺失回退预判 execute 低置信",
          t == "execute" and d["confidence"] == 0.3
          and d.get("source") == "pre_classify_fallback")
    t, _ = intentmod.finalize_intent(None, None)
    check("无 AI 无预判 → consult 保守", t == "consult")
    t, _ = intentmod.finalize_intent({"type": "weird"}, "consult", "r")
    check("非法 AI 类型视为缺失回退预判", t == "consult")
    check("INTENT_DOMAINS 映射", intentmod.INTENT_DOMAINS ==
          {"consult": "consult-biz", "execute": "forensics"})

    # ---------- 2. intent_of 兼容 ----------
    db.insert("messages", ignore=True, msg_id="v23-legacy", group_name="g",
              sender="s", received_at="2026-12-21 10:00:00", matched_entry_id="e",
              matched_rule="r", run_id=None, source_text="t")
    check("旧行 NULL 意图 → None",
          intentmod.intent_of(db.one("SELECT * FROM messages WHERE msg_id='v23-legacy'")) is None)
    check("None 行 → None", intentmod.intent_of(None) is None)

    # ---------- 3. skillregistry domain 选取 ----------
    POL = {"defaults": {"unknown_risk": "write"}, "skills": {
        "biz-consult-skill": {"risk": "read", "domain": "consult-biz"},
        "forensic-skill": {"risk": "read", "domain": "forensics"},
        "plain-skill": {"risk": "read"},
        "write-skill": {"risk": "write", "domain": "consult-biz"}}}
    check("domain_of 读取标签", sreg.domain_of("biz-consult-skill", POL) == "consult-biz"
          and sreg.domain_of("plain-skill", POL) is None)
    names = [s["name"] for s in sreg.search(["退改业务"], skill_dir=skill_dir,
                                            policy=POL, domain="consult-biz")]
    check("consult 域选取：命中 consult-biz + 未打标签，排除 forensics",
          "biz-consult-skill" in names and "plain-skill" in names
          and "forensic-skill" not in names, str(names))
    names = [s["name"] for s in sreg.search(["退改业务"], skill_dir=skill_dir,
                                            policy=POL, domain="forensics")]
    check("execute 域选取：命中 forensics + 未打标签",
          "forensic-skill" in names and "plain-skill" in names
          and "biz-consult-skill" not in names, str(names))
    names = [s["name"] for s in sreg.search(["退改业务"], skill_dir=skill_dir,
                                            policy=POL, domain=None)]
    check("无 domain 过滤全部参与", set(names) ==
          {"biz-consult-skill", "forensic-skill", "plain-skill"}, str(names))
    check("write 风险 skill 永不注入",
          "write-skill" not in [s["name"] for s in
                                sreg.search(["退改"], skill_dir=skill_dir, policy=POL)])

    # ---------- 4. _skill_hints 预判意图注入过滤 ----------
    from localagent import engine as engine_mod
    hc = engine_mod._skill_hints(app.cfg, "退改业务咨询", pre_type="consult")
    he = engine_mod._skill_hints(app.cfg, "退改业务排查", pre_type="execute")
    hu = engine_mod._skill_hints(app.cfg, "退改业务排查", pre_type=None)
    check("consult 预判注入 consult-biz 排除 forensics",
          "biz-consult-skill" in hc and "forensic-skill" not in hc)
    check("execute 预判注入 forensics 排除 consult-biz",
          "forensic-skill" in he and "biz-consult-skill" not in he)
    check("unknown 预判不过滤（沿用关键词）",
          "forensic-skill" in hu and "biz-consult-skill" in hu)

    # ---------- 5. prompt 契约含意图分类说明与 intent 节点 ----------
    check("prompt 含意图分类说明", "意图分类" in engine_mod.PROMPT_TEMPLATE
          and "confidence ≥ 0.8" in engine_mod.PROMPT_TEMPLATE)
    check("prompt JSON 契约含 intent 节点", '"intent"' in engine_mod.PROMPT_TEMPLATE
          and '"ask"' in engine_mod.PROMPT_TEMPLATE)
    mock_int = engine_mod._mock_analyze("订单 9985903660001 退票费金额不一致", "monitor_alert")
    check("mock 报警分支 intent=execute 0.9",
          mock_int["intent"]["type"] == "execute" and mock_int["intent"]["confidence"] == 0.9)
    check("mock intent entities 提取订单号",
          "9985903660001" in mock_int["intent"]["entities"]["order_ids"])
    mock_int2 = engine_mod._mock_analyze("随便聊聊", "private_qa")
    check("mock 正常分支 intent=consult",
          mock_int2["intent"]["type"] == "consult")

    # ---------- 6. DB 迁移：messages 意图列 ----------
    cols = {r["name"] for r in db.q("PRAGMA table_info(messages)")}
    check("messages 表含 intent_type/intent_json 列",
          {"intent_type", "intent_json"} <= cols, str(cols))

    # ---------- 7. pipeline 全链路（AI 覆盖预判 + 意图落库） ----------
    async def priv(mid, text):
        return await app.pipeline.process({"msg_id": mid, "group": "私聊张三",
                                           "sender": "张三", "text": text, "at_me": False,
                                           "conv_type": "private", "conv_id": "cid-priv1",
                                           "reply_target": "张三"})

    r1 = await priv("v23-m1", "帮我看看订单 9985903660001 退票费金额不一致")
    check("私聊金额不一致走分析", r1.get("handled") is True and r1.get("run_id"), str(r1))
    row = db.one("SELECT * FROM messages WHERE msg_id='v23-m1'")
    d = json.loads(row["intent_json"])
    check("预判 consult 被 AI execute 覆盖（AI 理解层为准）",
          row["intent_type"] == "execute" and d["confidence"] == 0.9
          and d.get("pre_type") == "consult", row["intent_json"])
    rp = db.one("SELECT report_path FROM runs WHERE run_id=?", r1["run_id"])
    side = json.load(open(os.path.join(ws, rp["report_path"][:-3] + ".json")))
    check("报告侧车 intent 与库内一致", side.get("intent", {}).get("type") == "execute")
    check("intent/classified 不写流水审计（V33 口径：事实在 messages.intent_json）",
          db.one("SELECT 1 FROM audit_logs WHERE category='intent' AND action='classified'") is None)

    r2 = await app.pipeline.process({"msg_id": "v23-m2", "group": "答疑群",
                                     "sender": "同事A",
                                     "text": "请分析下订单 826126067190 的改签状态",
                                     "at_me": True})
    row = db.one("SELECT * FROM messages WHERE msg_id='v23-m2'")
    check("@我 咨询类落 consult（预判 unknown 保守）",
          row["intent_type"] == "consult"
          and json.loads(row["intent_json"]).get("source") != "pre_classify_fallback",
          row["intent_json"])

    r3 = await priv("v23-m3", "请订正订单 826126067190 的改签状态")
    row = db.one("SELECT * FROM messages WHERE msg_id='v23-m3'")
    d = json.loads(row["intent_json"])
    check("预判 execute 被 AI consult 覆盖（降预判不误执行）",
          row["intent_type"] == "consult" and d.get("pre_type") == "execute",
          row["intent_json"])

    # 低置信执行判定 → 降级 consult（Q2 最差原则）
    orig_mock = engine_mod._mock_analyze
    engine_mod._mock_analyze = lambda ctx, src: {
        "normal": True, "summary": "低置信执行", "conclusion": "【域内问题】mock 低置信",
        "intent": {"type": "execute", "confidence": 0.5, "ask": "处理", "reason": "mock",
                   "entities": {}},
        "evidence": [{"action": "mock", "finding": "f", "source_type": "code",
                      "source_ref": "x:1", "strength": "A"}],
        "anomalies": [], "suggestions": []}
    await priv("v23-m4", "请处理订单 9985903660002 退款失败")
    engine_mod._mock_analyze = orig_mock
    row = db.one("SELECT * FROM messages WHERE msg_id='v23-m4'")
    d = json.loads(row["intent_json"])
    check("execute 0.5 < 0.8 → 降级 consult 落 downgraded 标记",
          row["intent_type"] == "consult" and "downgraded" in d, row["intent_json"])

    # ---------- 8. EngineUnavailable → 回退预判低置信（不构成执行依据） ----------
    orig_analyze = engine_mod.analyze

    async def fake_analyze(cfg, db_, context, run_id):
        raise engine_mod.EngineUnavailable("mock 引擎资源不可用")

    engine_mod.analyze = fake_analyze
    r5 = await priv("v23-m5", "请处理订单 9985903660003 退票费金额不一致")
    engine_mod.analyze = orig_analyze
    check("引擎不可用 run 状态保持 engine_unavailable",
          r5.get("reason") == "engine_unavailable", str(r5))
    row = db.one("SELECT * FROM messages WHERE msg_id='v23-m5'")
    d = json.loads(row["intent_json"])
    check("引擎缺失回退预判 execute 低置信（兜底标签不构成执行依据）",
          row["intent_type"] == "execute" and d["confidence"] == 0.3
          and d.get("source") == "pre_classify_fallback", row["intent_json"])
    check("skill_policy 真实配置含 domain 标签", db is not None and _y.safe_load(
        open(os.path.join(ws, "config", "skill_policy.yaml")))["skills"]
        ["flyeye-log-query"]["domain"] == "forensics")

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
