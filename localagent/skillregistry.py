"""Skill 注册表（PRD V5 #4 / 技术方案 V2 §2.2.1）。

把本机 skill 库（~/.qoder/skills/*/SKILL.md 的 frontmatter）变成 LocalAgent
可用的结构化注册表：/skills 名单页的数据源，也是后续 skillrunner 调用前的
名称与风险校验入口。零网络：只读本机目录；目录 mtime 变化才重扫（刷新页面即更新）。

风险分级来自 workspace/config/skill_policy.yaml；未登记的 skill 一律按 write
处理（默认拒绝自动调用），风险边界由本地策略文件提供而非引擎权限模式。
"""
import os
import re

SKILL_DIR = os.path.expanduser("~/.qoder/skills")
POLICY_FILE = "skill_policy.yaml"
_FRONT_RE = re.compile(r"\A---\s*\n(.*?)\n---", re.S)

_cache = {"key": None, "skills": []}


def _parse_frontmatter(text):
    m = _FRONT_RE.match(text)
    if not m:
        return {}
    import yaml
    try:
        d = yaml.safe_load(m.group(1))
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def scan(skill_dir=None, force=False):
    """返回注册表 [{name, description, dir, path}]，按 name 排序。"""
    d = skill_dir or SKILL_DIR
    try:
        mtime = os.path.getmtime(d)
    except Exception:
        _cache.update(key=None, skills=[])
        return []
    key = (d, mtime)
    if not force and _cache["key"] == key and _cache["skills"]:
        return _cache["skills"]
    out = []
    try:
        entries = sorted(os.listdir(d))
    except Exception:
        return []
    for e in entries:
        p = os.path.join(d, e, "SKILL.md")
        if not os.path.isfile(p):
            continue
        try:
            # 只读前 8KB：frontmatter 在文件头部（渐进披露，与 AAIF Skill 规范一致）
            fm = _parse_frontmatter(open(p, encoding="utf-8", errors="ignore").read(8192))
        except Exception:
            continue
        out.append({"name": str(fm.get("name") or e),
                    "description": str(fm.get("description") or "").strip(),
                    "dir": e, "path": p})
    out.sort(key=lambda x: x["name"])
    _cache.update(key=key, skills=out)
    return out


def load_policy(cfg):
    """读 skill_policy.yaml：{defaults:{unknown_risk}, skills:{name:{risk,confirm}}}。"""
    import yaml
    p = os.path.join(cfg.workspace, "config", POLICY_FILE)
    try:
        d = yaml.safe_load(open(p, encoding="utf-8")) or {}
    except Exception:
        d = {}
    defaults = d.get("defaults") or {}
    if "unknown_risk" not in defaults:
        defaults["unknown_risk"] = "write"
    skills = d.get("skills") or {}
    if not isinstance(skills, dict):
        skills = {}
    return {"defaults": defaults, "skills": skills,
            "_file_exists": os.path.isfile(p)}


def risk_of(skill_name, policy):
    """返回 (risk, registered)。未登记 skill 按 defaults.unknown_risk（write）处理。"""
    ent = policy["skills"].get(skill_name)
    if isinstance(ent, dict) and ent.get("risk") in ("read", "write"):
        return ent["risk"], True
    return policy["defaults"]["unknown_risk"], False


def domain_of(skill_name, policy):
    """返回 skill 的 domain 标签（策略可选字段，如 consult-biz / forensics），未标注为 None。"""
    ent = (policy or {}).get("skills", {}).get(skill_name)
    if isinstance(ent, dict) and ent.get("domain"):
        return str(ent["domain"])
    return None


def search(keywords, skill_dir=None, policy=None, limit=3, risk="read", domain=None):
    """按关键词检索 description 命中的 skill。只返回策略中登记为指定风险的 skill
    （未登记一律不注入 prompt，与 unknown_risk=write 的默认拒绝一致）。
    domain 给定时（D3 预判意图驱动，设计 §3.2）：domain 标签匹配者优先，未打标签
    skill 沿用关键词选取参与，其他 domain 标签的 skill 过滤出局。"""
    pool = scan(skill_dir)
    pol = policy or {"defaults": {"unknown_risk": "write"}, "skills": {}}
    pool = [s for s in pool if risk_of(s["name"], pol) == (risk, True)]
    if domain:
        pool = ([s for s in pool if domain_of(s["name"], pol) == domain]
                + [s for s in pool if domain_of(s["name"], pol) is None])
    hits = []
    for s in pool:
        text = (s["name"] + " " + s["description"]).lower()
        if any(k.lower() in text for k in keywords if k):
            hits.append(s)
    return hits[:limit]


GROUPS = (
    ("退改开发套件", ("change-refund-",)),
    ("Aone 协作", ("aone-",)),
    ("改签 / 退票域", ("change-flight-", "refund-", "flightchange-", "flight-refund-")),
    ("平台与中间件", ("ateye", "ali-", "sunfire", "dws", "kqs", "flyeye", "jarvis", "tickets", "port-")),
    ("知识与文档", ("yuque", "kb", "knowledge", "sync-specs", "docx", "pdf", "pptx", "xlsx",
                    "notion", "remotion", "deepinsight")),
    ("记忆与通用", ("memory", "find-skills", "agent-", "create-", "skill-", "hook-", "loop", "run",
                    "review", "workflow", "security", "log-analyzer", "change-log", "distill", "wl")),
)


def grouped(skills):
    """按名称前缀分组，返回 [(组名, [skill...])]，未命中归入「其他」。"""
    buckets = {g: [] for g, _ in GROUPS}
    buckets["其他"] = []
    for s in skills:
        for g, prefixes in GROUPS:
            if any(s["name"].startswith(p) or s["dir"].startswith(p) for p in prefixes):
                buckets[g].append(s)
                break
        else:
            buckets["其他"].append(s)
    return [(g, buckets[g]) for g, _ in GROUPS if buckets[g]] + (
        [("其他", buckets["其他"])] if buckets["其他"] else [])


def policy_summary(cfg, db=None):
    """/skills 页数据组装：注册表 + 风险策略 + 引擎侧 skill 配置告警。"""
    skills = scan()
    policy = load_policy(cfg)
    risk_map = {s["name"]: risk_of(s["name"], policy) for s in skills}
    out = {"total": len(skills), "groups": grouped(skills), "risk_map": risk_map,
           "policy_registered": sum(1 for _, reg in risk_map.values() if reg),
           "policy_file": policy["_file_exists"],
           "skill_warnings": None}
    if db is not None:
        v = db.get_state("skill_config_warnings", "")
        out["skill_warnings"] = int(v) if str(v).isdigit() and v != "" else None
    return out
