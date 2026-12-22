"""V35 回归（报告主题一致性·一报一题）：用户反馈点击报警中心【报告】跳转的内容与报警不符。
根因不在链接映射（alerts.run_id → runs.report_path 一一对应），而在报告本身混题：
引擎按「被抑制报警取证」拉取窗口全部报警时，把与本次报警不同根因的独立报警
（如持续 21 小时的出票长稳报警）也单列为 anomaly → 一份报告混多个主题 →
报警行（每 anomaly 一行）点开的是别的主题的报告。契约收紧：
① 被抑制报警取证 b 款：不同根因的新规则/新指标异常严禁写 anomalies，
   只进 evidence 记「旁路发现」，待其自身报警触发时单独分析；
② 异常明细规范（一报一题）：anomalies 只收录与主报警同根因/同次调查
   直接相关的问题，禁止一份报告混入多个不相关问题的异常；
③ 运行时契约：报警行由 result.anomalies 生成、报告由该 run 写出——
   每条报警的摘要必须能在其 run 报告的异常明细中找到（对应关系可验证）。
运行：./.venv/bin/python tests/test_v35_report_topic_integrity.py
"""
import asyncio
import os
import sys
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent import engine
from localagent.db import DB
from localagent.notify import Notifier
from localagent.pipeline import Pipeline

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# ---------- 1. prompt 契约：旁路问题不进 anomalies ----------
check("被抑制报警取证 b 款禁止旁路问题写 anomalies",
      "严禁写入 anomalies" in engine.PROMPT_TEMPLATE
      and "窗口内旁路发现" in engine.PROMPT_TEMPLATE)
check("异常明细规范一报一题存在",
      "一报一题" in engine.PROMPT_TEMPLATE and "旁路发现" in engine.PROMPT_TEMPLATE)
check("旧口径「单独列为新 anomaly」已移除",
      "单独列为新 anomaly" not in engine.PROMPT_TEMPLATE)

ws = tempfile.mkdtemp()


class PCfg:
    workspace = ws
    engines = {}


pr = engine._build_prompt(PCfg, "change-flight-tp 改签出票失败 报警")
check("域路由 prompt 同样携带一报一题纪律", "一报一题" in pr)

# ---------- 2. 运行时契约：报警摘要必须出现在其 run 报告的异常明细中 ----------
read_entry = {"id": "read-g1", "app": "dingtalk", "scope": "read", "enabled": True,
              "feature": "读取群消息", "constraints": {"groups": ["g1"]},
              "alertRules": [{"type": "keyword", "keywords": ["报警"]}]}
write_entry = {"id": "dt-reply", "app": "dingtalk", "scope": "write",
               "feature": "回复分析结论到值班群",
               "constraints": {"groups": ["g1"]}, "enabled": True}


class FakeDing:
    def reply(self, g, t):
        return True


ws2 = tempfile.mkdtemp()
db = DB(os.path.join(ws2, "t.sqlite"))


class RT_cfg:
    workspace = ws2
    agent = {}
    notify = {}
    dingtalk = {"listen_all": True}
    auth_entries = [read_entry, write_entry]
    groups = []
    solutions = []
    mock = True


cfg = RT_cfg()
p = Pipeline(cfg, db, Notifier(cfg, db), FakeDing())
r = asyncio.run(p.process({"msg_id": "v35-a", "group": "g1", "sender": "sunfire",
                           "text": "【报警】flyrp 退票 金额不一致 订单号 91234567890 差异45元 P2",
                           "at_me": False}))
check("异常报警被分析", r.get("handled") and r.get("run_id"), str(r))
run_id = r["run_id"]
rep = db.one("SELECT report_path FROM runs WHERE run_id=?", run_id)
check("报告已写出", rep and rep["report_path"]
      and os.path.exists(os.path.join(ws2, rep["report_path"])), str(rep))
content = open(os.path.join(ws2, rep["report_path"]), encoding="utf-8").read()
alerts = db.q("SELECT * FROM alerts WHERE run_id=?", run_id)
check("报警行由 anomalies 生成", len(alerts) >= 1, str(len(alerts)))
check("每条报警摘要都在其报告异常明细中（链接内容与报警对应）",
      all(a["summary"] in content for a in alerts),
      str([(a["summary"], a["summary"] in content) for a in alerts]))

print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
sys.exit(0)
