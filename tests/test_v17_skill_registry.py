"""V5 批次一回归（PRD-V5 项 1/3/4 + 模式 A）：skill 注册表与策略、宠物窗自愈、
统一分页组件、/skills 页面接线、分析输出契约 skills_used 与只读 skill 注入。
运行：./.venv/bin/python tests/test_v17_skill_registry.py
"""
import os
import sys
import tempfile

os.environ.setdefault("LOCALAGENT_MOCK", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent import skillregistry as sreg
from localagent.db import DB

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def make_skill_dir(root):
    d = os.path.join(root, "skills")
    os.makedirs(os.path.join(d, "flyeye-log-query"), exist_ok=True)
    os.makedirs(os.path.join(d, "aone-requirement-create"), exist_ok=True)
    os.makedirs(os.path.join(d, "plain-dir-no-md"), exist_ok=True)
    os.makedirs(os.path.join(d, "broken-front"), exist_ok=True)
    open(os.path.join(d, "flyeye-log-query", "SKILL.md"), "w").write(
        "---\nname: flyeye-log-query\ndescription: 按订单号或鹰眼ID查询 FlyEye 日志，取 ERROR/WARN 与上下文\n---\n# 查日志\n")
    open(os.path.join(d, "aone-requirement-create", "SKILL.md"), "w").write(
        '---\nname: aone-requirement-create\ndescription: Use when 在 Aone 创建需求工作项，触发词：建需求\n---\n# 建需求\n')
    open(os.path.join(d, "broken-front", "SKILL.md"), "w").write("no frontmatter here\n")
    return d


class FakeCfg:
    def __init__(self, ws):
        self.workspace = ws


def main():
    root = tempfile.mkdtemp()
    skill_dir = make_skill_dir(root)
    ws = os.path.join(root, "ws")
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)

    # ---------- 1. scan：frontmatter 解析 / 容错 / 排序 ----------
    skills = sreg.scan(skill_dir, force=True)
    names = [s["name"] for s in skills]
    check("scan 解析 frontmatter 并排序（无 frontmatter 回退目录名）",
          names == ["aone-requirement-create", "broken-front", "flyeye-log-query"], str(names))
    check("scan 跳过无 SKILL.md 目录", len(skills) == 3, str(len(skills)))
    check("scan 保留路径与描述", skills[0]["path"].endswith("SKILL.md") and "Aone" in skills[0]["description"])
    check("scan 缓存命中（同一目录 mtime 不变）", sreg.scan(skill_dir) is skills)
    new_dir = os.path.join(skill_dir, "new-skill")
    os.makedirs(new_dir, exist_ok=True)
    open(os.path.join(new_dir, "SKILL.md"), "w").write("---\nname: new-skill\ndescription: 测试新增\n---\n")
    check("scan force 重扫可见新增 skill",
          any(s["name"] == "new-skill" for s in sreg.scan(skill_dir, force=True)))

    # ---------- 2. 策略加载与风险分级 ----------
    pol_path = os.path.join(ws, "config", "skill_policy.yaml")
    open(pol_path, "w").write(
        "defaults:\n  unknown_risk: write\nskills:\n"
        "  flyeye-log-query: {risk: read}\n"
        "  aone-requirement-create: {risk: write, confirm: pending_confirm}\n")
    pol = sreg.load_policy(FakeCfg(ws))
    check("load_policy 读到登记表", pol["_file_exists"] and len(pol["skills"]) == 2)
    check("risk_of 登记为 read", sreg.risk_of("flyeye-log-query", pol) == ("read", True))
    check("risk_of 登记为 write", sreg.risk_of("aone-requirement-create", pol) == ("write", True))
    check("risk_of 未登记默认 write（拒绝自动调用）",
          sreg.risk_of("some-unknown-skill", pol) == ("write", False))

    empty_ws = os.path.join(root, "ws_empty")
    os.makedirs(os.path.join(empty_ws, "config"), exist_ok=True)
    pol2 = sreg.load_policy(FakeCfg(empty_ws))
    check("策略文件缺失时默认策略生效",
          not pol2["_file_exists"] and sreg.risk_of("x", pol2) == ("write", False))

    # ---------- 3. search：只返回登记为 read 的命中 ----------
    hits = sreg.search(["日志", "flyeye"], skill_dir=skill_dir, policy=pol)
    check("search 命中 read skill", [h["name"] for h in hits] == ["flyeye-log-query"], str(hits))
    check("search 不返回 write/未登记 skill",
          sreg.search(["需求", "Aone"], skill_dir=skill_dir, policy=pol) == [])
    check("search 无关键词命中返回空", sreg.search(["zzz"], skill_dir=skill_dir, policy=pol) == [])

    # ---------- 4. grouped 分组 ----------
    flat = {s["name"]: g for g, items in sreg.grouped(
        [{"name": "change-refund-x", "description": "", "dir": "", "path": ""},
         {"name": "aone-y", "description": "", "dir": "", "path": ""},
         {"name": "zzz-other", "description": "", "dir": "", "path": ""}]) for s in items}
    check("grouped 前缀归组正确", flat == {"change-refund-x": "退改开发套件", "aone-y": "Aone 协作",
                                        "zzz-other": "其他"}, str(flat))

    # ---------- 5. policy_summary（/skills 页数据源） ----------
    db = DB(os.path.join(root, "t.sqlite"))
    db.set_state("skill_config_warnings", "3")
    data = sreg.policy_summary(FakeCfg(ws), db)
    check("policy_summary 汇总总数与登记数",
          data["total"] >= 3 and data["policy_registered"] >= 2
          and data["risk_map"]["aone-requirement-create"] == ("write", True), str(data["total"]))
    check("policy_summary 透出引擎 skill 配置告警", data["skill_warnings"] == 3)
    db.set_state("skill_config_warnings", "")
    check("policy_summary 无告警时为 None",
          sreg.policy_summary(FakeCfg(ws), db)["skill_warnings"] is None)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
