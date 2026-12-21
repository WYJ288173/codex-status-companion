"""V5 批次一回归（二）：宠物窗加载自愈、统一分页组件、/skills 页与 skills_used 接线、
分析 prompt 只读 skill 注入（模式 A）。
运行：./.venv/bin/python tests/test_v18_v5_batch1.py
"""
import os
import sys
import tempfile

os.environ.setdefault("LOCALAGENT_MOCK", "1")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from localagent import skillregistry as sreg
from localagent.engine import _skill_hints
from localagent.webapp import _pager

PASS = []


def check(name, cond, detail=""):
    PASS.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" | {detail}" if detail and not cond else ""))
    if not cond:
        sys.exit(1)


REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SRC_PET = open(os.path.join(REPO, "localagent", "pet.py"), encoding="utf-8").read()
SRC_WEB = open(os.path.join(REPO, "localagent", "webapp.py"), encoding="utf-8").read()
SRC_ENG = open(os.path.join(REPO, "localagent", "engine.py"), encoding="utf-8").read()
SRC_REP = open(os.path.join(REPO, "localagent", "reports.py"), encoding="utf-8").read()


def main():
    # ---------- 1. 宠物窗自愈（PRD V5 #1） ----------
    check("pet onload 恢复图片隐藏状态点", "img.onload" in SRC_PET and "el('dot').style.display='none'" in SRC_PET)
    check("pet onerror 带定时重试而非永久降级",
          "retryTimer" in SRC_PET and "setTimeout" in SRC_PET
          and "img.style.display='none';el('dot').style.display='block'" in SRC_PET)
    check("pet 重试带 cache-buster 绕过失败缓存", "?t='+Date.now()" in SRC_PET)
    check("pet 状态切换走 setImg", "curStatus=st; setImg(st)" in SRC_PET)

    # ---------- 2. 统一分页组件（PRD V5 #3） ----------
    html = _pager("/history", {"days": 7, "trigger": "dingtalk_alert", "status_f": "",
                               "source": "", "show_test": 0}, 505, 50, 5)
    check("pager 常驻显示总数与页码", "共 505 条 · 第 5/11 页" in html, html[:120])
    check("pager 页码条含首末页/当前页加粗/省略号",
          "«首页" in html and "末页»" in html and "<b style='color:#e6edf3'>[5]</b>" in html
          and html.count("…") >= 2)
    check("pager 筛选参数透传", "days=7" in html and "trigger=dingtalk_alert" in html
          and "status_f" not in html)
    check("pager 跳页表单携带隐藏参数",
          "<form method='get' action='/history'" in html and "name='days'" in html
          and "name='page_n'" in html)
    check("pager 每页条数切换保留参数", "per=20" in html and "per=100" in html
          and "page_n=1" in html)
    single = _pager("/replies", {}, 5, 20, 1)
    check("pager 单页时常驻计数且无翻页链接",
          "共 5 条 · 第 1/1 页" in single and "首页" not in single)
    cur = _pager("/alerts", {"range": "today"}, 45, 10, 5, page_field="msg_page", per_field="msg_per")
    check("pager 自定义字段名生效", "msg_page=4" in cur and "msg_per=" in cur)

    # ---------- 3. 三页接线（源码断言） ----------
    check("导航含 Skill 名单入口", "<a href=\"/skills\">Skill 名单</a>" in SRC_WEB)
    check("/history 接入统一分页", '_pager("/history"' in SRC_WEB
          and 'per: str = "50"' in SRC_WEB)
    check("/alerts 消息清单接入统一分页",
          '_pager("/alerts"' in SRC_WEB and "page_field=\"msg_page\"" in SRC_WEB
          and "msg_per" in SRC_WEB)
    check("/replies 从 LIMIT 截断改为分页", '_pager("/replies"' in SRC_WEB
          and "LIMIT 200" not in SRC_WEB.split("def replies_workbench")[1][:1500])
    check("/skills 路由与名单渲染存在", "本机 Skill 名单" in SRC_WEB
          and "未登记 · 默认拒绝" in SRC_WEB and "分析链路引用" in SRC_WEB)
    check("run 详情展示 skills_used", "本次分析使用的 Skill" in SRC_WEB)

    # ---------- 4. 模式 A：输出契约与 prompt 注入 ----------
    check("引擎输出契约含 skills_used", '"skills_used": [str' in SRC_ENG)
    check("报告 JSON 落盘 skills_used", '"skills_used": result.get' in SRC_REP)

    root = tempfile.mkdtemp()
    skill_dir = os.path.join(root, "skills")
    os.makedirs(os.path.join(skill_dir, "flyeye-log-query"), exist_ok=True)
    open(os.path.join(skill_dir, "flyeye-log-query", "SKILL.md"), "w").write(
        "---\nname: flyeye-log-query\ndescription: 按订单号或鹰眼ID查询 FlyEye 日志\n---\n")
    os.makedirs(os.path.join(skill_dir, "aone-requirement-create"), exist_ok=True)
    open(os.path.join(skill_dir, "aone-requirement-create", "SKILL.md"), "w").write(
        "---\nname: aone-requirement-create\ndescription: 在 Aone 创建需求工作项\n---\n")

    class FakeCfg:
        def __init__(self, ws):
            self.workspace = ws

    ws1 = os.path.join(root, "ws1")
    os.makedirs(os.path.join(ws1, "config"), exist_ok=True)
    open(os.path.join(ws1, "config", "skill_policy.yaml"), "w").write(
        "skills:\n  flyeye-log-query: {risk: read}\n")

    sreg.SKILL_DIR = skill_dir
    hint = _skill_hints(FakeCfg(ws1), "改签验价失败报警 订单9985903664559，请查日志")
    check("模式 A 注入命中的只读 skill",
          "flyeye-log-query" in hint and "本次可用只读 skill 补充" in hint, hint[:200])
    check("模式 A 不注入未登记（默认拒绝）skill",
          "aone-requirement-create" not in hint)
    check("模式 A 注入段要求登记 skills_used", "skills_used" in hint)

    ws2 = os.path.join(root, "ws2")
    os.makedirs(os.path.join(ws2, "config"), exist_ok=True)
    check("策略文件缺失时零注入（存量行为不变）",
          _skill_hints(FakeCfg(ws2), "改签验价失败报警") == "")
    check("关键词无命中时零注入",
          _skill_hints(FakeCfg(ws1), "zzz 不相关内容") == "")

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
