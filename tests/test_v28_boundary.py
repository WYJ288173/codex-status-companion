"""V28 回归（用户指令 B 三条重优化）：消息中枢两大分类边界与开发需求意图闸。
覆盖：钉群消息（@我+报警）与私聊消息（一对一单聊）分类——PRIVATE_FILTER 纯化后
@我群消息不进私聊视图、/inbox tabs 与筛选、/private 307 重定向、/private/conv
拒绝非一对一私聊会话、action_href @我入口回钉群分类、collect source 过滤、
导航收敛（去私聊收件箱）、/api/dev_request/create 意图闸（通知类/外部域拒绝）。
运行：./.venv/bin/python tests/test_v28_boundary.py
"""
import asyncio
import inspect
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


class FakeReq:
    def __init__(self, payload):
        self._p = payload

    async def json(self):
        return self._p


async def main():
    from localagent import configsync
    from localagent import inbox as ib
    ws = os.path.join(REPO, "tmp", "v28_ws")
    if os.path.exists(ws):
        shutil.rmtree(ws)
    os.makedirs(os.path.join(ws, "config"), exist_ok=True)
    os.makedirs(os.path.join(ws, "reports"), exist_ok=True)
    for f in ("agent.yaml", "auth_list.yaml", "solutions.yaml",
              "skill_policy.yaml", "reply_policy.yaml"):
        shutil.copy(os.path.join(REPO, "workspace", "config", f),
                    os.path.join(ws, "config", f))
    import yaml as _y
    ap = os.path.join(ws, "config", "agent.yaml")
    ad = _y.safe_load(open(ap)) or {}
    ad.setdefault("dingtalk", {})["listen_all"] = True
    ad.setdefault("notify", {})["aggregate_minutes"] = 0
    _y.safe_dump(ad, open(ap, "w"), allow_unicode=True, sort_keys=False)
    configsync.save_groups(ws, [
        {"name": "答疑群", "mode": "at_me", "id": "", "enabled": True},
        {"name": "底座测试群", "mode": "alert", "id": "cidA1", "enabled": True},
    ])
    os.environ["LOCALAGENT_WORKSPACE"] = ws
    from localagent.main import bootstrap
    app = bootstrap()
    db = app.db
    cfg = app.cfg

    # ---------- 0. 造数据：@我群消息 / 报警群消息 / 一对一私聊 ----------
    r1 = await app.pipeline.process({"msg_id": "v28-at1", "group": "答疑群",
                                     "sender": "同事甲",
                                     "text": "请分析下订单 826126067190 的改签状态",
                                     "at_me": True})
    check("@我消息分析成功", r1.get("handled") is True and r1.get("run_id"), str(r1))
    r2 = await app.pipeline.process({"msg_id": "v28-al1", "group": "底座测试群",
                                     "sender": "机器人",
                                     "text": "改签底座告警：订单 9985903660001 验价失败",
                                     "at_me": False})
    check("报警消息分析成功", r2.get("handled") is True and r2.get("run_id"), str(r2))
    r3 = await app.pipeline.process({"msg_id": "v28-pv1", "group": "私聊:张三",
                                     "sender": "张三",
                                     "text": "帮我查一下订单9985903660002改签为什么失败",
                                     "at_me": True, "conv_type": "private",
                                     "conv_id": "cidP1", "reply_target": "user-z1"})
    check("私聊消息分析成功", r3.get("handled") is True and r3.get("run_id"), str(r3))

    # ---------- 1. collect source 过滤（消息中枢两大分类） ----------
    items_all, _ = ib.collect(db, cfg)
    srcs = {it["source"] for it in items_all}
    check("全量视图三类来源齐备", srcs == {"at_me", "alert", "private"}, str(srcs))
    items_grp, _ = ib.collect(db, cfg, source="group")
    check("钉群分类=at_me+alert（不含私聊）",
          {it["source"] for it in items_grp} == {"at_me", "alert"},
          str({it["source"] for it in items_grp}))
    items_pv, _ = ib.collect(db, cfg, source="private")
    check("私聊分类仅一对一单聊",
          {it["source"] for it in items_pv} == {"private"} and
          all(it["msg"]["conversation_type"] == "private" for it in items_pv),
          str({it["source"] for it in items_pv}))
    at_me_item = next(it for it in items_all if it["source"] == "at_me")
    check("V28 边界：@我群消息 source=at_me 而非 private",
          at_me_item["msg"]["conversation_type"] != "private")

    # ---------- 2. action_href 分类入口 ----------
    # @我消息真实状态多为 pending_reply（先命中回复工作台）；闭环态走钉群分类入口
    at_me_item = next(it for it in items_all if it["source"] == "at_me")
    href, txt = ib.action_href(at_me_item)
    check("@我消息待回复态入口=待回复工作台", href == "/replies", f"{href}|{txt}")
    href, txt = ib.action_href({"state": "no_problem", "source": "at_me",
                                 "msg": at_me_item["msg"], "run": at_me_item["run"]})
    check("@我消息闭环态入口回钉群分类",
          href == "/inbox?source=group" and txt == "去钉群分类", f"{href}|{txt}")
    href, txt = ib.action_href({"state": "alert_pending", "source": "at_me",
                                "msg": at_me_item["msg"], "run": at_me_item["run"]})
    check("@我消息待处理态入口=报警中心", href == "/alerts", f"{href}|{txt}")
    pv_item = next(it for it in items_all if it["source"] == "private")
    href2, _ = ib.action_href(pv_item)
    check("私聊消息待回复态入口=待回复工作台", href2 == "/replies", href2)
    href2, _ = ib.action_href({"state": "no_problem", "source": "private",
                               "msg": pv_item["msg"], "run": pv_item["run"]})
    check("私聊消息闭环态入口钻会话详情",
          href2.startswith("/private/conv?sess="), href2)

    # ---------- 3. /inbox 页面渲染 ----------
    from localagent import webapp
    w = webapp.build_app(app)
    routes = {getattr(rt, "path", ""): rt for rt in w.routes}

    def html_of(path, **kw):
        j = routes[path].endpoint(**kw)
        if inspect.isawaitable(j):
            j = asyncio.get_event_loop().run_until_complete(j)
        return j.body.decode()

    h = html_of("/inbox")
    check("分类 tabs 渲染（全部/钉群消息/私聊消息）",
          "全部" in h and "钉群消息" in h and "私聊消息" in h)
    check("筛选下拉含分类语义", "钉群（@我+报警）" in h and "私聊（一对一）" in h
          and "钉群·仅@我" in h and "钉群·仅报警" in h)
    check("全部视图三类消息齐备", "答疑群@我" in h and "报警·底座测试群" in h
          and "私聊·张三" in h)
    h = html_of("/inbox", source="group")
    check("钉群分类渲染 @我与报警", "答疑群@我" in h and "报警·底座测试群" in h
          and "张三" not in h)
    check("钉群分类含 @我徽标", ">@我</span>" in h and ">报警</span>" in h)
    h = html_of("/inbox", source="at_me")
    check("仅@我子集筛选", "答疑群@我" in h and "底座测试群" not in h)
    h = html_of("/inbox", source="alert")
    check("仅报警子集筛选", "报警·底座测试群" in h and "答疑群" not in h)

    # ---------- 4. 私聊分类（会话聚合）+ @我不入私聊 ----------
    h = html_of("/inbox", source="private")
    check("私聊分类标题与采集说明", "消息中枢 · 私聊消息" in h and "一对一单聊" in h)
    check("V28 边界：@我群会话不进私聊分类", "同事甲" not in h and "答疑群" not in h)
    check("私聊会话卡片渲染", "张三" in h and "私聊:张三" not in h)

    # ---------- 5. /private 重定向与 /private/conv 边界 ----------
    red = routes["/private"].endpoint()
    check("/private 307 重定向", getattr(red, "status_code", None) == 307
          and "/inbox?source=private" in (red.headers.get("location") or ""))
    h = html_of("/private/conv", sess="答疑群")
    check("/private/conv 拒绝钉群会话", "非一对一私聊会话" in h
          and "/inbox?source=group" in h)
    h = html_of("/private/conv")
    check("/private/conv 缺参报错", "缺少会话参数" in h)
    h = html_of("/private/conv", sess="私聊:张三")
    check("一对一私聊会话正常钻入", "张三" in h and "改签为什么失败" in h)

    # ---------- 6. 导航收敛 ----------
    check("导航无独立私聊收件箱入口", "/private\">" not in h and
          "私聊收件箱" not in h)

    # ---------- 7. 开发需求意图闸（API 层） ----------
    # 通知类：normal=True
    run_n = "run-v28-normal"
    rel = "reports/run-v28-normal.md"
    open(os.path.join(ws, rel), "w").write("# t")
    open(os.path.join(ws, rel[:-3] + ".json"), "w").write(json.dumps(
        {"normal": True, "summary": "正常", "conclusion": "无问题", "suggestions": []},
        ensure_ascii=False))
    db.insert("runs", run_id=run_n, task_id="t", trigger_type="dingtalk",
              source="底座测试群", status="success", engine="mock-qoder",
              engine_version="1.0", started_at="2026-12-21 10:00:00",
              finished_at="2026-12-21 10:02:00", report_path=rel, error_msg=None,
              source_text="正常通知")
    j = await routes["/api/dev_request/create"].endpoint(FakeReq({"run_id": run_n}))
    check("通知类 run（normal=True）拒绝登记", "不满足登记技术需求条件" in (j.get("error") or ""),
          str(j))
    # 外部域：normal=False 但建议无 tech_requirement
    run_x = "run-v28-ext"
    rel2 = "reports/run-v28-ext.md"
    open(os.path.join(ws, rel2), "w").write("# t")
    open(os.path.join(ws, rel2[:-3] + ".json"), "w").write(json.dumps(
        {"normal": False, "summary": "外部域", "conclusion": "非本域问题",
         "suggestions": [{"app": "外部", "feature": "f", "action_type": "manual_follow",
                          "action": "人工跟进"}]}, ensure_ascii=False))
    db.insert("runs", run_id=run_x, task_id="t", trigger_type="dingtalk",
              source="底座测试群", status="success", engine="mock-qoder",
              engine_version="1.0", started_at="2026-12-21 10:00:00",
              finished_at="2026-12-21 10:02:00", report_path=rel2, error_msg=None,
              source_text="外部域通知")
    j = await routes["/api/dev_request/create"].endpoint(FakeReq({"run_id": run_x}))
    check("外部域 run（无 tech_requirement）拒绝登记",
          "不含本域技术需求" in (j.get("error") or ""), str(j))
    check("两被拒 run 零草稿落库", db.one(
        "SELECT COUNT(*) c FROM dev_requests WHERE source_run_id IN "
        "(?, ?)", run_n, run_x)["c"] == 0)
    # 报警中心展示闸：通知类 run 不渲染按钮（占位符说明）
    h = html_of("/alerts")
    check("报警中心通知类 run 无登记按钮（占位提示）",
          "仅判定有问题且建议含本域技术需求的 run 可登记" in h
          and "devReq('" + run_n + "')" not in h)

    print(f"\nOK {sum(1 for _, ok in PASS if ok)}/{len(PASS)} 项全部通过")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
