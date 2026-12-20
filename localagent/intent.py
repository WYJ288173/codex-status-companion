"""D3 意图分类（设计 §3.1）：路由预判层粗标签 + AI 理解层统一收敛。

预判层：消息采集后、调用 AI 引擎前，纯代码关键词/格式匹配打粗标签
（毫秒级零成本，只看字面读不懂语义）；用途是选取 skill 候选域与
引擎不可用时的兜底（兜底不构成执行依据）。
AI 理解层：分析 run 中 LLM 语义分类（结论 JSON intent 节点），覆盖预判标签。

Q2 已采纳原则（执行判定精确性）：intent.type=execute 需明确动作诉求且
confidence ≥ EXECUTE_CONF_THRESHOLD；未达标一律降级 consult（最差原则：
宁可只回答不执行）。执行类场景少但确定。
"""
import json
import re

EXECUTE_CONF_THRESHOLD = 0.8
FALLBACK_CONF = 0.3

# D3 预判意图 → skill 候选 domain（设计 §3.2）：consult 注入业务咨询类 skill，
# execute 注入取证类 skill；unknown 不启用 domain 过滤（沿用纯关键词选取）。
INTENT_DOMAINS = {"consult": "consult-biz", "execute": "forensics"}

EXECUTE_VERBS = ("订正", "修正", "处理", "修复", "回滚", "关闭", "取消", "审批",
                 "派单", "驳回", "转交", "登记", "创建", "同步", "清理", "上线",
                 "导入", "重试")
ASK_MARKERS = ("为什么", "怎么办", "怎么处理", "什么意思", "什么原因", "什么场景",
               "是否", "是不是", "能不能", "能否", "如何", "支持吗", "支持不",
               "吗?", "吗？", "?", "？", "请教", "请问", "咨询",
               "帮我看看", "看一下", "看下", "帮我查", "查一下")
ID_RE = re.compile(r"\d{10,20}")
ALERT_FORMAT_RE = re.compile(r"^\[\d{4}[/-]\d{2}[/-]\d{2} \d{2}:\d{2}\]")


def pre_classify(text, parsed_alert=None, audit_parsed=None):
    """路由预判层：返回 (label, reason)，label ∈ consult | execute | unknown。
    报警/审计解析命中或报警格式 → execute（判定型处置）；动作动词+单号 → execute；
    问句/求助特征 → consult；均不命中 → unknown（调用方按 consult 保守处理）。"""
    text = text or ""
    if parsed_alert or audit_parsed or ALERT_FORMAT_RE.match(text.strip()):
        return "execute", "报警/审计格式命中（判定型处置）"
    if ID_RE.search(text) and any(v in text for v in EXECUTE_VERBS):
        verbs = [v for v in EXECUTE_VERBS if v in text]
        return "execute", f"动作动词「{verbs[0]}」+单号"
    for a in ASK_MARKERS:
        if a in text:
            return "consult", f"问句特征「{a}」"
    return "unknown", "无显著字面特征（按 consult 保守）"


def finalize_intent(ai_intent, pre_label=None, pre_reason=""):
    """统一收敛（Q2 精确性原则落地）：
    - AI intent 节点优先；type=execute 且 confidence ≥ 0.8 才保留 execute，
      未达标降级 consult 并落 downgraded 标记（最差原则：宁可只回答不执行）；
    - 引擎无 intent 节点（不可用/失败/旧结果）→ 回退预判标签，标 FALLBACK_CONF
      低置信与 source=pre_classify_fallback——兜底标签永不构成执行依据
      （执行链触发依据是分析结论+方案匹配+授权，不是意图标签）。
    返回 (intent_type, intent_json)。"""
    if isinstance(ai_intent, dict) and ai_intent.get("type") in ("consult", "execute"):
        out = dict(ai_intent)
        try:
            conf = float(ai_intent.get("confidence", 0))
        except (TypeError, ValueError):
            conf = 0.0
        out["confidence"] = round(conf, 2)
        if ai_intent["type"] == "execute" and conf < EXECUTE_CONF_THRESHOLD:
            out["downgraded"] = "低置信执行判定，按最差原则降级 consult（宁可只回答不执行）"
            out["type"] = "consult"
        if pre_label:
            out.setdefault("pre_type", pre_label)
        return out["type"], json.dumps(out, ensure_ascii=False)
    label = pre_label if pre_label in ("consult", "execute") else "consult"
    out = {"type": label, "confidence": FALLBACK_CONF,
           "source": "pre_classify_fallback",
           "reason": pre_reason or "引擎未产出 intent 节点，回退预判层低置信（不构成执行依据）"}
    return out["type"], json.dumps(out, ensure_ascii=False)


def intent_of(row):
    """读取 messages 行的 intent_json（兼容 NULL/损坏/dict），返回 dict 或 None。"""
    if row is None:
        return None
    if isinstance(row, dict):
        raw = row.get("intent_json")
    else:
        try:
            raw = row["intent_json"]
        except (KeyError, IndexError, TypeError):
            return None
    if not raw:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return None
