import json
import os
import re
import resource
import threading

from fastapi import BackgroundTasks, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse, FileResponse

from .db import now

LAYOUT = """<!doctype html><html><head><meta charset="utf-8"><title>LocalAgent</title>
<style>
body{font-family:-apple-system,'PingFang SC',sans-serif;margin:0;background:#0f1417;color:#e6edf3}
header{padding:14px 24px;background:#161d21;border-bottom:1px solid #22303a;display:flex;gap:18px;align-items:center}
header a{color:#7ee7b0;text-decoration:none;font-size:14px}
header .badge{background:#f59e0b;color:#111;border-radius:10px;padding:2px 8px;font-size:12px}
main{padding:24px;max-width:960px;margin:0 auto}
.card{background:#161d21;border:1px solid #22303a;border-radius:10px;padding:16px;margin-bottom:16px}
table{width:100%;border-collapse:collapse;font-size:13px}
td,th{padding:6px 8px;border-bottom:1px solid #22303a;text-align:left;vertical-align:top}
.ok{color:#7ee7b0}.warn{color:#f59e0b}.err{color:#f87171}
button{background:#00c16a;border:0;color:#06281a;border-radius:6px;padding:4px 10px;cursor:pointer;font-size:12px}
button.gray{background:#374151;color:#e6edf3}
button.red{background:#f87171;color:#111}
button:disabled{opacity:.45;cursor:default}
h2{font-size:16px;margin:0 0 12px}
pre{white-space:pre-wrap;font-size:12px;color:#9fb3c0}
input,select{background:#0f1417;color:#e6edf3;border:1px solid #22303a;border-radius:6px;padding:4px 8px;font-size:12px}
</style></head><body><header>
<b style="color:#00c16a">●</b> <b>LocalAgent 管理页面</b>
<a href="/">状态</a><a href="/inbox">消息中枢</a><a href="/history">历史记录</a><a href="/alerts">报警中心 {badge}</a>
<a href="/replies">待回复工作台</a><a href="/dev">开发需求</a><a href="/skills">Skill 名单</a>
<a href="/reports">报告</a><a href="/authlist">授权清单</a><a href="/solutions">方案库</a><a href="/tools">工具库</a><a href="/groups">钉群配置</a><a href="/audit">审计日志</a><a href="/storage">存储管理</a>
</header><main>{body}</main><script>
async function ignoreAll(kind,button,count){
const label=kind==='alerts'?'待确认报警':'待回复';
if(!confirm('忽略全部 '+count+' 条'+label+'？覆盖所有时间和筛选条件，历史记录保留。'))return;
const original=button.textContent;button.disabled=true;button.textContent='正在忽略…';
try{const r=await fetch('/api/'+kind+'/ignore_all',{method:'POST'});
if(!r.ok)throw new Error('HTTP '+r.status);const j=await r.json();
if(j.error)throw new Error(j.error);alert('已忽略 '+j.count+' 条'+label);location.reload();
}catch(e){alert('忽略失败：'+e.message);button.disabled=false;button.textContent=original;}}
</script></body></html>"""

TEST_FILTER = "(r.trigger_type IS NULL OR r.trigger_type != 'simulate')"

from .correlate import alert_time_of  # noqa: E402  预警时间解析（优先正文字段）


def _private_retention(cfg):
    st = cfg.agent.get("storage", {})
    return int(st.get("private_ignored_days", 30)), int(st.get("private_replied_days", 90))


def _dev_draft(db, cfg, run_id):
    """由分析 run 结论生成 Aone 需求草稿（PRD V5 #2 Phase 1）：现象/根因/影响/证据，
    纯本地组装零外部调用。返回 (title, markdown) 或 None。"""
    run = db.one("SELECT run_id, report_path, source_text, source, started_at FROM runs "
                 "WHERE run_id=?", run_id)
    if run is None:
        return None
    alerts = db.q("SELECT severity, summary FROM alerts WHERE run_id=? "
                  "ORDER BY created_at", run_id)
    rep = None
    if run["report_path"]:
        try:
            rep = json.load(open(os.path.join(cfg.workspace, run["report_path"][:-3] + ".json"),
                                 encoding="utf-8"))
        except Exception:
            rep = None
    rep = rep or {}
    summary = rep.get("summary") or (alerts[0]["summary"] if alerts else
                                     (run["source_text"] or "")[:60])
    title = (f"[技术需求] {summary}" + (f"（{run['source']}）" if run["source"] else ""))[:90]
    lines = ["## 现象"]
    if alerts:
        lines += [f"- [{a['severity']}] {a['summary']}" for a in alerts[:5]]
    else:
        lines.append((run["source_text"] or "")[:500])
    lines.append("\n## 根因（分析结论）")
    lines.append(rep.get("conclusion") or summary)
    lines.append("\n## 影响范围")
    anom = rep.get("anomalies") or []
    lines += ([f"- [{a.get('severity')}] {a.get('summary')}" for a in anom[:8]]
              or ["- 见分析报告"])
    lines.append("\n## 证据摘录")
    lines += [f"- 【{e.get('action')}】{e.get('finding')}（{e.get('source_ref', '')}）"
              for e in (rep.get("evidence") or [])[:6]] or ["- 无取证记录"]
    lines.append(f"\n来源：LocalAgent 分析报告 {run_id}（{run['started_at']}）")
    return title, "\n".join(lines)


# 模式 C（PRD V5 #2 Phase 2 / Q2 决策）：退改开发套件四步编排，每步暂停等确认。
# 止步于「计划就绪」，不碰业务代码；branch 步为 write，独立走 auth_exec 授权。
SUITE_STEPS = [
    ("brainstorm", "change-refund-tech-brainstorm", "read", "影响评估"),
    ("design", "change-refund-tech-design", "read", "技术方案"),
    ("branch", "change-refund-branch-prep", "write", "开发分支"),
    ("plan", "change-refund-plan-writing", "read", "实施计划"),
]
# plan 双写 n（planning/planned），不能用简单 key+ed/+ing 拼接
_SUITE_DONE = {"brainstorm": "brainstormed", "design": "designed",
               "branch": "branched", "plan": "planned"}
_SUITE_ING = {"brainstorm": "brainstorming", "design": "designing",
              "branch": "branching", "plan": "planning"}


def _suite_next_step(current_step):
    """由 current_step 推导下一步（返回 SUITE_STEPS 元组或 None）。
    done/suite_ready → brainstorm；<step>ed → 下一步；planned → None（计划就绪）。"""
    if current_step in (None, "", "done", "suite_ready", "suite_failed"):
        return SUITE_STEPS[0]
    if current_step.endswith("ing"):  # 执行中不允许再推进
        return None
    for i, (key, _skill, _risk, _name) in enumerate(SUITE_STEPS):
        if current_step == _done_state(key):
            return SUITE_STEPS[i + 1] if i + 1 < len(SUITE_STEPS) else None
    return None


def _done_state(key):
    return _SUITE_DONE.get(key, key + "ed")


def _ing_state(key):
    return _SUITE_ING.get(key, key + "ing")


def _suite_instruction(key, req):
    """四步任务指令（产物逐级传递：需求 → handoff → 方案 → 分支 → 计划）。"""
    base = (f"需求标题：{req['title']}\n需求描述：\n{req['draft_md'] or ''}\n"
            f"Aone 需求：{req['aone_url'] or '（未回写）'}")
    if key == "brainstorm":
        return ("基于以下需求做退改技术影响评估（tech-brainstorm）：评估业务合法性、"
                "技术影响范围、代码可达性、外部依赖缺口，判断是否可进入技术方案设计，"
                "产出 Tech Impact Handoff（作为 artifacts 文件/链接返回）。", base)
    if key == "design":
        return ("基于以下需求与影响评估 handoff 编写退改技术方案评审稿（tech-design："
                "含项目背景/架构/时序/数据库/配置变更/监控/风险），"
                "产出方案文档（作为 artifacts 文件/链接返回）。", base)
    if key == "branch":
        return ("基于以下需求与技术方案准备开发分支（branch-prep）：核验/创建专属 feature "
                "分支并补齐 Aone CR/MR，产出分支名与 CR 链接（作为 artifacts 返回）。"
                "此为写操作，仅准备分支与 CR，不修改业务代码。", base)
    return ("基于以下需求、技术方案与开发分支拆分可执行实施计划（plan-writing："
            "生成编码 task 列表），止步于计划就绪，不修改任何业务代码，"
            "产出实施计划文档（作为 artifacts 返回）。", base)


def _suite_ctx(req, prev_artifacts):
    parts = [f"需求标题：{req['title']}", f"需求描述：\n{req['draft_md'] or ''}",
             f"Aone 需求链接：{req['aone_url'] or ''}"]
    if prev_artifacts:
        parts.append("前序步骤产物（本步骤输入，须逐级传递使用）：\n"
                     + json.dumps(prev_artifacts, ensure_ascii=False, indent=1))
    return "\n".join(parts)


def _private_status_map(db, cfg, run_ids):
    """run_id → (状态文案, 徽标class)。结论状态机：new → analyzed → replied / ignored / expired。
    expired 为渲染期计算：待回复草稿超过 ignored 保留期视为过期（不写库、无后台任务）。"""
    from datetime import datetime as _dt, timedelta as _td
    from .dingtalk import CST as _CST
    ign_days, _ = _private_retention(cfg)
    cutoff = (_dt.now(_CST) - _td(days=ign_days)).strftime("%Y-%m-%d")
    out = {}
    if not run_ids:
        return out
    ph = ",".join("?" for _ in run_ids)
    runs = {r["run_id"]: r for r in db.q(f"SELECT run_id, status, report_path "
                                         f"FROM runs WHERE run_id IN ({ph})", *run_ids)}
    drafts = {}
    for r in db.q(f"SELECT run_id, exec_result, ts FROM auth_exec WHERE run_id IN ({ph}) "
                  f"AND action_type='message_write' ORDER BY id", *run_ids):
        drafts[r["run_id"]] = r  # 同 run 多条草稿取最新（id 最大）
    for rid in run_ids:
        d, ru = drafts.get(rid), runs.get(rid)
        if d is not None:
            res = d["exec_result"]
            if res == "replied":
                out[rid] = ("已回复", "ok")
            elif res == "rejected":
                out[rid] = ("已忽略", "err")
            elif res == "pending_reply":
                expired = (d["ts"] or "")[:10] < cutoff
                out[rid] = (("已过期", "err") if expired else ("待回复", "warn"))
            elif res == "skipped":
                out[rid] = ("无发送通道", "err")
            else:
                out[rid] = ("已拦截", "warn")
        elif ru is not None:
            out[rid] = {"success": ("已分析", "ok"), "failed": ("分析失败", "err"),
                        "engine_unavailable": ("引擎不可用", "warn"),
                        "running": ("分析中", "warn")}.get(
                ru["status"], ("已分析", "ok"))
    return out


def _int(v, default):
    """跳页等表单提交的数字参数容错解析：空串/非数字回退默认值，
    避免空输入点「跳页」直接 422。"""
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _audit_where(days, cat, kw):
    """审计日志筛选条件（/audit 页与 ids/bulk_delete API 共用）：
    days 时间窗（0=不限）、cat 分类、kw 模糊（action/target/detail）。"""
    from datetime import datetime, timedelta
    from .dingtalk import CST
    days = min(_int(days, 7), 30)
    sql, args = "1=1", []
    if days > 0:
        cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
        sql = "ts >= ?"
        args = [cutoff]
    if cat:
        sql += " AND category=?"
        args.append(cat)
    if kw:
        sql += " AND (action LIKE ? OR target LIKE ? OR detail LIKE ?)"
        args.extend([f"%{kw}%"] * 3)
    return sql, args


def _pager(path, params, total, per, page_n, page_field="page_n", per_field="per",
           per_choices=(20, 50, 100)):
    """统一分页组件（PRD V5 #3）：页码条 + 跳页 + 每页条数，筛选参数完整透传。
    服务端渲染零 JS 依赖；单页时也常驻显示「共 N 条 · 第 1/1 页」。"""
    import urllib.parse as _u
    pages = max(1, (total + per - 1) // per)
    page_n = max(1, min(page_n, pages))

    def qs(extra):
        d = dict(params, **extra)
        return _u.urlencode({k: v for k, v in d.items() if v not in ("", None)})

    def link(pn, label):
        return f"<a style='color:#7ee7b0' href='{path}?{qs({page_field: pn})}'>{label}</a>"

    nav = [f"<span style='color:#9fb3c0;font-size:12px'>共 {total} 条 · 第 {page_n}/{pages} 页</span>"]
    if pages > 1:
        seq, items = [], sorted({w for w in (1, pages, page_n - 1, page_n, page_n + 1) if 1 <= w <= pages})
        for w in items:
            if seq and (w == "…" or (isinstance(seq[-1], int) and w - seq[-1] > 1)):
                seq.append("…")
            seq.append(w)
        if page_n > 1:
            nav.append(link(1, "«首页") + " " + link(page_n - 1, "‹上一页"))
        for w in seq:
            nav.append("<span style='color:#9fb3c0'>…</span>" if w == "…"
                       else (f"<b style='color:#e6edf3'>[{w}]</b>" if w == page_n else link(w, str(w))))
        if page_n < pages:
            nav.append(link(page_n + 1, "下一页›") + " " + link(pages, "末页»"))
        hidden = "".join(f"<input type='hidden' name='{k}' value='{v}'>" for k, v in params.items()
                         if k != page_field and v not in ("", None))
        nav.append(f"<form method='get' action='{path}' style='display:inline'>{hidden}"
                   f"<input name='{page_field}' type='number' min='1' max='{pages}' "
                   f"style='width:52px' placeholder='{page_n}'>"
                   "<button class='gray' style='font-size:11px;padding:2px 6px'>跳页</button></form>")
    per_html = " ".join(
        (f"<b style='color:#e6edf3'>{p}</b>" if p == per else
         f"<a style='color:#7ee7b0' href='{path}?{qs({per_field: p, page_field: 1})}'>{p}</a>")
        for p in per_choices)
    nav.append(f"<span style='color:#9fb3c0;font-size:12px'>每页 {per_html}</span>")
    return "<p style='font-size:12px'>" + "　".join(n for n in nav if n) + "</p>"


def _inbox_tabs(source):
    """消息中枢分类 tabs（全部 / 钉群消息 / 私聊消息）：两大分类间切换，
    任何分类视图都常驻 tabs——进入私聊分类后仍可一键回钉群分类（用户指令
    #1：私聊视图无法回退查看钉群消息）。at_me/alert 为钉群子集筛选，
    高亮钉群消息 tab。"""
    def style(v):
        on = v == source or (v == "group" and source in ("at_me", "alert"))
        return ("background:#0e4429;color:#e6edf3;font-weight:bold' "
                if on else "background:#22303a;color:#9fb3c0' ")
    return ("<div style='display:flex;gap:8px;margin-bottom:10px'>"
            + "".join(
                f"<a href='/inbox?source={v}' class='tab' "
                f"style='padding:4px 14px;border-radius:6px;font-size:13px;{style(v)}>"
                + lb + "</a>"
                for v, lb in (("", "全部"), ("group", "钉群消息"), ("private", "私聊消息")))
            + "</div>")


def build_app(app_ctx):
    app = FastAPI(docs_url=None, redoc_url=None)
    # 悬浮窗/菜单栏以 pywebview:// 来源跨域轮询 /api/state，须放行 CORS 否则状态恒为 idle
    app.add_middleware(CORSMiddleware, allow_origins=["*"],
                       allow_methods=["*"], allow_headers=["*"])
    db = app_ctx.db
    cfg = app_ctx.cfg

    @app.middleware("http")
    async def token_guard(request: Request, call_next):
        token = app_ctx.cfg.web.get("token", "")
        path = request.url.path
        if not token or path == "/api/state" or path.startswith("/assets"):
            return await call_next(request)
        supplied = request.query_params.get("token") or request.cookies.get("la_token")
        if supplied != token:
            return HTMLResponse("<h3>403 需要访问令牌（在 URL 后追加 ?token=xxx）</h3>", status_code=403)
        resp = await call_next(request)
        if request.query_params.get("token") == token:
            resp.set_cookie("la_token", token, max_age=30 * 86400)
        return resp

    def page(body, badge=""):
        html = LAYOUT.replace("{body}", body).replace(
            "{badge}", f'<span class="badge">{badge}</span>' if badge else "")
        return HTMLResponse(html)

    @app.get("/", response_class=HTMLResponse)
    def status():
        from datetime import datetime, timedelta
        from .dingtalk import CST
        cutoff_24h = (datetime.now(CST) - timedelta(hours=24)).isoformat(timespec="seconds")
        conn = db.get_state("dingtalk_conn", "unknown")
        runs = db.q("SELECT COUNT(*) c FROM runs")
        today_alerts = db.q("SELECT COUNT(*) c FROM alerts WHERE date(created_at)=date('now','localtime')")
        pending = len(app_ctx.notifier.pending())
        cur = db.q("SELECT run_id, source, status, started_at FROM runs WHERE started_at >= ? ORDER BY started_at DESC LIMIT 5", cutoff_24h)
        running = db.q("SELECT run_id, source, started_at FROM runs WHERE status='running'")
        mem_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024 / 1024
        versions = db.get_state("engine_versions", "{}")
        writes_disabled = bool(app_ctx.cfg.agent.get("writes_disabled", False))
        paused = db.get_state("tasks_paused") == "1"
        from .engine import engine_chain
        eng_chain = engine_chain(app_ctx.cfg)
        fb_on = bool(app_ctx.cfg.engines.get("allow_fallback", False))
        unavail = db.one("SELECT COUNT(*) c FROM runs WHERE status='engine_unavailable'")["c"]
        try:
            probe = json.loads(db.get_state("engine_probe", "{}") or "{}")
        except Exception:
            probe = {}
        skw = db.get_state("skill_config_warnings")
        if skw is None:
            skw_cls, skw_txt = "", "未探测"
        elif skw == "0":
            skw_cls, skw_txt = "ok", "0 条（skill 全部正常注册）"
        else:
            skw_cls, skw_txt = "warn", (
                f"{skw} 条扫描预算提示（skill 发现深度上限 4，官方包 pptx/docx 的 schemas 超深所致；"
                "已核查全部 skill 正常注册、取证不受影响。排查：tests/validate_skill_configs.py，"
                "明细：~/.qoder/logs/latest/qodercli.log 搜 [SkillManager]）")
        probe_txt = "未探测"
        if probe:
            probe_txt = "　".join(
                "<span class='%s'>%s=%s</span>" % ("ok" if v == "ok" else "err", k, v)
                for k, v in probe.items())
            probe_txt += ("<span style='color:#9fb3c0;font-size:11px'>（探测于 %s）</span>"
                          % db.get_state("engine_probe_at", "-"))
        trend_r = {r["d"]: r["c"] for r in db.q(
            "SELECT substr(started_at,1,10) d, COUNT(*) c FROM runs "
            "WHERE date(started_at) >= date('now','localtime','-6 day') GROUP BY d")}
        trend_a = {r["d"]: r["c"] for r in db.q(
            "SELECT substr(created_at,1,10) d, COUNT(*) c FROM alerts "
            "WHERE date(created_at) >= date('now','localtime','-6 day') GROUP BY d")}
        days7 = [ (datetime.now(CST) - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]
        max_c = max([trend_r.get(d, 0) + trend_a.get(d, 0) for d in days7] + [1])
        bars = "".join(
            f"<div style='flex:1;text-align:center'>"
            f"<div style='display:flex;gap:2px;align-items:flex-end;height:64px;justify-content:center'>"
            f"<div title='执行 {trend_r.get(d,0)}' style='width:12px;height:{max(2, int(trend_r.get(d,0)/max_c*60))}px;background:#38bdf8;border-radius:2px 2px 0 0'></div>"
            f"<div title='报警 {trend_a.get(d,0)}' style='width:12px;height:{max(2, int(trend_a.get(d,0)/max_c*60))}px;background:#f59e0b;border-radius:2px 2px 0 0'></div>"
            f"</div><div style='font-size:10px;color:#9fb3c0'>{d[5:]}</div></div>"
            for d in days7)
        unavail_link = ("<a style='color:#7ee7b0' href='/history?days=7&"
                        "status_f=engine_unavailable'>查看并一键重跑</a>" if unavail else "-")
        body = f"""<script>setTimeout(()=>location.reload(), 5000);
async function toggleEngineFB(){{if({int(not fb_on)}&&!confirm('确认允许降级到非默认引擎（{(' → '.join(eng_chain[1:])) or 'fallback 引擎'}）？默认策略仅 {eng_chain[0]}，开启后其不可用时将自动调用降级引擎。'))return;
await fetch('/api/settings/engine_fallback_toggle',{{method:'POST'}}).then(()=>location.reload())}}</script>
        <div class="card"><h2>实时状态（5 秒自动刷新）</h2><table>
        <tr><td>常驻进程</td><td class="ok">running（启动于 {db.get_state('agent_started_at', '-')}，内存 {mem_mb:.0f} MB）</td></tr>
        <tr><td>钉钉连接</td><td class="{ 'ok' if conn in ('connected','mock','dws_polling') else 'warn' }">{'● 健康' if conn in ('connected','mock','dws_polling') else '● 异常'}（{conn}）</td></tr>
        <tr><td>上次轮询 / 最近命中</td><td>{db.get_state('dws_last_poll','-') or '-'} / {db.get_state('dws_last_hit','-') or '-'}</td></tr>
        <tr><td>dws 鉴权</td><td>{db.get_state('dws_auth','-') or '-'}</td></tr>
        <tr><td>引擎可用性</td><td>{db.get_state('engine_versions','-')}</td></tr>
        <tr><td>引擎/模型探针</td><td>{probe_txt}</td></tr>
        <tr><td>Skill 配置告警</td><td class="{skw_cls}">{skw_txt}</td></tr>
        <tr><td>引擎资源不可用（可重试）</td><td class="{'warn' if unavail else 'ok'}">{unavail} 条</td><td>{unavail_link}</td></tr>
        <tr><td>累计执行 / 今日异常 / 待确认</td><td>{runs[0]['c']} / {today_alerts[0]['c']} /
            <span class="{'warn' if pending else 'ok'}">{pending}</span></td></tr>
        <tr><td>写操作紧急开关</td><td class="{'err' if writes_disabled else 'ok'}">{'已禁用全部写操作' if writes_disabled else '正常'}</td>
            <td><button class="{'red' if not writes_disabled else 'gray'}" onclick="fetch('/api/settings/writes_toggle',{{method:'POST'}}).then(()=>location.reload())">{'一键禁用所有写操作' if not writes_disabled else '恢复写操作'}</button></td></tr>
        <tr><td>任务调度</td><td class="{'warn' if paused else 'ok'}">{'已暂停' if paused else '运行中'}</td>
            <td><button class="gray" onclick="fetch('/api/settings/pause_toggle',{{method:'POST'}}).then(()=>location.reload())">{'恢复任务' if paused else '暂停所有任务'}</button></td></tr>
        <tr><td>群回复</td><td>{'开' if app_ctx.cfg.dingtalk.get('reply_enabled') else '关'}</td>
            <td><button class='gray' onclick="fetch('/api/settings/reply_toggle',{{method:'POST'}}).then(()=>location.reload())">切换</button></td></tr>
        <tr><td>引擎降级（非 {eng_chain[0]}）</td><td class="{'warn' if fb_on else 'ok'}">{'允许降级：' + ' → '.join(eng_chain) if fb_on else '仅 ' + eng_chain[0] + '（codex 等非默认引擎禁用）'}</td>
            <td><button class="gray" onclick="toggleEngineFB()">{'允许降级' if not fb_on else '恢复仅默认引擎'}</button></td></tr>
        </table></div>
        <div class="card"><h2>执行中的任务实例</h2><table>
        {''.join(f"<tr><td>{r['run_id']}</td><td>{r['source']}</td><td>{r['started_at']}</td></tr>" for r in running) or '<tr><td>无</td></tr>'}
        </table></div>
        <div class="card"><h2>最近执行</h2><table>
        <tr><th>run</th><th>来源</th><th>状态</th><th>开始</th></tr>
        {''.join(f"<tr><td>{r['run_id']}</td><td>{r['source']}</td><td>{r['status']}</td><td>{r['started_at']}</td></tr>" for r in cur) or '<tr><td>无（最近24小时无执行）</td></tr>'}
        </table></div>
        <div class="card"><h2>最近 7 天趋势（<span style="color:#38bdf8">蓝=执行</span> / <span style="color:#f59e0b">橙=报警</span>）</h2>
        <div style="display:flex;gap:8px">{bars}</div></div>"""
        return page(body, pending or "")

    @app.get("/history", response_class=HTMLResponse)
    def history(days: str = "1", trigger: str = "", status_f: str = "", source: str = "",
                show_test: str = "0", page_n: str = "1", per: str = "50"):
        from datetime import datetime, timedelta
        from .dingtalk import CST
        days = min(_int(days, 1), 30)
        show_test = _int(show_test, 0)
        page_n = _int(page_n, 1)
        per = _int(per, 50)
        per = per if per in (20, 50, 100) else 50
        cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
        sql = ("SELECT DISTINCT r.* FROM runs r LEFT JOIN messages m ON r.run_id=m.run_id "
               f"WHERE r.started_at >= ? AND ({TEST_FILTER} OR ?)")
        args = [cutoff, show_test]
        if trigger:
            sql += " AND r.trigger_type=?"; args.append(trigger)
        if status_f:
            sql += " AND r.status=?"; args.append(status_f)
        if source:
            sql += " AND r.source LIKE ?"; args.append(f"%{source}%")
        total = db.one(f"SELECT COUNT(*) c FROM ({sql})", *args)["c"]
        pages = max(1, (total + per - 1) // per)
        page_n = max(1, min(page_n, pages))
        rows = db.q(sql + f" ORDER BY r.started_at DESC LIMIT {per} OFFSET {(page_n-1)*per}", *args)
        opts = lambda cur, vals: "".join(
            f"<option value='{v}'{' selected' if v == cur else ''}>{v or '全部'}</option>" for v in vals)
        qs = f"days={days}&trigger={trigger}&status_f={status_f}&source={source}&show_test={show_test}"
        body = f"<div class='card'><h2>历史工作记录（最近 {days} 天）</h2>"
        body += "<p>" + " ".join(
            f"<a style='color:#7ee7b0' href='/history?days={d}'>{d}天</a>" for d in (1, 7, 30)) \
            + f" <a style='color:#38bdf8' href='/history.csv?{qs}'>导出 CSV</a></p>"
        body += (f"<form method='get'><input type='hidden' name='days' value='{days}'>"
                 f"触发 <select name='trigger'>{opts(trigger, ['', 'dingtalk_alert', 'dingtalk_at_me', 'reanalyze', 'simulate'])}</select> "
                 f"状态 <select name='status_f'>{opts(status_f, ['', 'success', 'failed', 'running', 'engine_unavailable'])}</select> "
                 f"来源 <input name='source' value='{source}' placeholder='群名/来源'> "
                 f"<label><input type='checkbox' name='show_test' value='1' {'checked' if show_test else ''}> 含测试注入</label> "
                 f"<button class='gray'>筛选</button></form>")
        body += ("<div style='margin:8px 0;display:flex;gap:10px;align-items:center;"
                 "font-size:12px;flex-wrap:wrap'>"
                 "<button class='gray' style='font-size:11px;padding:2px 8px' "
                 "onclick='histSelAllIds()'>全部勾选（跨页，按当前筛选）</button>"
                 "<button class='gray' style='font-size:11px;padding:2px 8px' "
                 "onclick='histBulkDelete()'>删除选中</button>"
                 "<span id='histSelCount' style='color:#38bdf8'></span>"
                 "<button class='gray' style='font-size:11px;padding:2px 8px' "
                 "onclick='histSelClear()'>清空选择</button>"
                 "<span style='color:#9fb3c0'>勾选跨页/跨筛选累计；删除 run 及其"
                 "消息/报警/证据/待回复草稿，不可恢复</span></div>")
        body += ("<script>async function rerun(run){"
                 "if(!confirm('引擎资源不可用，按原始报警内容重跑分析？将自动按模型降级链选择可用模型。'))return;"
                 "const r=await fetch('/api/rerun/'+run,{method:'POST'});const j=await r.json();"
                 "alert(j.submitted?('已提交重跑，后台执行中（原 run：'+j.run_id+'）'):('失败：'+(j.error||'')));location.reload()}</script>")
        body += ("<script>async function retry(run){if(!confirm('对该失败任务发起重新分析？'))return;"
                 "const r=await fetch('/api/reanalyze/'+run,{method:'POST',headers:{'Content-Type':'application/json'},"
                 "body:JSON.stringify({note:'失败重试'})});const j=await r.json();"
                 "alert(j.new_run?('已触发重新分析：'+j.new_run):('失败：'+(j.error||'')));location.reload()}</script>")
        body += """<script>
const HIST_KEY='historyBulkRunIds';
const histLoad=()=>{try{return JSON.parse(localStorage.getItem(HIST_KEY))||[]}catch(e){return[]}};
const histSave=a=>localStorage.setItem(HIST_KEY,JSON.stringify(a));
function histSelUI(){const s=histLoad();
const all=[...document.querySelectorAll('.sel')];
all.forEach(x=>{if(s.includes(x.value))x.checked=true});
const el=document.getElementById('histSelCount');
if(el)el.textContent=s.length?('已选 '+s.length+' 条（跨页累计）'):''}
function histTrack(cb){let s=histLoad();
if(cb.checked){if(!s.includes(cb.value))s.push(cb.value)}
else{s=s.filter(x=>x!==cb.value)}
histSave(s);histSelUI()}
function histSelPage(cb){let s=histLoad();
document.querySelectorAll('.sel').forEach(x=>{
if(cb.checked){if(!s.includes(x.value))s.push(x.value)}
else{s=s.filter(v=>v!==x.value)}
x.checked=cb.checked});
histSave(s);histSelUI()}
function histSelClear(){histSave([]);
document.querySelectorAll('.sel').forEach(x=>x.checked=false);histSelUI()}
async function histSelAllIds(){try{
const r=await fetch('/api/history/ids'+location.search);
const j=await r.json();if(j.error)throw new Error(j.error);
histSave(j.run_ids||[]);histSelUI();
alert('已勾选当前筛选下全部 '+(j.run_ids||[]).length+' 条（共 '+j.total+' 条，跨页累计）')
}catch(e){alert('全部勾选失败：'+e.message)}}
async function histBulkDelete(){const ids=histLoad();
if(!ids.length){alert('请先勾选要删除的 run');return}
if(!confirm('删除已选的 '+ids.length+' 个分析 run（跨页/跨筛选累计）？'
+'其消息/报警/证据/待回复草稿将一并删除，不可恢复。'))return;
let del=0,msgs=0,skip=0,err=null;
for(let i=0;i<ids.length;i+=400){try{
const r=await fetch('/api/inbox/bulk_delete',{method:'POST',
headers:{'Content-Type':'application/json'},
body:JSON.stringify({run_ids:ids.slice(i,i+400)})});
const j=await r.json();if(j.error)throw new Error(j.error);
del+=j.runs;msgs+=j.messages;skip+=(j.skipped_running||0)
}catch(e){err=e;break}}
if(err){alert('部分删除失败：'+err.message+'（已删 '+del+' 个 run），选择已保留可重试');return}
histSave([]);alert('已删除 '+del+' 个 run、'+msgs+' 条消息'
+(skip?('，'+skip+' 个运行中 run 已跳过'):''));location.reload()}
histSelUI();
</script>"""
        body += ("<table><tr><th><input type='checkbox' id='histAllPage' "
                 "onchange='histSelPage(this)' title='全选本页'></th><th>run</th>"
                 "<th>触发</th><th>来源</th><th>状态</th><th>引擎</th><th>开始</th>"
                 "<th>报告</th><th>操作</th></tr>")
        for r in rows:
            if r["status"] == "engine_unavailable":
                op = f"<button onclick=\"rerun('{r['run_id']}')\">重跑</button>"
            elif r["status"] == "failed":
                op = f"<button class='gray' onclick=\"retry('{r['run_id']}')\">重试</button>"
            else:
                op = "-"
            body += (f"<tr><td><input type='checkbox' class='sel' value='{r['run_id']}' "
                     f"onchange='histTrack(this)' title='勾选以批量删除（跨页累计）'></td>"
                     f"<td><a style='color:#7ee7b0' href='/history/{r['run_id']}'>{r['run_id']}</a></td>"
                     f"<td>{r['trigger_type']}</td><td>{r['source']}</td><td>{r['status']}</td>"
                     f"<td>{r['engine'] or '-'}</td><td>{r['started_at']}</td>"
                     f"<td>{r['report_path'] or '-'}</td><td>{op}</td></tr>")
        body += "</table>"
        body += _pager("/history", {"days": days, "trigger": trigger, "status_f": status_f,
                                    "source": source, "show_test": show_test},
                       total, per, page_n)
        return page(body + "</div>")

    @app.get("/history.csv")
    def history_csv(days: int = 1, trigger: str = "", status_f: str = "", source: str = "",
                    show_test: int = 0):
        from datetime import datetime, timedelta
        from fastapi.responses import Response
        from .dingtalk import CST
        days = min(days, 30)
        cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
        sql = ("SELECT r.run_id, r.trigger_type, r.source, r.status, r.engine, r.started_at, "
               "r.finished_at, r.report_path, r.error_msg FROM runs r "
               f"WHERE r.started_at >= ? AND ({TEST_FILTER} OR ?)")
        args = [cutoff, show_test]
        if trigger:
            sql += " AND r.trigger_type=?"; args.append(trigger)
        if status_f:
            sql += " AND r.status=?"; args.append(status_f)
        if source:
            sql += " AND r.source LIKE ?"; args.append(f"%{source}%")
        import csv
        import io
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["run_id", "trigger", "source", "status", "engine", "started_at",
                    "finished_at", "report_path", "error_msg"])
        for r in db.q(sql + " ORDER BY r.started_at DESC LIMIT 5000", *args):
            w.writerow([r["run_id"], r["trigger_type"], r["source"], r["status"], r["engine"],
                        r["started_at"], r["finished_at"], r["report_path"], r["error_msg"]])
        return Response(content="\ufeff" + buf.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": "attachment; filename=localagent_history.csv"})

    @app.get("/history/{run_id}", response_class=HTMLResponse)
    def run_detail(run_id: str):
        r = db.one("SELECT * FROM runs WHERE run_id=?", run_id)
        msgs = db.q("SELECT * FROM messages WHERE run_id=?", run_id)
        auth = db.q("SELECT * FROM auth_exec WHERE run_id=?", run_id)
        audits = db.q("SELECT * FROM audit_logs WHERE run_id=? ORDER BY log_id", run_id)
        skills_html = ""
        if r and r["report_path"]:
            jp = os.path.join(cfg.workspace, r["report_path"][:-3] + ".json")
            try:
                j = json.load(open(jp))
                su = j.get("skills_used") or []
                if su:
                    chips = "".join(
                        f"<code style='color:#7ee7b0;background:#0f1417;border:1px solid #22303a;"
                        f"border-radius:4px;padding:1px 5px;font-size:11px;margin-right:4px'>{s}</code>"
                        for s in su)
                    skills_html = f"<div class='card'><h2>本次分析使用的 Skill</h2><p>{chips}</p></div>"
            except Exception:
                pass
        body = f"""<div class="card"><h2>{run_id}</h2><pre>{json.dumps(dict(r), ensure_ascii=False, indent=1)}</pre></div>
        <div class="card"><h2>触发消息</h2><pre>{json.dumps([dict(m) for m in msgs], ensure_ascii=False, indent=1)}</pre></div>
        {skills_html}
        <div class="card"><h2>授权判定</h2><pre>{json.dumps([dict(a) for a in auth], ensure_ascii=False, indent=1)}</pre></div>
        <div class="card"><h2>执行链路（审计）</h2><pre>{chr(10).join(f"{a['ts']} [{a['category']}] {a['action']} {a['target']} {a['detail'][:120]}" for a in audits)}</pre></div>"""
        return page(body)

    @app.get("/alerts", response_class=HTMLResponse)
    def alerts(show_test: int = 0, range: str = "2h", sev: str = "", kw: str = "",
               f_group: str = "", f_rule: str = "", msg_page: int = 1, msg_per: int = 20):
        from datetime import datetime, timedelta
        from .dingtalk import CST
        if range not in ("2h", "today", "yesterday", "3d"):
            range = "2h"
        _d0 = datetime.now(CST).replace(hour=0, minute=0, second=0, microsecond=0)
        cutoff = {"2h": datetime.now(CST) - timedelta(hours=2),
                  "today": _d0,
                  "yesterday": _d0 - timedelta(days=1),
                  "3d": datetime.now(CST) - timedelta(days=3)}[range]
        cutoff = cutoff.isoformat(timespec="seconds")
        cutoff_cmp = cutoff[:19].replace("T", " ")
        range_label = {"2h": "最近2小时", "today": "今天", "yesterday": "昨天起", "3d": "近3天"}[range]

        def sol_codes_for(a):
            from . import solutions as solmod
            codes = []
            m = db.one("SELECT parsed_json FROM messages WHERE run_id=?", a["run_id"])
            if m and m["parsed_json"]:
                try:
                    pj = json.loads(m["parsed_json"])
                    for it in pj.get("items", []):
                        if it.get("code"):
                            codes.append(it["code"])
                except Exception:
                    pass
            sols = solmod.load_solutions(app_ctx.cfg.workspace)
            matched = []
            for c in codes:
                s = solmod.get_solution(sols, c)
                if s and c not in [x[0] for x in matched]:
                    req = []
                    for act in solmod.write_actions(s):
                        fixed = set((act.get("fixed_params") or {}).keys())
                        for k in (act.get("params") or []):
                            if k not in fixed and k not in req:
                                req.append(k)
                    matched.append((c, req))
            return matched

        def rows(status):
            # SQL 放宽到 3 天（分析时间可能晚于预警时间很久），再按预警时间在 Python 层过滤
            wide = (datetime.now(CST) - timedelta(days=3)).isoformat(timespec="seconds")
            sql = ("SELECT a.*, r.report_path AS report_path, r.trigger_type AS trigger_type, "
                   "r.source_text AS run_text, r.status AS run_status, "
                   "m.collected_at AS collected_at "
                   "FROM alerts a LEFT JOIN runs r ON a.run_id=r.run_id "
                   "LEFT JOIN (SELECT run_id, MIN(received_at) AS collected_at "
                   "FROM messages GROUP BY run_id) m ON a.run_id=m.run_id "
                   f"WHERE a.status=? AND a.created_at >= ? AND ({TEST_FILTER} OR ?)")
            args = [status, wide, show_test]
            if sev:
                sql += " AND a.severity=?"; args.append(sev)
            if kw:
                sql += " AND a.summary LIKE ?"; args.append(f"%{kw}%")
            if f_group:
                sql += " AND a.source_group LIKE ?"; args.append(f"%{f_group}%")
            rs = db.q(sql + " ORDER BY a.created_at DESC LIMIT 300", *args)
            # run_id → pending_reply（auth_exec），供待确认行渲染「回复到钉群」按钮
            pr_by_run = {h["run_id"]: h for h in pr_rows if h.get("run_id")}
            # run_id → 需求登记状态（PRD V5 #2 闭环标记/入口）
            dev_by_run = {d["source_run_id"]: d for d in db.q(
                "SELECT source_run_id, status, aone_url, aone_id FROM dev_requests "
                "WHERE source_run_id IS NOT NULL ORDER BY id")}
            # V28 意图闸：可登记需求 = 判定有问题且建议含本域 tech_requirement
            dev_elig = {}
            for a in rs:
                rid = a["run_id"]
                if rid in dev_elig or not rid or not a["report_path"]:
                    continue
                dev_elig[rid] = False
                try:
                    rep = json.load(open(os.path.join(app_ctx.cfg.workspace,
                                                      a["report_path"][:-3] + ".json"),
                                         encoding="utf-8"))
                    dev_elig[rid] = (rep.get("normal") is False and any(
                        isinstance(s, dict) and s.get("action_type") == "tech_requirement"
                        for s in (rep.get("suggestions") or [])))
                except Exception:
                    pass
            out = ""
            for a in rs:
                at = alert_time_of(a["run_text"] or "")
                # 窗口按预警时间（正文「预警时间」字段）校验；解析不到回退分析时间
                eff = (at + ":00") if at else (a["created_at"] or "")[:19].replace("T", " ")
                if eff < cutoff_cmp:
                    continue
                link = (f"<a style='color:#7ee7b0' href='/reports/view?"
                        f"p={a['report_path']}'>报告</a>" if a["report_path"] else "-")
                btns = ""
                chk = ""
                if status == "pending":
                    chk = f"<td><input type='checkbox' class='sel' value='{a['alert_id']}'></td>"
                    btns = (f"<button onclick=\"act('{a['alert_id']}','ack')\">确认</button> "
                            f"<button class='gray' onclick=\"ignoreA('{a['alert_id']}')\">忽略</button> ")
                    # 有对应 pending_reply 时提供「回复到钉群」（确认仅确认，不回复）
                    pr = pr_by_run.get(a["run_id"])
                    if pr:
                        btns += f"<button onclick=\"sendReply({pr['id']})\">回复到钉群</button> "
                # 引擎失败/不可用的 P3 报警：重试按原始报警直跑（rerun），不强制输入意见；
                # 仅「结论不准需补充线索」的重新分析才要求用户输入
                if a["run_status"] in ("failed", "engine_unavailable"):
                    btns += f"<button class='gray' onclick=\"rerun('{a['run_id']}')\">重试分析</button>"
                else:
                    btns += f"<button class='gray' onclick=\"reanalyze('{a['run_id']}')\">重新分析</button>"
                dv = dev_by_run.get(a["run_id"])
                if dv and dv["status"] == "created":
                    btns += (f" <a style='color:#7ee7b0;font-size:12px' "
                             f"href='{dv['aone_url']}' title='Aone 需求 {_esc(dv['aone_id'] or '')}'>"
                             f"✅需求已登记</a>")
                elif dv:
                    st_cn = {"draft": "草稿待编辑", "confirmed": "待授权",
                             "failed": "创建失败"}.get(dv["status"], dv["status"])
                    btns += (f" <a style='color:#f59e0b;font-size:12px' href='/dev'>"
                             f"需求·{st_cn}</a>")
                else:
                    if dev_elig.get(a["run_id"]):
                        btns += (f" <button class='gray' onclick=\"devReq('{a['run_id']}')\">"
                                 f"登记为需求</button>")
                    else:
                        btns += (f" <span style='color:#9fb3c0;font-size:11px' "
                                 f"title='仅判定有问题且建议含本域技术需求的 run 可登记'>"
                                 f"—</span>")
                for c, req in sol_codes_for(a):
                    btns += (f" <button onclick=\"trigSol('{a['alert_id']}','{c}',"
                             f"{json.dumps(req)})\">触发方案</button>")
                tag = " <span class='warn'>[测试]</span>" if a["trigger_type"] == "simulate" else ""
                collected = (a["collected_at"] or "")[5:16].replace("T", " ")
                alert_cell = (f"<span title='报警发送时间（正文预警时间）'>{at[5:]}</span>"
                              if at else f"<span title='无预警时间，显示分析时间'>{a['created_at'][11:19]}</span>")
                collected_cell = (f"<span style='color:#9fb3c0' title='LocalAgent 采集到该消息的时间'>{collected}</span>"
                                  if collected else "-")
                status_cn = {"pending": "待确认", "acked": "已确认", "ignored": "已忽略",
                             "no_problem": "无问题", "reanalyzed": "已重新分析"}.get(a["status"], a["status"])
                out += (f"<tr>{chk}<td>{a['severity']}</td><td>{a['summary']}{tag}</td><td>{a['source_group']}</td>"
                        f"<td>{alert_cell}</td><td>{collected_cell}</td><td>{link}</td>"
                        f"<td>{status_cn}</td><td>{btns}</td></tr>")
            return out
        body = """<script>
function act(id,op){fetch('/alerts/'+id+'/'+op,{method:'POST'}).then(r=>{if(!r.ok)throw new Error(r.status);location.reload()}).catch(e=>alert('操作失败（服务可能正在重启），请稍后刷新重试：'+e))}
function ignoreA(id){if(confirm('确认忽略此报警？忽略后进入 4 小时冷却，期间同类报警不再弹窗。'))act(id,'ignore')}
async function bulk(op){const ids=[...document.querySelectorAll('.sel:checked')].map(x=>x.value);
if(!ids.length){alert('请先勾选要操作的报警');return}
if(!confirm('对 '+ids.length+' 条报警执行「'+(op==='ack'?'确认':'忽略')+'」？'))return;
for(const id of ids){await fetch('/alerts/'+id+'/'+op,{method:'POST'})}location.reload()}
function markRunning(run){const st=document.getElementById('st_'+run);
if(st){st.innerHTML="<span style='color:#f59e0b'>… 分析中</span>";}
const btn=document.getElementById('ra_'+run);if(btn){btn.disabled=true;btn.textContent='分析中…';}}
async function reanalyze(run){const note=prompt('分析哪里不准？补充你的判断/线索，将携带该输入重新触发分析：');if(note===null)return;try{
const j=await jfetch('/api/reanalyze/'+run,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({note:note})});
if(j.error){alert('失败：'+j.error);return}
markRunning(run);setTimeout(()=>location.reload(),800)}catch(e){alert('触发失败：'+e.message)}}
async function rerun(run){if(!confirm('按原始报警重新执行分析？'))return;try{
const j=await jfetch('/api/rerun/'+run,{method:'POST'});
if(j.error){alert('失败：'+j.error);return}
markRunning(run);setTimeout(()=>location.reload(),800)}catch(e){alert('触发失败：'+e.message)}}
async function devReq(run){try{const j=await jfetch('/api/dev_request/create',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({run_id:run})});
if(j.error){alert('登记失败：'+j.error);return}
location.href='/dev'}catch(e){alert('登记失败：'+e.message)}}
async function retryFailed(run){if(!confirm('对该失败任务发起重新分析？'))return;try{
const j=await jfetch('/api/reanalyze/'+run,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({note:'失败重试'})});
if(j.error){alert('失败：'+j.error);return}
markRunning(run);setTimeout(()=>location.reload(),800)}catch(e){alert('触发失败：'+e.message)}}
async function trigSol(alertId,code,reqParams){let params={};
for(const k of (reqParams||[])){const v=prompt('方案 '+code+' 需要参数 '+k+'，请输入：');if(v===null)return;params[k]=v.trim()}
if(!confirm('手动触发解决方案 '+code+'？\\n将按方案生成执行计划并进入二次确认（不会立即执行写操作）。'))return;
const r=await fetch('/api/alerts/'+alertId+'/trigger_solution',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({code:code,params:params})});
const j=await r.json();if(j.error){alert('触发失败：'+j.error);return}
alert('已生成执行计划 '+j.run_id+'（'+j.steps.length+' 步）。请到「权限设置」页二次确认后再执行。');location.reload()}
async function jfetch(u,opt){const r=await fetch(u,opt);if(!r.ok)throw new Error('HTTP '+r.status);return r.json()}
async function sendReply(id){if(!confirm('确认发送回复到钉群？'))return;try{
let j=await jfetch('/api/auth_exec/'+id+'/send_reply',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
if(j.confirm){if(!confirm(j.confirm))return;
j=await jfetch('/api/auth_exec/'+id+'/send_reply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({force:true})});}
alert(j.result||('失败：'+(j.error||'未知错误')));location.reload()}catch(e){alert('发送失败：'+e.message)}}
async function rejectReply(id){if(!confirm('确认丢弃该回复？'))return;try{
const j=await jfetch('/api/auth_exec/'+id+'/reject_reply',{method:'POST'});
alert(j.result||('失败：'+(j.error||'未知错误')));location.reload()}catch(e){alert('操作失败：'+e.message)}}
async function saveReply(id){const t=document.getElementById('ed_'+id);try{
const j=await jfetch('/api/auth_exec/'+id+'/edit_reply',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({markdown:t.value})});alert(j.ok?'已保存修改':'失败：'+(j.error||''))}catch(e){alert('保存失败：'+e.message)}}
async function gateSol(code){const r=await fetch('/api/solutions/gate/'+code,{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({})});const j=await r.json();
alert(j.ok?('门禁已：'+(j.enabled?'开启':'关闭')):(j.error||'失败'));location.reload()}
</script>"""
        # 同类报警聚合卡片（近 10 分钟归组研判）
        from . import correlate as corrmod
        try:
            cutoff10 = (datetime.now(CST) - timedelta(minutes=10)).isoformat(timespec="seconds")
            recent = db.q("SELECT run_id, source_text FROM runs WHERE started_at >= ? LIMIT 200",
                          cutoff10)
            groups = {}
            for r in recent:
                key = corrmod.family_key(r["source_text"] or "")
                if key:
                    g = groups.setdefault(key, {"n": 0, "orders": set()})
                    g["n"] += 1
                    g["orders"] |= set(corrmod.extract_orders(r["source_text"]))
            for key, g in groups.items():
                if g["n"] < 2:
                    continue
                kind = key.split(":", 1)[1]
                m = len(g["orders"])
                if m >= 2:
                    impact = f"<b style='color:#f87171'>多订单批量信号（{m} 订单），重点排查发布/变更关联</b>"
                    style = "border-left:4px solid #f87171"
                else:
                    impact = "单订单重试，影响单一用户"
                    style = "border-left:4px solid #f59e0b"
                body += (f"<div class='card' style='{style};padding:8px 12px;margin:6px 0'>"
                         f"⚠ 同类报警聚合（近10分钟）：{kind} 类 {g['n']} 条 / 涉及订单 {m} 个 / "
                         f"影响面：{impact}</div>")
        except Exception:
            pass
        pr_rows = db.q("SELECT ae.*, r.report_path AS report_path FROM auth_exec ae "
                        "LEFT JOIN runs r ON ae.run_id=r.run_id "
                        "WHERE ae.exec_result='pending_reply' AND ae.ts >= ? ORDER BY ae.id DESC LIMIT 100",
                        cutoff)
        pending_reply_map = {}

        def reply_actions_html(h):
            """待回复操作内聚到告警卡片：回复/丢弃/编辑 内联一行，去掉独立虚线框。"""
            try:
                pl = json.loads(h.get("payload") or "{}")
            except Exception:
                pl = {}
            md = (pl.get("markdown") or "").replace("<", "&lt;")
            blocked = (f" <span class='warn' style='font-size:11px'>⚠ {_esc(h['reject_reason'])}</span>"
                       if "拦截" in (h.get("reject_reason") or "") else "")
            link = (f" <a style='color:#7ee7b0;font-size:12px' href='/reports/view?"
                    f"p={h['report_path']}'>报告</a>" if h.get("report_path") else "")
            return (f"<div style='display:flex;gap:6px;align-items:center;flex-wrap:wrap;"
                    f"margin-top:8px;padding-top:8px;border-top:1px dashed #f59e0b'>"
                    f"<b style='color:#f59e0b;font-size:12px'>待回复</b> "
                    f"<span style='color:#e6edf3;font-size:11px;border:1px solid #22303a;"
                    f"border-radius:4px;padding:0 4px'>{_esc(pl.get('alert_type') or 'unclassified')}</span>"
                    f"{blocked}{link} "
                    f"<button onclick=\"sendReply({h['id']})\">回复到钉群</button> "
                    f"<button class='red' onclick=\"rejectReply({h['id']})\">丢弃</button> "
                    f"<details style='display:inline-block'><summary style='cursor:pointer;"
                    f"color:#9fb3c0;font-size:12px;display:inline'>编辑</summary>"
                    f"<textarea id='ed_{h['id']}' style='width:96%;height:110px;background:#0f1417;"
                    f"color:#e6edf3;border:1px solid #22303a;border-radius:6px;font-size:12px'>{md}"
                    f"</textarea><br>"
                    f"<button class='gray' onclick=\"saveReply({h['id']})\">保存修改</button></details></div>")

        for i, h in enumerate(pr_rows):
            h = dict(h)
            pr_rows[i] = h
            if h.get("run_id"):
                pending_reply_map[h["run_id"]] = h
        if pr_rows:
            body += (f"<p style='color:#f59e0b;font-weight:bold;font-size:13px'>"
                     f"⚠ 待回复到钉群 {len(pr_rows)} 条（已内聚在对应告警卡片，橙色边标识）</p>")
        listen_all = bool(app_ctx.cfg.dingtalk.get("listen_all", False))
        body += (f"<p style='font-size:12px;color:#9fb3c0'>监听范围："
                 f"{'监听处理所有告警消息' if listen_all else '仅处理@我的消息'}"
                 f"（<a style='color:#7ee7b0' href='/groups'>配置</a>）</p>")
        # 消息清单（与报警共用统一时间窗口，20 条/页分页，卡片化展示）
        # 窗口按「预警时间」（正文「预警时间」字段，即报警发送时间）过滤/排序，
        # 回退钉群消息时间 msg_time、采集时间；避免 dws 延迟回填的老消息占据近期窗口
        from . import render as rdr
        msg_sql = ("SELECT m.*, r.status AS run_status, r.report_path AS report_path "
                   "FROM messages m LEFT JOIN runs r ON m.run_id=r.run_id "
                   "WHERE REPLACE(substr(m.received_at,1,19),'T',' ') >= ?")
        msg_args = [cutoff_cmp]
        if f_group:
            msg_sql += " AND m.group_name LIKE ?"; msg_args.append(f"%{f_group}%")
        if f_rule:
            msg_sql += " AND m.matched_rule=?"; msg_args.append(f_rule)
        if kw:
            msg_sql += " AND m.source_text LIKE ?"; msg_args.append(f"%{kw}%")

        def _eff_time(m):
            at = alert_time_of(m["source_text"])
            if at:
                return at + ":00"
            mt = (m["msg_time"] or "").strip().replace("T", " ")
            if len(mt) >= 16:
                return mt
            return (m["received_at"] or "")[:19].replace("T", " ")

        rows_win = [r for r in db.q(msg_sql, *msg_args) if _eff_time(r) >= cutoff_cmp]
        rows_win.sort(key=_eff_time, reverse=True)
        msg_per = msg_per if msg_per in (10, 20, 50) else 20
        PAGE_SZ = msg_per
        total_msg = len(rows_win)
        msg_pages = max(1, (total_msg + PAGE_SZ - 1) // PAGE_SZ)
        msg_page = max(1, min(msg_page, msg_pages))
        msg_rows = rows_win[(msg_page - 1) * PAGE_SZ: msg_page * PAGE_SZ]
        groups = [r["g"] for r in db.q("SELECT DISTINCT group_name g FROM messages WHERE received_at >= ?", cutoff)]
        rules = [r["v"] for r in db.q(
            "SELECT DISTINCT matched_rule v FROM messages WHERE received_at >= ? AND matched_rule IS NOT NULL", cutoff)]
        from . import solutions as solmod
        sols_by_code = {s.get("code"): s for s in app_ctx.cfg.solutions}
        _esc = rdr.esc

        def _broadcast_card(p):
            st = p.get("stats") or {}
            badges = []
            if st.get("today_unfinished") is not None:
                badges.append(f"今日未完结 {st['today_unfinished']}（接手{st.get('today_wait_take', 0)}/"
                              f"反馈{st.get('today_wait_feedback', 0)}/逾期{st.get('today_overdue', 0)}）")
            if st.get("recent_unfinished") is not None:
                badges.append(f"近15日未完结 {st['recent_unfinished']}")
            rows = ""
            for it in p.get("items", []):
                lv = f"<span class='err'>[{_esc(it.get('level'))}]</span> " if it.get("level") else ""
                sol = sols_by_code.get(it.get("code"))
                sol_tag = ""
                if sol:
                    on = bool(sol.get("enabled"))
                    sol_tag = (f" <span class='{'ok' if on else 'warn'}'>[方案已沉淀·门禁{'开启' if on else '关闭'}]</span>"
                               + (f" <button class='gray' style='font-size:10px;padding:1px 6px' "
                                  f"onclick=\"gateSol('{_esc(sol['code'])}')\">切换门禁</button>"
                                  if solmod.write_actions(sol) else ""))
                rows += (f"<tr><td>{it.get('index')}</td>"
                         f"<td>{lv}{_esc(it.get('name'))} <code style='color:#7ee7b0'>{_esc(it.get('code'))}</code>{sol_tag}</td>"
                         f"<td>{_esc(it.get('alert_time'))}</td>"
                         f"<td><a style='color:#38bdf8' target='_blank' href='{_esc(it.get('bcp_url'))}'>BCP</a></td>"
                         f"<td>{_esc(it.get('owner'))}</td></tr>")
            return (f"<div style='margin-top:6px'>"
                    f"<b>{_esc(rdr.clean_ding_text(p.get('title'), 80))}</b> "
                    f"<span style='color:#9fb3c0;font-size:11px'>{'　'.join(badges)}</span>"
                    f"<table style='margin-top:4px'><tr><th>#</th><th>告警</th><th>时间</th><th>链接</th><th>owner</th></tr>"
                    f"{rows}</table></div>")

        _st_style = {"success": ("#7ee7b0", "✓ 已分析"), "failed": ("#f87171", "✗ 分析失败"),
                     "running": ("#f59e0b", "… 分析中"),
                     "engine_unavailable": ("#f59e0b", "⚠ 引擎不可用")}
        _rule_style = {"cooldown": "跳过(冷却)", "unrecognized": "未识别", "no_match": "未匹配",
                       "broadcast_record_only": "记录不分析(仅@我)",
                       "broadcast_not_my_owner": "归属他人·未分析",
                       "alarm_not_my_owner": "归属他人·未分析",
                       "stale_delivery": "迟到投递·未分析", "duplicate_alert": "重复报警·已分析过",
                       "stale_backfill": "老消息·未分析",
                       "tasks_paused": "任务暂停·未分析", "non_at_me_silent": "非@我静默·未分析",
                       "not_configured": "群未配置·未分析", "no_read_entry": "读授权缺失·未分析",
                       "private_irrelevant": "无关闲聊·未分析"}
        msg_out = ""
        for m in msg_rows:
            m = dict(m)
            parsed = None
            if m.get("parsed_json"):
                try:
                    parsed = json.loads(m["parsed_json"])
                except Exception:
                    parsed = None
            codes = [it.get("code") for it in (parsed or {}).get("items", []) if it.get("code")]
            chips = "".join(f"<code style='background:#0f1417;border:1px solid #22303a;border-radius:4px;"
                            f"padding:1px 5px;color:#7ee7b0;font-size:11px;margin-right:4px'>{_esc(c)}</code>"
                            for c in codes[:4])
            if m.get("run_id"):
                color, label = _st_style.get(m.get("run_status") or "", ("#9fb3c0", m.get("run_status") or "-"))
                rp = m.get("report_path")
                inner = (f"<a style='color:{color}' href='/reports/view?p={_esc(rp)}'>{label} · 报告</a>"
                         if rp else f"<span style='color:{color}'>{label}</span>")
                st_tag = f"<span id='st_{_esc(m['run_id'])}'>{inner}</span>"
                if m.get("run_status") in ("failed", "engine_unavailable"):
                    st_tag += (f" <button id='ra_{_esc(m['run_id'])}' class='gray' "
                               f"style='font-size:11px;padding:1px 8px' "
                               f"onclick=\"retryFailed('{_esc(m['run_id'])}')\">重新分析</button>")
                # 已分析且有待回复：报告链接后直接给「回复到钉群/丢弃」，不再用独立待回复块
                pr = pending_reply_map.get(m["run_id"])
                if pr:
                    st_tag += (f" <button style='font-size:11px;padding:1px 8px' "
                               f"onclick=\"sendReply({pr['id']})\">回复到钉群</button> "
                               f"<button class='red' style='font-size:11px;padding:1px 8px' "
                               f"onclick=\"rejectReply({pr['id']})\">丢弃</button>")
            else:
                st_tag = (f"<span style='color:#9fb3c0'>"
                          f"{_rule_style.get(m.get('matched_rule') or '', '未分析')}</span>")
            clean = rdr.clean_ding_text(m.get("source_text"))
            body_html = _broadcast_card(parsed) if parsed else (
                f"<div style='margin-top:6px;font-size:13px;color:#e6edf3;white-space:pre-wrap'>"
                f"{_esc(clean[:180])}{'…' if len(clean) > 180 else ''}</div>")
            card_border = "border:1px solid #22303a"
            if m.get("run_id") and m["run_id"] in pending_reply_map:
                card_border = "border:1px solid #f59e0b;border-left:4px solid #f59e0b"
            a_ts = alert_time_of(m.get("source_text"))  # YYYY-MM-DD HH:MM（正文「预警时间」）
            recv_t = (m.get('received_at') or '')[5:16].replace('T', ' ')
            mt = (m.get('msg_time') or '').strip()
            # 主时间=预警时间（报警发送时间），回退钉群消息时间、采集时间
            if a_ts:
                main_t = f"<span title='报警发送时间（正文预警时间）'>预警 {a_ts[5:]}</span>"
            elif len(mt) >= 16:
                main_t = f"<span title='钉群消息时间'>{mt[5:16]}</span>"
            else:
                main_t = f"<span title='LocalAgent 采集时间'>{recv_t}</span>"
            time_cell = (f"<span style='color:#e6edf3'>{main_t}</span> "
                         f"<span style='color:#9fb3c0;font-size:11px' "
                         f"title='LocalAgent 采集到该消息的时间'>采集 {recv_t}</span>"
                         if main_t else f"<span style='color:#9fb3c0'>{recv_t}</span>")
            msg_out += (
                f"<div style='{card_border};border-radius:8px;padding:10px;margin-bottom:8px;"
                "background:#0f1417'>"
                f"<div style='display:flex;gap:10px;align-items:center;flex-wrap:wrap;font-size:12px'>"
                f"<span style='color:#e6edf3'>{time_cell}</span>"
                f"<span style='background:#22303a;border-radius:4px;padding:1px 8px'>"
                f"{_esc(m.get('group_name'))}</span>"
                f"<span style='color:#9fb3c0'>{_esc(m.get('sender'))}</span>{chips}"
                f"<span style='margin-left:auto'>{st_tag}</span></div>"
                f"{body_html}"
                f"<details style='margin-top:6px'><summary style='cursor:pointer;color:#9fb3c0;"
                f"font-size:11px'>原始全文</summary><pre style='font-size:11px'>"
                f"{_esc(m.get('source_text'))}</pre></details></div>")
        g_opts = "".join(f"<option value='{_esc(g)}'{' selected' if g == f_group else ''}>{_esc(g)}</option>" for g in groups)
        r_opts = "".join(f"<option value='{_esc(v)}'{' selected' if v == f_rule else ''}>{_esc(v)}</option>"
                         for v in rules)
        base_qs = (f"f_group={f_group}&f_rule={f_rule}&sev={sev}&kw={kw}&show_test={show_test}")
        range_links = " ".join(
            f"<a style='color:{'#00c16a' if v == range else '#7ee7b0'}' "
            f"href='/alerts?range={v}&{base_qs}'>{label}</a>"
            for v, label in (("2h", "近2小时"), ("today", "今天"), ("yesterday", "昨天"), ("3d", "近3天")))
        nav = _pager("/alerts", {"range": range, "f_group": f_group, "f_rule": f_rule,
                                 "sev": sev, "kw": kw, "show_test": show_test},
                     total_msg, PAGE_SZ, msg_page, page_field="msg_page", per_field="msg_per",
                     per_choices=(10, 20, 50))
        # 孤儿 pending_reply（窗口内无对应消息）：渲染为消息清单顶部的紧凑卡片，不再底部单独罗列
        win_run_ids = {r["run_id"] for r in db.q(
            "SELECT run_id FROM messages WHERE received_at >= ? AND run_id IS NOT NULL", cutoff)}
        orphan_html = ""
        for h in pr_rows:
            if (h.get("run_id") or "") not in win_run_ids:
                orphan_html += (
                    "<div style='border:1px solid #f59e0b;border-left:4px solid #f59e0b;"
                    "border-radius:8px;padding:10px;margin-bottom:8px;background:#0f1417'>"
                    f"<div style='font-size:12px;color:#9fb3c0'>待回复（无对应消息 · {_esc(h['ts'])}）</div>"
                    + reply_actions_html(h) + "</div>")
        body += ("<div class='card'><h2>搜索</h2>"
                 f"<form method='get' style='display:flex;gap:8px;flex-wrap:wrap;align-items:center'>"
                 f"时间 <select name='range'>"
                 + "".join(f"<option value='{v}'{' selected' if v == range else ''}>{label}</option>"
                           for v, label in (("2h", "近2小时"), ("today", "今天"), ("yesterday", "昨天起"), ("3d", "近3天")))
                 + f"</select> "
                 f"群 <select name='f_group'><option value=''>全部</option>{g_opts}</select> "
                 f"级别 <select name='sev'><option value=''>全部</option>"
                 + "".join(f"<option value='{s}'{' selected' if s == sev else ''}>{s}</option>"
                           for s in ("P1", "P2", "P3", "OK"))
                 + f"</select> "
                 f"匹配 <select name='f_rule'><option value=''>全部</option>{r_opts}</select> "
                 f"<input name='kw' value='{_esc(kw)}' placeholder='关键词'> "
                 f"<label style='font-size:12px'><input type='checkbox' name='show_test' value='1' "
                 f"{'checked' if show_test else ''}> 测试数据</label> "
                 f"<button class='gray'>筛选</button></form></div>")
        pend = rows("pending")
        pending_total = db.one(
            "SELECT COUNT(*) c FROM alerts a LEFT JOIN runs r ON a.run_id=r.run_id "
            f"WHERE a.status='pending' AND {TEST_FILTER}")["c"]
        body += ("<div class='card'><h2>待确认（有问题，强提醒）</h2>"
                 "<p><button onclick=\"bulk('ack')\">批量确认</button> "
                 "<button class='gray' onclick=\"bulk('ignore')\">批量忽略</button> "
                 f"<button class='red' {'disabled' if not pending_total else ''} "
                 f"onclick=\"ignoreAll('alerts',this,{pending_total})\">忽略全部待确认报警（{pending_total}）</button> "
                 "<label style='font-size:12px;color:#9fb3c0'><input type='checkbox' onclick=\"document.querySelectorAll('.sel').forEach(c=>c.checked=this.checked)\"> 全选</label></p>"
                 "<p style='font-size:12px;color:#9fb3c0'>一键忽略覆盖全部真实待确认报警（含筛选范围外）；保留历史，并沿用忽略冷却规则。</p>"
                 "<table><tr><th></th><th>级别</th><th>摘要</th><th>来源</th><th>预警时间</th><th>采集时间</th><th>报告</th><th>状态</th><th>操作</th></tr>"
                 + (pend or "<tr><td colspan=9>无</td></tr>") + "</table></div>")
        body += ("<div class='card'><h2>钉群消息清单"
                 f"（{range_label}）</h2>"
                 f"<p style='font-size:12px'>{range_links}</p>"
                 + (orphan_html or "")
                 + (msg_out or "<p style='color:#9fb3c0'>无消息</p>")
                 + nav + "</div>")
        th = "<tr><th>级别</th><th>摘要</th><th>来源</th><th>预警时间</th><th>采集时间</th><th>报告</th><th>状态</th><th>操作</th></tr>"
        has_filter = bool(sev or kw or f_group or f_rule)
        hist = ""
        for title, st in (("无问题标注", "no_problem"), ("已确认", "acked"),
                          ("已忽略", "ignored"), ("已重新分析", "reanalyzed")):
            r_out = rows(st)
            hist += f"<h3>{title}</h3><table>{th}" + (r_out or "<tr><td colspan=8>无</td></tr>") + "</table>"
        body += (f"<details {'open' if has_filter else ''} style='margin:12px 0'>"
                 f"<summary style='cursor:pointer;color:#9fb3c0'>历史状态记录"
                 f"（无问题标注 / 已确认 / 已忽略 / 已重新分析）</summary>{hist}</details>")
        return page(body, len(app_ctx.notifier.pending()) or "")

    @app.get("/reports/by-path")
    def report_by_path(p: str):
        fp = os.path.join(app_ctx.cfg.workspace, p)
        return FileResponse(fp, media_type="text/markdown")

    @app.get("/reports/view", response_class=HTMLResponse)
    def report_view(p: str):
        from . import render as rdr
        base = os.path.normpath(app_ctx.cfg.workspace)
        fp = os.path.normpath(os.path.join(base, p))
        if not fp.startswith(base):
            return page("<div class='card'><h2>非法路径</h2></div>")
        data = rdr.load_report(app_ctx.cfg.workspace, os.path.relpath(fp, base))
        if data is None:
            return page("<div class='card'><h2>报告不存在</h2>"
                        f"<p style='color:#9fb3c0'>{rdr.esc(p)}</p></div>")
        return page(f"<h2 style='margin:0 0 12px'>{rdr.esc(data.get('title') or '分析报告')}</h2>"
                    + rdr.render_report_html(data, os.path.relpath(fp, base))
                    + "<script>async function createAoneReq(run,idx){"
                    "const d=await (await fetch('/api/aone_req/draft/'+run+'/'+idx)).json();"
                    "if(d.error){alert(d.error);return}"
                    "const proj=prompt('目标 Aone 需求空间（项目名/ID，可修改）：',d.project||'');"
                    "if(proj===null)return;"
                    "if(!confirm('确认创建 Aone 技术需求？\\n\\n标题：'+d.title+'\\n\\n描述预览：\\n'+d.desc.slice(0,500)+'\\n\\n点击确定后由引擎调用 aone-requirement-create 创建。'))return;"
                    "const r=await fetch('/api/aone_req/create/'+run+'/'+idx,{method:'POST',"
                    "headers:{'Content-Type':'application/json'},"
                    "body:JSON.stringify({title:d.title,desc:d.desc,project:proj})});"
                    "const j=await r.json();alert(j.submitted?'已提交创建，完成后报告页将显示需求链接':('失败：'+(j.error||'')));location.reload()}</script>")

    @app.post("/api/reanalyze/{run_id}")
    async def reanalyze(run_id: str, request: Request, bg: BackgroundTasks):
        data = await request.json()
        note = (data.get("note") or "").strip()
        if not note:
            return {"error": "请输入补充信息"}
        prep = app_ctx.pipeline._reanalyze_prepare(run_id, note)
        if not prep:
            return {"error": "原记录不存在"}
        new_run, ctx = prep
        # 消息卡片 run_id 跟随新 run；同报警数据（同业务id）的链式重分析也要跟上——
        # 否则第一次重分析失败后再次重分析时，卡片仍指向中间失败的 run，结论不可见
        _run0 = ctx["run0"]
        from . import matcher as _mt
        _oid = _run0["alert_oid"] or _mt.alert_oid_of(_run0["source_text"] or "")
        if _oid:
            db.exec("UPDATE messages SET run_id=? WHERE run_id=? OR run_id IN "
                    "(SELECT run_id FROM runs WHERE alert_oid=?)", new_run, run_id, _oid)
        else:
            db.exec("UPDATE messages SET run_id=? WHERE run_id=?", new_run, run_id)
        # 分析放后台：客户端断开不再中断分析
        bg.add_task(app_ctx.pipeline._reanalyze_execute, new_run, ctx)
        return {"new_run": new_run}

    @app.post("/api/rerun/{run_id}")
    async def api_rerun(run_id: str, bg: BackgroundTasks):
        run0 = app_ctx.db.one("SELECT run_id FROM runs WHERE run_id=?", run_id)
        if not run0:
            return {"error": "原记录不存在或无原始消息内容"}
        bg.add_task(app_ctx.pipeline.rerun, run_id)
        return {"submitted": True, "run_id": run_id}

    @app.get("/api/aone_req/draft/{run_id}/{idx}")
    def aone_req_draft(run_id: str, idx: int):
        from . import aone as aonemod
        return aonemod.draft(app_ctx.cfg, app_ctx.db, run_id, idx)

    @app.post("/api/aone_req/create/{run_id}/{idx}")
    async def aone_req_create(run_id: str, idx: int, request: Request, bg: BackgroundTasks):
        from . import aone as aonemod
        data = await request.json()
        title = (data.get("title") or "").strip()
        desc = (data.get("desc") or "").strip()
        project = (data.get("project") or "").strip()
        if not title or not desc:
            return {"error": "标题与描述不能为空（须经确认页确认）"}
        chk = aonemod.draft(app_ctx.cfg, app_ctx.db, run_id, idx)
        if chk.get("error"):
            return chk
        bg.add_task(aonemod.execute, app_ctx.cfg, app_ctx.db, run_id, idx,
                    title, desc, project)
        return {"submitted": True, "run_id": run_id}

    @app.post("/api/alerts/{alert_id}/trigger_solution")
    async def alert_trigger_solution(alert_id: str, request: Request):
        data = await request.json()
        code = (data.get("code") or "").strip()
        params = data.get("params") or {}
        if not code:
            return {"error": "缺少解决方案告警码"}
        a = db.one("SELECT * FROM alerts WHERE alert_id=?", alert_id)
        group = a["source_group"] if a else ""
        return app_ctx.pipeline.manual_trigger_solution(code, params, group)

    @app.post("/api/alerts/ignore_all")
    def alerts_ignore_all():
        return {"count": app_ctx.notifier.ignore_all()}

    @app.post("/api/replies/ignore_all")
    def replies_ignore_all():
        return {"count": app_ctx.pipeline.reject_all_replies()}

    @app.post("/alerts/{alert_id}/{op}")
    def alert_op(alert_id: str, op: str):
        if op == "ack":
            app_ctx.notifier.ack(alert_id)
        elif op == "ignore":
            app_ctx.notifier.ignore(alert_id)
        return {"ok": True}

    @app.get("/reports", response_class=HTMLResponse)
    def reports(kw: str = "", days: int = 30):
        from datetime import datetime, timedelta
        from .dingtalk import CST
        days = min(days, 30)
        cutoff = (datetime.now(CST) - timedelta(days=days)).isoformat(timespec="seconds")
        hits = []
        if kw:
            base = os.path.join(app_ctx.cfg.workspace, "reports")
            for root, _, files in os.walk(base):
                for fn in files:
                    if not fn.endswith(".md"):
                        continue
                    fp = os.path.join(root, fn)
                    try:
                        with open(fp, encoding="utf-8") as f:
                            if kw in f.read():
                                hits.append(os.path.relpath(fp, app_ctx.cfg.workspace))
                    except Exception:
                        pass
        rs = db.q("SELECT * FROM reports_meta WHERE created_at >= ? ORDER BY created_at DESC LIMIT 100", cutoff)
        links = " ".join(
            f"<a style='color:#7ee7b0' href='/reports?days={d}'>{label}</a>"
            for d, label in ((1, "1天"), (7, "7天"), (30, "30天")))
        body = (f"<div class='card'><h2>报告列表（最近 {days} 天）</h2>"
                f"<p>{links}</p>"
                f"<form method='get'><input type='hidden' name='days' value='{days}'>"
                f"<input name='kw' value='{kw}' placeholder='全文关键词搜索' style='width:260px'> "
                f"<button class='gray'>搜索</button></form>")
        if kw:
            body += "<p>命中文件：" + ("、".join(
                f"<a style='color:#7ee7b0' href='/reports/view?p={h}'>{h}</a>" for h in hits) or "无") + "</p>"
        body += ("<script>async function fb(id){const r=await fetch('/api/reports/'+id+'/feedback',"
                 "{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({state:'分析太简单'})});"
                 "const j=await r.json();alert(j.ok?'已记录反馈':'失败');location.reload()}</script>")
        body += "<table><tr><th>标题</th><th>时间</th><th>反馈</th><th>操作</th></tr>"
        for r in rs:
            body += (f"<tr><td><a style='color:#7ee7b0' href='/reports/{r['report_id']}'>{r['title']}</a></td>"
                     f"<td>{r['created_at']}</td><td>{r['feedback_state']}</td>"
                     f"<td><button class='gray' onclick=\"fb('{r['report_id']}')\">分析太简单</button></td></tr>")
        return page(body + "</table></div>")

    @app.post("/api/reports/{report_id}/feedback")
    async def report_feedback(report_id: str, request: Request):
        data = await request.json()
        state = (data.get("state") or "").strip()[:20]
        if not state:
            return {"error": "反馈内容不能为空"}
        r = db.one("SELECT report_id FROM reports_meta WHERE report_id=?", report_id)
        if r is None:
            return {"error": "报告不存在"}
        db.update("reports_meta", "report_id", report_id, feedback_state=state)
        db.audit("report", "feedback", state, "", None)
        return {"ok": True}

    @app.get("/reports/{report_id}", response_class=HTMLResponse)
    def report_file(report_id: str):
        from . import render as rdr
        r = db.one("SELECT file_path FROM reports_meta WHERE report_id=?", report_id)
        if r is None:
            return page("<div class='card'><h2>报告不存在</h2></div>")
        data = rdr.load_report(app_ctx.cfg.workspace, r["file_path"])
        if data is None:
            return page("<div class='card'><h2>报告文件已被清理</h2>"
                        f"<p style='color:#9fb3c0'>{rdr.esc(r['file_path'])}</p></div>")
        return page(f"<h2 style='margin:0 0 12px'>{rdr.esc(data.get('title') or '分析报告')}</h2>"
                    + rdr.render_report_html(data, r["file_path"]))

    @app.get("/authlist", response_class=HTMLResponse)
    def authlist_page(hours: int = 24):
        from datetime import datetime, timedelta
        from .dingtalk import CST
        hours = min(hours, 720)
        cutoff = (datetime.now(CST) - timedelta(hours=hours)).isoformat(timespec="seconds")
        body = """<script>
async function aop(op,i){if(op!='toggle'&&!confirm(op+' 该条目？'))return;
const r=await fetch('/api/authlist/'+op+'/'+i,{method:'POST'});const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function aedit(i){const y=prompt('粘贴该条目的完整 YAML（含 id/app/scope/feature/constraints 等）：');if(!y)return;
const r=await fetch('/api/authlist/edit/'+i,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({yaml:y})});
const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function aadd(){const y=prompt('粘贴新条目 YAML（含 id/app/scope/feature，写条目含 env/constraints/expiry/maxExecutions）：');if(!y)return;
const r=await fetch('/api/authlist/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({yaml:y})});
const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function amax(i){const v=prompt('新的执行上限 maxExecutions（留空=不限制，输入非负整数）：');if(v===null)return;
const r=await fetch('/api/authlist/maxexec/'+i,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({max:v})});
const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function confirmExec(id){if(!confirm('确认执行该写操作？线上写操作将真实执行命令。'))return;
const r=await fetch('/api/auth_exec/'+id+'/confirm',{method:'POST'});const j=await r.json();
toast(j.result||j.error||'已提交');setTimeout(()=>location.reload(),600)}
function toast(msg){const d=document.createElement('div');d.textContent=msg;
d.style.cssText='position:fixed;top:16px;left:50%;transform:translateX(-50%);background:#1f6feb;color:#fff;padding:10px 18px;border-radius:8px;z-index:99;box-shadow:0 4px 16px rgba(0,0,0,.4)';
document.body.appendChild(d);setTimeout(()=>d.remove(),2500)}
function watchExecuting(){if(document.querySelector('[data-exec="executing"]'))setTimeout(()=>location.reload(),3000)}
window.addEventListener('load',watchExecuting)
</script>"""
        wd = bool(app_ctx.cfg.agent.get("writes_disabled", False))
        body += (f"<div class='card'><h2>三维授权清单（应用 × 读/写 × 具体功能）</h2>"
                 f"<p class='{'err' if wd else 'ok'}'>写操作紧急开关：{'已禁用' if wd else '正常'}</p>"
                 f"<table><tr><th>应用</th><th>读/写</th><th>功能</th><th>env</th><th>上限</th><th>已用</th><th>到期</th><th>启用</th><th>操作</th></tr>")
        for i, e in enumerate(app_ctx.cfg.auth_entries):
            mx = e.get("maxExecutions")
            used = db.count_exec(e.get("id")) if e.get("scope") == "write" else "-"
            mx_txt = "-" if mx is None else str(mx)
            if mx is not None and isinstance(used, int) and used >= mx:
                mx_cls = "err"
            else:
                mx_cls = "ok"
            exp = (e.get("expiry") or "-")[:10]
            body += (f"<tr><td>{e.get('app')}</td><td>{e.get('scope')}</td><td>{e.get('feature')}</td>"
                     f"<td>{e.get('env','-')}</td><td class='{mx_cls}'>{mx_txt}</td><td>{used}</td><td>{exp}</td>"
                     f"<td class=\"{'ok' if e.get('enabled') else 'err'}\">{e.get('enabled')}</td>"
                     f"<td><button class='gray' onclick=\"aop('toggle',{i})\">启停</button> "
                     f"<button class='gray' onclick=\"amax({i})\">改上限</button> "
                     f"<button class='gray' onclick=\"aedit({i})\">编辑</button> "
                     f"<button class='red' onclick=\"aop('delete',{i})\">删除</button></td></tr>")
        body += ("</table><p><button onclick='aadd()'>新增条目</button> "
                 "<span style='color:#9fb3c0;font-size:12px'>保存即热加载生效；变更写入审计日志</span></p></div>")
        pend = db.q("SELECT * FROM auth_exec WHERE exec_result='pending_confirm' AND ts >= ? ORDER BY id DESC LIMIT 20", cutoff)
        body += ("<div class='card'><h2>待二次确认的写操作（env=online 强制确认；计划步骤须严格按序执行）</h2>"
                 "<table><tr><th>条目</th><th>计划步骤</th><th>run</th><th>时间</th><th>操作</th></tr>")
        for h in pend:
            try:
                pl = json.loads(h["payload"] or "{}")
            except Exception:
                pl = {}
            if pl.get("plan_id"):
                step_txt = (f"{pl.get('plan_id', '').split(':')[-1]} "
                            f"第{pl.get('step_no')}步·{pl.get('step_name', '')}")
            else:
                step_txt = "-"
            body += (f"<tr><td>{h['entry_id']}</td><td style='font-size:11px'>{step_txt}</td>"
                     f"<td>{h['run_id']}</td><td>{h['ts']}</td>"
                     f"<td><button onclick=\"confirmExec({h['id']})\">确认执行</button></td></tr>")
        body += "</table></div>"
        rung = db.q("SELECT * FROM auth_exec WHERE exec_result='executing' AND ts >= ? ORDER BY id DESC LIMIT 20", cutoff)
        body += ("<div class='card'><h2>执行中的写操作（后台运行，页面自动刷新结果）</h2>"
                 "<table><tr><th>条目</th><th>计划步骤</th><th>run</th><th>时间</th><th>状态</th></tr>")
        for h in rung:
            try:
                pl = json.loads(h["payload"] or "{}")
            except Exception:
                pl = {}
            step_txt = (f"{pl.get('plan_id', '').split(':')[-1]} 第{pl.get('step_no')}步·{pl.get('step_name', '')}"
                        if pl.get("plan_id") else "-")
            body += (f"<tr><td>{h['entry_id']}</td><td style='font-size:11px'>{step_txt}</td>"
                     f"<td>{h['run_id']}</td><td>{h['ts']}</td>"
                     f"<td data-exec='executing' class='warn'>后台执行中…</td></tr>")
        body += "</table></div>"
        hist = db.q("SELECT * FROM auth_exec WHERE ts >= ? ORDER BY id DESC LIMIT 50", cutoff)
        links = " ".join(
            f"<a style='color:#7ee7b0' href='/authlist?hours={h}'>{label}</a>"
            for h, label in ((24, "24小时"), (168, "7天"), (720, "30天")))
        body += f"<p>{links}</p>"
        body += "<div class='card'><h2>判定/执行历史</h2><table>"
        for h in hist:
            body += f"<tr><td>{h['entry_id']}</td><td>{h['action_type']}</td><td>{'命中' if h['matched'] else '未命中'}</td><td>{h['reject_reason']}</td><td>{h['exec_result']}</td></tr>"
        return page(body + "</table></div>")

    @app.post("/api/authlist/{op}/{idx}")
    def authlist_op(op: str, idx: int):
        from . import configsync
        ws = app_ctx.cfg.workspace
        entries = configsync.load_auth(ws)
        if idx < 0 or idx >= len(entries):
            return {"error": "索引越界"}
        if op == "toggle":
            entries[idx]["enabled"] = not entries[idx].get("enabled", False)
        elif op == "delete":
            entries.pop(idx)
        else:
            return {"error": "未知操作"}
        configsync.save_auth(ws, entries)
        _reload()
        db.audit("auth", f"entry_{op}", entries[idx].get("id", "") if op == "toggle" else str(idx), "", None)
        return {"ok": True}

    @app.post("/api/authlist/maxexec/{idx}")
    async def authlist_maxexec(idx: int, request: Request):
        from . import configsync
        data = await request.json()
        entries = configsync.load_auth(app_ctx.cfg.workspace)
        if idx < 0 or idx >= len(entries):
            return {"error": "索引越界"}
        raw = str(data.get("max", "")).strip()
        if raw == "":
            entries[idx].pop("maxExecutions", None)
            new = None
        else:
            try:
                new = int(raw)
                if new < 0:
                    raise ValueError
            except Exception:
                return {"error": "maxExecutions 必须是非负整数，或留空表示不限制"}
            entries[idx]["maxExecutions"] = new
        configsync.save_auth(app_ctx.cfg.workspace, entries)
        _reload()
        db.audit("auth", "entry_maxexec_updated", entries[idx].get("id", ""),
                 f"maxExecutions={new}", None)
        return {"ok": True, "maxExecutions": new}

    @app.post("/api/authlist/edit/{idx}")
    async def authlist_edit(idx: int, request: Request):
        import yaml as _yaml
        from . import configsync
        data = await request.json()
        try:
            e = _yaml.safe_load(data.get("yaml") or "")
        except Exception as ex:
            return {"error": f"YAML 解析失败：{ex}"}
        if not isinstance(e, dict) or not all(e.get(k) for k in ("id", "app", "scope", "feature")):
            return {"error": "条目必须包含 id/app/scope/feature"}
        entries = configsync.load_auth(app_ctx.cfg.workspace)
        if idx < 0 or idx >= len(entries):
            return {"error": "索引越界"}
        entries[idx] = e
        configsync.save_auth(app_ctx.cfg.workspace, entries)
        _reload()
        db.audit("auth", "entry_edited", e["id"], "", None)
        return {"ok": True}

    @app.post("/api/authlist/add")
    async def authlist_add(request: Request):
        import yaml as _yaml
        from . import configsync
        data = await request.json()
        try:
            e = _yaml.safe_load(data.get("yaml") or "")
        except Exception as ex:
            return {"error": f"YAML 解析失败：{ex}"}
        if not isinstance(e, dict) or not all(e.get(k) for k in ("id", "app", "scope", "feature")):
            return {"error": "条目必须包含 id/app/scope/feature"}
        entries = configsync.load_auth(app_ctx.cfg.workspace)
        if any(x.get("id") == e["id"] for x in entries):
            return {"error": "条目 id 已存在"}
        entries.append(e)
        configsync.save_auth(app_ctx.cfg.workspace, entries)
        _reload()
        db.audit("auth", "entry_added", e["id"], "", None)
        return {"ok": True}

    @app.get("/inbox", response_class=HTMLResponse)
    def inbox_hub(source: str = "", itype: str = "", state: str = "", kw: str = "",
                  days: str = "3", page_n: str = "1", per: str = "20",
                  group: str = ""):
        """统一收件箱（D6 设计 §5.1）：消息中枢两大分类——钉群消息（@我+报警群，
        消息维度）/ 私聊消息（一对一单聊，会话维度聚合）。@我群消息不进任何
        私聊视图（V28 边界修正）。动作仍留在旧页（Phase 3 才迁移）。"""
        from . import inbox as ib
        from . import render as rdr
        import urllib.parse as _u
        _u_quote = _u.quote
        days = _int(days, 3)
        days = days if days in (1, 3, 7, 30) else 3
        page_n = _int(page_n, 1)
        per = _int(per, 20)
        if source not in ("private", "group", "at_me", "alert"):
            source = ""
        if itype not in ("consult", "execute"):
            itype = ""
        if state not in ("pending", "reply", "auth", "done", "ignored"):
            state = ""

        # ---------- 私聊分类：一对一会话聚合视图 ----------
        if source == "private":
            from . import storage as st
            per = per if per in (20, 50, 100) else 20
            # days=0 不加时间窗：旧 /private 会话视图即全量会话（过期草稿在
            # 30 天保留期边缘，按天过滤会把「已过期」会话藏起来）
            rows, total, pend, expd, concl = ib.private_sessions(
                db, app_ctx.cfg, kw=kw, days=0,
                limit=per, offset=(max(1, page_n) - 1) * per)
            collect_on = bool(app_ctx.cfg.dingtalk.get("private_collect", True))
            ign_days, rep_days = _private_retention(app_ctx.cfg)
            cards = ""
            for s in rows:
                sess = s["sess"]
                name = sess[len("私聊:"):] if sess.startswith("私聊:") else sess
                lm = db.one("SELECT source_text FROM messages WHERE group_name=? "
                            "ORDER BY received_at DESC, rowid DESC LIMIT 1", sess)
                preview = rdr.esc((lm["source_text"] or "") if lm else "")[:80]
                p_cnt, e_cnt = pend.get(sess, 0), expd.get(sess, 0)
                stat = (f"<span class='{'warn' if p_cnt else 'ok'}'>待回复 {p_cnt}</span>"
                        + (f" · <span class='err'>已过期 {e_cnt}</span>" if e_cnt else "")
                        + f" · 未分析 {s['unanalyzed']}")
                cards += (
                    f"<div class='card' style='cursor:pointer' "
                    f"onclick=\"location.href='/private/conv?sess={_u_quote(sess)}'\">"
                    f"<div style='display:flex;gap:10px;align-items:center;flex-wrap:wrap'>"
                    f"<input type='checkbox' class='sel' value='{_u_quote(sess)}' "
                    f"onclick=\"event.stopPropagation()\" onchange='pvtTrack(this)' "
                    f"style='accent-color:#7c3aed' title='勾选以批量删除（跨页累计）'>"
                    f"<span style='background:#7c3aed;border-radius:4px;padding:1px 8px'>私聊</span>"
                    f"<b style='font-size:14px'>{rdr.esc(name)}</b>"
                    f"<span style='color:#9fb3c0;font-size:12px'>{s['msg_cnt']} 条 · "
                    f"{rdr.esc((s['last_at'] or '')[5:16].replace('T', ' '))}</span></div>"
                    f"<div style='margin-top:6px;font-size:13px;color:#9fb3c0'>最近：{preview}</div>"
                    f"<div style='margin-top:4px;font-size:12px'>{stat}</div>"
                    + (f"<div style='margin-top:4px;font-size:12px;color:#7ee7b0'>最近结论："
                       f"{rdr.esc((concl.get(sess) or '')[:100])}</div>"
                       if concl.get(sess) else "") + "</div>")
            usage = st.private_usage(db)
            kb = usage["bytes"] / 1024
            usage_txt = (f"占用约 {kb / 1024:.1f} MB" if kb > 1024 else f"占用约 {kb:.0f} KB")
            head = ("<h2>消息中枢 · 私聊消息</h2>" + _inbox_tabs(source)
                    + "<p>仅一对一单聊会话（采集" + ("开启" if collect_on else "关闭")
                    + "，机器人播报不采集）。<button class='gray' onclick=\"pvtToggle()\">"
                    + ("关闭" if collect_on else "开启") + "私聊采集</button></p>"
                    + f"<p style='color:#9fb3c0;font-size:12px'>会话 {total} · "
                      f"消息 {usage['messages']} · 待回复 {sum(pend.values())} · {usage_txt}。"
                      "分析结论授权发送前只呈现不发送；闲聊（未命中工作关键词）只记录不分析。</p>"
                    + f"<p><button class='gray' onclick=\"pvtCleanup()\">清理过期未采纳"
                      f"（忽略/超期 &gt;{ign_days} 天，已回复保留 {rep_days} 天）</button>"
                      " · <label style='cursor:pointer;font-size:12px'>"
                      "<input type='checkbox' id='pvtAllPage' onchange='pvtSelPage(this)'>"
                      "全选本页</label> "
                      "<button class='gray' style='font-size:11px;padding:2px 8px' "
                      "onclick='pvtSelAllIds()'>全部勾选（跨页）</button> "
                      "<button onclick='pvtBulkDelete()'>删除选中会话</button> "
                      "<span id='pvtSelCount' style='color:#a78bfa'></span>"
                      "<button class='gray' style='font-size:11px;padding:2px 8px' "
                      "onclick='pvtSelClear()'>清空选择</button>"
                      "<span style='color:#9fb3c0;font-size:12px'>（勾选跨页累计；"
                      "会话全部消息及关联分析/待回复草稿一并删除，不可恢复）</span></p>")
            js = """<script>
async function pvtToggle(){try{
const r=await fetch('/api/settings/private_collect_toggle',{method:'POST'});
const j=await r.json();if(j.error)throw new Error(j.error);
alert('已'+(j.private_collect?'开启':'关闭')+'私聊采集');location.reload();
}catch(e){alert('操作失败：'+e.message)}}
async function pvtCleanup(){try{
let r=await fetch('/api/private/cleanup_preview');let j=await r.json();
if(j.error)throw new Error(j.error);
if(!confirm('清理过期未采纳数据：忽略/超期草稿 '+j.stale_runs+' 个会话、未分析闲聊 '
+j.irrelevant_messages+' 条（超 '+j.ignored_days+' 天）；已回复结论保留 '+j.replied_days
+' 天，待处理草稿不受影响。确认清理？'))return;
r=await fetch('/api/private/cleanup',{method:'POST'});j=await r.json();
if(j.error)throw new Error(j.error);alert('已清理 '+(j.messages)+' 条消息');location.reload();
}catch(e){alert('清理失败：'+e.message)}}
const PVT_KEY='inboxBulkSessions';
const pvtLoad=()=>{try{return JSON.parse(localStorage.getItem(PVT_KEY))||[]}catch(e){return[]}};
const pvtSave=a=>localStorage.setItem(PVT_KEY,JSON.stringify(a));
function pvtSelUI(){const s=pvtLoad();
const all=[...document.querySelectorAll('.sel')];
all.forEach(x=>{if(s.includes(x.value))x.checked=true});
const pg=document.getElementById('pvtAllPage');
if(pg)pg.checked=all.length>0&&all.every(x=>x.checked);
const el=document.getElementById('pvtSelCount');
if(el)el.textContent=s.length?('已选 '+s.length+' 个会话（跨页累计）'):''}
function pvtTrack(cb){let s=pvtLoad();
if(cb.checked){if(!s.includes(cb.value))s.push(cb.value)}
else{s=s.filter(x=>x!==cb.value)}
pvtSave(s);pvtSelUI()}
function pvtSelPage(cb){let s=pvtLoad();
document.querySelectorAll('.sel').forEach(x=>{
if(cb.checked){if(!s.includes(x.value))s.push(x.value)}
else{s=s.filter(v=>v!==x.value)}
x.checked=cb.checked});
pvtSave(s);pvtSelUI()}
function pvtSelClear(){pvtSave([]);
document.querySelectorAll('.sel').forEach(x=>x.checked=false);
const pg=document.getElementById('pvtAllPage');if(pg)pg.checked=false;pvtSelUI()}
async function pvtSelAllIds(){try{
const r=await fetch('/api/inbox/ids'+location.search);
const j=await r.json();if(j.error)throw new Error(j.error);
pvtSave(j.sessions||[]);pvtSelUI();
alert('已勾选当前筛选下全部 '+(j.sessions||[]).length+' 个会话（共 '+j.total+' 个，跨页累计）')
}catch(e){alert('全部勾选失败：'+e.message)}}
async function pvtBulkDelete(){const ss=pvtLoad();
if(!ss.length){alert('请先勾选要删除的会话');return}
if(!confirm('删除已选的 '+ss.length+' 个私聊会话（跨页累计）？会话内全部消息及'
+'关联分析 run、待回复草稿将一并删除，不可恢复。'))return;
let msgs=0,runs=0,err=null;
for(let i=0;i<ss.length;i+=400){try{
const r=await fetch('/api/inbox/bulk_delete',{method:'POST',
headers:{'Content-Type':'application/json'},
body:JSON.stringify({sessions:ss.slice(i,i+400)})});
const j=await r.json();if(j.error)throw new Error(j.error);
msgs+=j.messages;runs+=j.runs}catch(e){err=e;break}}
if(err){alert('部分删除失败：'+err.message+'（已删 '+msgs+' 条消息），选择已保留可重试');return}
pvtSave([]);alert('已删除 '+msgs+' 条消息'+(runs?('，含 '+runs+' 个分析 run'):''));location.reload()}
pvtSelUI();
</script>"""
            pvt_flt = ("<form method='get' action='/inbox' style='display:flex;gap:8px;"
                       "align-items:center;font-size:12px;margin:6px 0'>"
                       "<input type='hidden' name='source' value='private'>"
                       "<input name='kw' style='width:200px' "
                       "placeholder='按人名/消息内容模糊筛选' value='" + rdr.esc(kw) + "'>"
                       "<button class='gray' style='font-size:11px;padding:2px 8px'>筛选</button>"
                       "</form>")
            body = head + pvt_flt + _pager("/inbox", {"source": "private", "kw": kw, "days": days},
                                  total, per, page_n) + (
                cards or "<p style='color:#9fb3c0'>暂无私聊会话。</p>") + js
            return page(body)

        # ---------- 全部 / 钉群分类：消息维度列表 ----------
        items, total = ib.collect(db, app_ctx.cfg, source=source, itype=itype,
                                  state=state, kw=kw, days=days)
        # 群/会话筛选（钉群下拉）：选项取当前其余筛选结果中的去重会话名，
        # 选中后精确匹配 group_name
        group_opts, _seen = [], set()
        for it in items:
            gn = it["msg"]["group_name"]
            if gn not in _seen:
                _seen.add(gn)
                group_opts.append(gn)
        if group:
            items = [it for it in items if it["msg"]["group_name"] == group]
            total = len(items)
        counts = ib.state_counts(items)
        per = per if per in (20, 50, 100) else 20
        pages = max(1, (total + per - 1) // per)
        page_n = max(1, min(page_n, pages))
        page_items = items[(page_n - 1) * per: page_n * per]

        def opt(val, cur, label):
            sel = " selected" if val == cur else ""
            return f"<option value='{val}'{sel}>{label}</option>"

        tabs = _inbox_tabs(source)
        gopts = ("<select name='group'>" + opt("", group, "群/会话·全部")
                 + "".join(f"<option value='{rdr.esc(g)}'"
                           + (" selected" if g == group else "") + ">"
                           + rdr.esc(g) + "</option>" for g in group_opts)
                 + "</select>")
        flt = ("<form method='get' action='/inbox' style='display:flex;gap:8px;"
               "flex-wrap:wrap;align-items:center;font-size:12px'>"
               "<input type='hidden' name='source' value='" + rdr.esc(source) + "'>"
               "<select name='source'>" + opt("", source, "来源·全部")
               + opt("group", source, "钉群（@我+报警）")
               + opt("private", source, "私聊（一对一）")
               + opt("at_me", source, "钉群·仅@我") + opt("alert", source, "钉群·仅报警") + "</select>"
               + gopts +
               "<select name='itype'>" + opt("", itype, "类型·全部")
               + opt("consult", itype, "咨询") + opt("execute", itype, "执行") + "</select>"
               "<select name='state'>" + opt("", state, "状态·全部")
               + opt("pending", state, f"待处理（{counts['pending']}）")
               + opt("reply", state, f"待确认回复（{counts['reply']}）")
               + opt("auth", state, f"待授权执行（{counts['auth']}）")
               + opt("done", state, f"已闭环（{counts['done']}）")
               + opt("ignored", state, f"已忽略（{counts['ignored']}）") + "</select>"
               "<select name='days'>" + "".join(opt(d, days, f"近{d}天")
                                                 for d in (1, 3, 7, 30)) + "</select>"
               "<input name='kw' style='width:120px' placeholder='关键词' value='"
               + rdr.esc(kw) + "'>"
               "<button class='gray' style='font-size:11px;padding:2px 8px'>筛选</button>"
               "</form>")
        nh = counts["needs_human"]
        stat = ("<p style='font-size:12px'>" +
                (f"<span class='err' style='font-weight:bold'>需人工介入 {nh}"
                 f"（置顶）</span> · " if nh else "") +
                f"<span class='warn'>待处理 {counts['pending']}</span> · "
                f"待回复 {counts['reply']} · 待授权 {counts['auth']} · "
                f"已闭环 {counts['done']} · 已忽略 {counts['ignored']} · "
                f"共 {total} 条（读时推导，动作在旧页处理）</p>")
        cards = ""
        for it in page_items:
            m = it["msg"]
            name = (m["group_name"][len("私聊:"):] if m["group_name"].startswith("私聊:")
                    else m["group_name"])
            src_txt = {"private": f"私聊·{rdr.esc(name)}",
                       "at_me": f"{rdr.esc(m['group_name'])}@我",
                       "alert": f"报警·{rdr.esc(m['group_name'])}"}[it["source"]]
            src_badge = (f"<span style='background:#7c3aed;border-radius:4px;"
                         f"padding:1px 8px'>私聊</span>" if it["source"] == "private" else
                         (f"<span style='background:#22303a;border-radius:4px;"
                          f"padding:1px 8px'>@我</span>" if it["source"] == "at_me" else
                          "<span style='background:#b45309;border-radius:4px;"
                          "padding:1px 8px'>报警</span>"))
            itag = ({"consult": "咨询", "execute": "执行"}.get(it["intent_type"])
                    or "未分类")
            itag_cls = "ok" if it["intent_type"] == "consult" else (
                "warn" if it["intent_type"] == "execute" else "")
            ask = (it["intent"] or {}).get("ask") or ""
            intent_html = (f"<span class='{itag_cls}' style='font-size:11px'>[{itag}]</span>"
                           + (f"<span style='color:#9fb3c0;font-size:11px'>"
                              f"{rdr.esc(ask[:30])}</span>" if ask else ""))
            sev = (f"<span class='err' style='font-weight:bold'>{rdr.esc(it['severity'])}"
                   f"</span>" if it["severity"] and it["severity"] != "OK" else "")
            rp = (m.get("report_path") if isinstance(m, dict) else None)
            rep_link = (f"<a style='color:#7ee7b0;font-size:12px' "
                        f"href='/reports/view?p={rdr.esc(rp)}'>报告</a>" if rp else "")
            href, href_txt = ib.action_href(it)
            act_link = (f"<a style='color:#7ee7b0;font-size:12px' "
                        f"href='{rdr.esc(href)}'>{rdr.esc(href_txt)}</a>"
                        if href and href_txt else "")
            retry_btns = ""
            if it["state"] == "failed_retry" and m.get("run_id"):
                retry_btns = (f"<button class='gray' style='font-size:11px;padding:1px 8px' "
                              f"onclick=\"inboxRerun('{rdr.esc(m['run_id'])}')\">重试分析</button> "
                              f"<button class='gray' style='font-size:11px;padding:1px 8px' "
                              f"onclick=\"inboxReanalyze('{rdr.esc(m['run_id'])}')\">补充线索重新分析</button>")
            detail_link = (f"<a style='color:#38bdf8;font-size:12px' "
                           f"href='/inbox/detail?msg_id={_u_quote(m['msg_id'])}'>详情</a>")
            text = (m["source_text"] or "").strip()
            preview = rdr.esc(text[:100] + ("…" if len(text) > 100 else ""))
            ents = ib.entities_of(it["intent"])
            ent_html = ("　".join(f"<span style='color:#9fb3c0'>{lb}:{rdr.esc(v)}</span>"
                                  for lb, v in ents[:6]))
            border = ("border:1px solid #f87171;border-left:4px solid #f87171"
                      if it["state"] == "needs_human" else
                      "border:1px solid #22303a;border-left:4px solid #22303a")
            rule_note = ""
            if not m["run_id"] and m.get("matched_rule"):
                rr = ib.skip_reason(m["matched_rule"])
                rule_note = (f"<span style='color:#9fb3c0;font-size:11px' "
                             f"title='注记规则: {rdr.esc(m['matched_rule'])}'>"
                             f"（{rdr.esc(rr)}）</span>")
            why_attr = ("class='err'" if it["state"] in ("needs_human", "failed_retry")
                        else "style='color:#9fb3c0'")
            cards += (
                f"<div style='{border};border-radius:8px;padding:10px;margin-bottom:8px;"
                f"background:#161d21'>"
                f"<div style='display:flex;gap:10px;flex-wrap:wrap;align-items:center;"
                f"font-size:12px'>"
                f"<input type='checkbox' class='sel' value='{_u_quote(m['msg_id'])}' "
                f"onchange='inboxTrack(this)' style='accent-color:#38bdf8' "
                f"title='勾选以批量删除（跨页累计）'>"
                f"{src_badge}<span style='color:#e6edf3'>{src_txt}</span>"
                f"<span class='{it['state_cls']}' style='font-weight:bold'>"
                f"{it['state_label']}</span>{intent_html}{sev}"
                f"<span style='color:#9fb3c0;font-size:11px' "
                f"title='消息时间（预警时间/钉群消息时间优先，非采集时间）'>"
                f"{rdr.esc((it['eff'] or '')[5:16])}</span>"
                f"{rule_note}<span style='flex:1'></span>{rep_link} {retry_btns} {act_link} {detail_link}</div>"
                f"<div style='margin-top:6px;font-size:13px;color:#9fb3c0'>{preview}</div>"
                + (f"<div style='margin-top:2px;font-size:11px' {why_attr}>"
                   f"原因：{rdr.esc(it['why'])}</div>" if it["why"] else "")
                + (f"<div style='margin-top:4px;font-size:11px'>{ent_html}</div>"
                   if ent_html else "")
                + (f"<details style='margin-top:4px'><summary style='cursor:pointer;"
                   f"color:#9fb3c0;font-size:11px'>原文与上下文</summary>"
                   f"<pre>{rdr.esc(text[:1200])}</pre></details>" if len(text) > 100 else "")
                + "</div>")
        bulk_bar = ("<div style='margin:8px 0;display:flex;gap:10px;align-items:center;"
                    "font-size:12px;flex-wrap:wrap'>"
                    "<label style='cursor:pointer'><input type='checkbox' "
                    "id='selAllPage' onchange='inboxSelPage(this)'>全选本页</label>"
                    "<button class='gray' style='font-size:11px;padding:2px 8px' "
                    "onclick='inboxSelAllIds()'>全部勾选（跨页，按当前筛选）</button>"
                    "<button class='gray' style='font-size:11px;padding:2px 8px' "
                    "onclick='inboxBulkDelete()'>删除选中</button>"
                    "<span id='selCount' style='color:#38bdf8'></span>"
                    "<button class='gray' style='font-size:11px;padding:2px 8px' "
                    "onclick='inboxSelClear()'>清空选择</button>"
                    "<span style='color:#9fb3c0'>勾选跨页/跨筛选累计，删除时一并提交</span>"
                    "</div>")
        bulk_js = """<script>
const SEL_KEY='inboxBulkMsgIds';
const selLoad=()=>{try{return JSON.parse(localStorage.getItem(SEL_KEY))||[]}catch(e){return[]}};
const selSave=a=>localStorage.setItem(SEL_KEY,JSON.stringify(a));
function inboxSelUI(){const s=selLoad();
const all=[...document.querySelectorAll('.sel')];
all.forEach(x=>{if(s.includes(x.value))x.checked=true});
const pg=document.getElementById('selAllPage');
if(pg)pg.checked=all.length>0&&all.every(x=>x.checked);
const el=document.getElementById('selCount');
if(el)el.textContent=s.length?('已选 '+s.length+' 条（跨页累计）'):''}
function inboxTrack(cb){let s=selLoad();
if(cb.checked){if(!s.includes(cb.value))s.push(cb.value)}
else{s=s.filter(x=>x!==cb.value)}
selSave(s);inboxSelUI()}
function inboxSelPage(cb){let s=selLoad();
document.querySelectorAll('.sel').forEach(x=>{
if(cb.checked){if(!s.includes(x.value))s.push(x.value)}
else{s=s.filter(v=>v!==x.value)}
x.checked=cb.checked});
selSave(s);inboxSelUI()}
function inboxSelClear(){selSave([]);
document.querySelectorAll('.sel').forEach(x=>x.checked=false);
const pg=document.getElementById('selAllPage');if(pg)pg.checked=false;inboxSelUI()}
async function inboxSelAllIds(){try{
const r=await fetch('/api/inbox/ids'+location.search);
const j=await r.json();if(j.error)throw new Error(j.error);
selSave(j.msg_ids||[]);inboxSelUI();
alert('已勾选当前筛选下全部 '+(j.msg_ids||[]).length+' 条（共 '+j.total+' 条，跨页累计）')
}catch(e){alert('全部勾选失败：'+e.message)}}
async function inboxBulkDelete(){const ids=selLoad();
if(!ids.length){alert('请先勾选要删除的消息');return}
if(!confirm('删除已选的 '+ids.length+' 条消息（跨页/跨筛选累计）？'
+'关联的分析 run 与待回复草稿将一并删除，不可恢复。'))return;
let msgs=0,runs=0,err=null;
for(let i=0;i<ids.length;i+=400){try{
const r=await fetch('/api/inbox/bulk_delete',{method:'POST',
headers:{'Content-Type':'application/json'},
body:JSON.stringify({msg_ids:ids.slice(i,i+400)})});
const j=await r.json();if(j.error)throw new Error(j.error);
msgs+=j.messages;runs+=j.runs}catch(e){err=e;break}}
if(err){alert('部分删除失败：'+err.message+'（已删 '+msgs+' 条），选择已保留可重试');return}
selSave([]);alert('已删除 '+msgs+' 条消息'+(runs?('，含 '+runs+' 个分析 run'):''));location.reload()}
async function inboxRerun(run){if(!confirm('按原始报警重新执行分析？'))return;try{
const r=await fetch('/api/rerun/'+run,{method:'POST'});const j=await r.json();
if(j.error){alert('失败：'+j.error);return}
alert('已提交重跑，后台执行中');location.reload()}catch(e){alert('触发失败：'+e.message)}}
async function inboxReanalyze(run){const note=prompt('补充你的判断/线索（如怀疑原因、订单信息、期望结论），将携带该输入重新触发分析：');
if(note===null)return;if(!note.trim()){alert('补充信息不能为空');return}try{
const r=await fetch('/api/reanalyze/'+run,{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({note:note})});const j=await r.json();
if(j.error){alert('失败：'+j.error);return}
alert('已触发重新分析：'+j.new_run);location.reload()}catch(e){alert('触发失败：'+e.message)}}
inboxSelUI();
</script>"""
        body = ("<h2>消息中枢 · 统一收件箱</h2>" + tabs + flt + stat + bulk_bar
                + _pager("/inbox", {"source": source, "itype": itype, "state": state,
                                    "kw": kw, "days": days, "group": group},
                         total, per, page_n)
                + (cards or "<p style='color:#9fb3c0'>当前筛选条件下没有消息。</p>")
                + bulk_js)
        return page(body)

    @app.get("/inbox/detail", response_class=HTMLResponse)
    def inbox_detail(msg_id: str):
        """消息详情（设计 §5.1）：原文+实体、分析结论+证据+报告链接、执行链
        三级卡片（L1 方案 / L2 工具+参数预览 / L3 授权状态，读时推导）、回复草稿。
        Phase 2 读视图：动作仍留在旧页（/replies /authlist），批次六补方案草稿。"""
        import urllib.parse as _u
        from . import inbox as ib
        from . import render as rdr
        m = db.one("SELECT * FROM messages WHERE msg_id=?", msg_id)
        if m is None:
            return page("<p class='err'>消息不存在。</p>")
        m = dict(m)
        run = None
        if m["run_id"]:
            row = db.one("SELECT * FROM runs WHERE run_id=?", m["run_id"])
            run = dict(row) if row else None
        it = {"state": "", "msg": m}
        if m["run_id"]:
            wr_rows = [dict(x) for x in db.q(
                "SELECT * FROM auth_exec WHERE run_id=? AND action_type!='message_write' ORDER BY id", m["run_id"])]
            state = ib.derive_state(m, run,
                                    [dict(a) for a in db.q(
                                        "SELECT * FROM alerts WHERE run_id=?", m["run_id"])],
                                    [dict(x) for x in db.q(
                                        "SELECT * FROM auth_exec WHERE run_id=? AND action_type='message_write' ORDER BY id", m["run_id"])],
                                    wr_rows)
            it["state"] = state
            it["why"] = ((wr_rows[-1] or {}).get("reject_reason")
                         if state == "needs_human" and wr_rows else "")
        else:
            it["why"] = ""
        chain = ib.chain_of(db, app_ctx.cfg, m)
        meta = ib.STATE_META.get(it["state"], ("未知", "", ""))
        intent = chain.get("intent") or {}
        itype = m["intent_type"] or (intent or {}).get("type") or ""

        head = (f"<p style='font-size:12px'><a style='color:#7ee7b0' href='/inbox'>← 返回消息中枢</a></p>"
                f"<h2>消息详情</h2>"
                f"<p><span class='{meta[1]}' style='font-weight:bold'>{meta[0]}</span>　"
                f"<span style='color:#9fb3c0'>{rdr.esc(m['group_name'])} · "
                f"{rdr.esc((m['received_at'] or '')[5:16].replace('T', ' '))}</span></p>")
        if it["state"] == "needs_human":
            head = ("<div class='card' style='border:1px solid #f87171'>"
                    "<p class='err' style='font-weight:bold'>需人工介入"
                    + (f"　原因：{rdr.esc((it.get('why') or '')[:120])}" if it.get("why") else "")
                    + "</p></div>" + head)

        orig = (f"<div class='card'><h3>原文与实体</h3>"
                f"<pre>{rdr.esc((m['source_text'] or '')[:1200])}</pre>"
                + ("<p style='font-size:12px'>" + "　".join(
                    f"<span class='ok'>{lb}:{rdr.esc(v)}</span>"
                    for lb, v in ib.entities_of(intent)) + "</p>"
                   if ib.entities_of(intent) else "")
                + (f"<p style='font-size:12px;color:#9fb3c0'>意图：[{itype or '未分类'}]"
                   + (f" {rdr.esc(str(intent.get('ask') or '')[:60])}" if intent.get("ask") else "")
                   + f"　规则：{rdr.esc(m['matched_rule'] or '')}</p>"
                   if itype or m["matched_rule"] else "")
                + "</div>")

        rep = chain.get("report") or {}
        concl = (f"<div class='card'><h3>分析结论与证据</h3>"
                 + (f"<p>{rdr.esc(str(rep.get('conclusion') or rep.get('summary') or '')[:600])}</p>"
                    if (rep.get("conclusion") or rep.get("summary")) else
                    (f"<p style='color:#9fb3c0'>{rdr.esc(run['error_msg'] or '暂无分析结论（run 未产出报告）')}</p>"
                     if run else "<p style='color:#9fb3c0'>暂无分析结论。</p>"))
                 + "".join(f"<p style='font-size:12px'>· 【{rdr.esc(str(e.get('action') or ''))}】"
                           f"{rdr.esc(str(e.get('finding') or '')[:200])}</p>"
                           for e in (rep.get("evidence") or [])[:8])
                 + (f"<p><a style='color:#7ee7b0' href='/reports/view?p="
                    f"{rdr.esc((run or {}).get('report_path') or '')}'>完整分析报告</a>"
                    "</p>" if (run or {}).get("report_path") else "")
                 + "</div>")

        chain_html = ""
        if itype == "execute" or chain["l1"] or chain["l2"] or chain["l1_miss"]:
            rows = ""
            for s in chain["l1"]:
                rows += (f"<p>✅ <b>方案命中</b>：<code style='color:#7ee7b0'>{rdr.esc(s['code'])}</code>"
                         f" {rdr.esc(s['name'])}　"
                         f"<span class='{'ok' if s['enabled'] else 'warn'}'>写门禁{'开' if s['enabled'] else '关'}</span></p>")
            if chain["l1_miss"]:
                rows += ("<p>⚠ <b>未命中方案</b>（告警码 "
                         + "、".join(rdr.esc(c) for c in chain["l1_miss"]) + "）</p>")
                cand = (chain.get("report") or {}).get("candidate_solution")
                if isinstance(cand, dict) and cand.get("code") and cand.get("name"):
                    import yaml as _y2
                    preview = _y2.safe_dump({"solutions": [{**cand, "enabled": False}]},
                                            allow_unicode=True, sort_keys=False, width=100)
                    rows += ("<script>async function sdraft(mid){"
                             "if(!confirm('沉淀为方案？入库默认写门禁关闭，不触发任何执行。'))return;"
                             "const r=await fetch('/api/inbox/solution_draft',{method:'POST',"
                             "headers:{'Content-Type':'application/json'},body:JSON.stringify({msg_id:mid})});"
                             "const j=await r.json();alert(j.error||('已入库方案 '+j.code+'（门禁关闭）'));"
                             "if(j.ok)location.reload()}</script>"
                             "<details><summary style='cursor:pointer;color:#38bdf8'>方案草稿预览"
                             "（引擎建议，P5 沉淀闭环）</summary>"
                             f"<pre style='font-size:11px'>{rdr.esc(preview)}</pre></details>"
                             f"<p><button onclick='sdraft({json.dumps(m['msg_id'])})'>沉淀为方案</button> "
                             "<span style='color:#9fb3c0;font-size:11px'>入库后同类告警码下次直接 L1 命中；"
                             "开启写门禁须人工在 <a style='color:#38bdf8' href='/solutions'>方案库</a> 操作</span></p>")
                else:
                    rows += ("<p style='color:#9fb3c0;font-size:12px'>引擎未产出方案草稿"
                             "（命中方案/咨询类/草稿缺 code、name 时不生成）。</p>")
            for st in chain["l2"]:
                tool = st.get("tool") or {}
                tname = (tool.get("name") if tool else
                         (st["action"] or "") + "（工具未沉淀，计划截断）")
                tmeta = (f"{tool.get('app')}·{tool.get('platform')}·{tool.get('env')}"
                         if tool else (st.get("entry_id") or ""))
                l3_cls = {"ready": "ok", "blocked": "err", "missing": "err"}[st["l3_level"]]
                l3_txt = {"ready": "✅ 已就绪", "blocked": "● 阻塞", "missing": "● 未配置"}[st["l3_level"]]
                prow = ""
                for p in st["params"]:
                    v_cls = "ok" if p["valid"] else "err"
                    prow += (f"<tr><td><code style='color:#7ee7b0'>{rdr.esc(p['key'])}</code>"
                             f"<br><span style='color:#9fb3c0;font-size:11px'>{rdr.esc(p['desc'])}</span></td>"
                             f"<td class='{v_cls}'>{rdr.esc(p['value'] or '—')}</td>"
                             f"<td style='font-size:11px'>{rdr.esc(p['source'] or '未取到')}</td>"
                             f"<td class='{v_cls}' style='font-size:11px'>"
                             f"{'通过' if p['valid'] else rdr.esc(p['note'])}</td></tr>")
                chain_html += (f"<p style='margin-top:10px'>L2 <b>{rdr.esc(tname)}</b>"
                               f"　<span style='color:#9fb3c0;font-size:11px'>{rdr.esc(tmeta)}"
                               + (f"　风险 <span class='err'>{rdr.esc(tool.get('risk') or '')}</span>"
                                  if tool.get("risk") else "")
                               + (f"　<span class='warn'>未入工具库（write_entry_id 直连，现状模式）</span>"
                                  if st.get("legacy") else "")
                               + "</span></p>"
                               + (f"<table><tr><th>参数</th><th>值</th><th>来源</th><th>KB 校验</th></tr>"
                                  f"{prow}</table>" if prow else "")
                               + f"<p style='font-size:12px'>L3 授权：<span class='{l3_cls}'>{l3_txt}</span>"
                               f"　{rdr.esc(st['l3_reason'])}　"
                               f"<a style='color:#7ee7b0;font-size:12px' href='/authlist'>去授权清单</a></p>"
                               + (f"<p style='font-size:11px;color:#9fb3c0'>复核方法：{rdr.esc(tool.get('verification') or '')}</p>"
                                  if tool.get("verification") else ""))
            chain_html = ("<div class='card'><h3>执行链（L1 方案 → L2 工具 → L3 授权）</h3>"
                          + rows + (chain_html or
                                    ("<p style='color:#9fb3c0'>命中方案无写类动作（纯回复型）。</p>"
                                     if chain["l1"] else "")) + "</div>")

        draft = ""
        if it["state"] in ("pending_reply", "expired"):
            mw = db.one("SELECT * FROM auth_exec WHERE run_id=? AND exec_result='pending_reply' ORDER BY id DESC", m["run_id"])
            md = ""
            if mw:
                try:
                    md = (json.loads(mw["payload"] or "{}").get("markdown") or "")[:600]
                except Exception:
                    md = ""
            draft = ("<div class='card'><h3>回复草稿（待确认）</h3>"
                     + (f"<pre>{rdr.esc(md)}</pre>" if md else "<p style='color:#9fb3c0'>见待回复工作台。</p>")
                     + "<p><a style='color:#7ee7b0' href='/replies'>去待回复工作台</a></p></div>")
        elif it["state"] in ("pending_confirm", "executing", "needs_human"):
            draft = ("<div class='card'><h3>执行确认</h3><p><a style='color:#7ee7b0' href='/authlist'>"
                     "去授权清单处理</a></p></div>")

        return page(head + orig + concl + chain_html + draft)

    @app.get("/replies", response_class=HTMLResponse)
    def replies_workbench(page_n: str = "1", per: str = "20"):
        """待回复工作台：统一展示钉群/@我/私聊/审计播报/高风险拦截的待确认回复草稿。"""
        from . import render as rdr
        page_n = _int(page_n, 1)
        per = _int(per, 20)
        pending_total = db.one("SELECT COUNT(*) c FROM auth_exec WHERE exec_result='pending_reply'")["c"]
        per = per if per in (20, 50, 100) else 20
        rows = db.q("SELECT ae.id, ae.run_id, ae.ts, ae.reject_reason, ae.payload, "
                    "r.source_text AS run_text, r.report_path, r.trigger_type "
                    "FROM auth_exec ae LEFT JOIN runs r ON ae.run_id=r.run_id "
                    f"WHERE ae.exec_result='pending_reply' ORDER BY ae.id DESC LIMIT {per} "
                    f"OFFSET {(max(1, page_n) - 1) * per}")
        cards = ""
        for h in rows:
            h = dict(h)
            try:
                pl = json.loads(h.get("payload") or "{}")
            except Exception:
                pl = {}
            gate = pl.get("gate") or {}
            channel = pl.get("reply_channel") or "group"
            src_type = "私聊" if channel == "private" else "钉群"
            src_name = pl.get("group") or ""
            markers = ",".join(gate.get("risk_markers") or []) or "无"
            orig = (h.get("run_text") or "").strip()
            orig_short = orig[:220] + ("…" if len(orig) > 220 else "")
            rp = h.get("report_path")
            report_link = (f"<a style='color:#7ee7b0' href='/reports/view?p={rdr.esc(rp)}'>查看报告</a>"
                           if rp else "")
            rean = (f"<button class='gray' style='font-size:11px;padding:1px 8px' "
                    f"onclick=\"retryFailed('{rdr.esc(h['run_id'])}')\">重新分析</button>"
                    if h.get("run_id") else "")
            scen = gate.get("scenario_type") or "-"
            reason = gate.get("reply_reason") or h.get("reject_reason") or ""
            ev = result_refs = ""
            evd = (pl.get("anomalies") or [])
            if evd:
                ev = "".join(f"<div style='font-size:11px;color:#9fb3c0'>- [{rdr.esc(a.get('severity'))}] "
                             f"{rdr.esc(a.get('summary'))}</div>" for a in evd[:5])
            cards += (
                f"<div style='border:1px solid #f59e0b;border-left:4px solid #f59e0b;border-radius:8px;"
                f"padding:10px;margin-bottom:10px;background:#0f1417'>"
                f"<div style='display:flex;gap:10px;flex-wrap:wrap;font-size:12px;align-items:center'>"
                f"<span style='background:{'#7c3aed' if channel == 'private' else '#22303a'};"
                f"border-radius:4px;padding:1px 8px'>{src_type}</span>"
                f"<span style='color:#e6edf3'>{rdr.esc(src_name)}</span>"
                f"<span style='color:#9fb3c0'>场景：{rdr.esc(scen)}</span>"
                f"<span style='color:#9fb3c0'>门禁：{rdr.esc(gate.get('reply_decision') or '-')}</span>"
                f"<span style='color:#f59e0b'>风险标记：{rdr.esc(markers)}</span>"
                f"<span style='color:#9fb3c0;font-size:11px'>"
                f"{rdr.esc((h.get('ts') or '')[5:16].replace('T', ' '))}</span></div>"
                f"<div style='margin-top:6px;font-size:12px;color:#9fb3c0'>"
                f"拦截原因：{rdr.esc(reason)}</div>"
                f"<details style='margin-top:6px'><summary style='cursor:pointer;color:#9fb3c0;"
                f"font-size:12px'>原始消息</summary><pre>{rdr.esc(orig_short)}</pre></details>"
                f"{ev}"
                f"<textarea id='ed_{h['id']}' rows='4' style='width:100%;margin-top:6px;background:#0f1417;"
                f"color:#e6edf3;border:1px solid #22303a;border-radius:6px;font-size:12px'>"
                f"{rdr.esc(pl.get('markdown', ''))}</textarea>"
                f"<div style='margin-top:6px;display:flex;gap:8px;flex-wrap:wrap'>"
                f"<button style='font-size:11px;padding:1px 8px' onclick='saveReply({h['id']})'>保存编辑</button>"
                f"<button style='font-size:11px;padding:1px 8px' onclick='sendReply({h['id']})'>"
                f"发送到{'私聊' if channel == 'private' else '钉群'}</button>"
                f"<button class='red' style='font-size:11px;padding:1px 8px' "
                f"onclick='rejectReply({h['id']})'>丢弃</button>"
                f"{rean} {report_link}</div></div>")
        js = """<script>
async function jfetch(u,opt){const r=await fetch(u,opt);if(!r.ok)throw new Error('HTTP '+r.status);return r.json()}
async function sendReply(id){if(!confirm('确认发送回复？'))return;try{
let j=await jfetch('/api/auth_exec/'+id+'/send_reply',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
if(j.confirm){if(!confirm(j.confirm))return;
j=await jfetch('/api/auth_exec/'+id+'/send_reply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({force:true})});}
alert(j.result||('失败：'+(j.error||'未知错误')));location.reload()}catch(e){alert('发送失败：'+e.message)}}
async function rejectReply(id){if(!confirm('确认丢弃该回复？'))return;try{
const j=await jfetch('/api/auth_exec/'+id+'/reject_reply',{method:'POST'});
alert(j.result||('失败：'+(j.error||'未知错误')));location.reload()}catch(e){alert('操作失败：'+e.message)}}
async function saveReply(id){const t=document.getElementById('ed_'+id);try{
const j=await jfetch('/api/auth_exec/'+id+'/edit_reply',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({markdown:t.value})});alert(j.ok?'已保存修改':'失败：'+(j.error||''))}catch(e){alert('保存失败：'+e.message)}}
async function retryFailed(run){const note=prompt('分析哪里不准？补充你的判断/线索，将携带该输入重新触发分析：');if(note===null)return;try{
const j=await jfetch('/api/reanalyze/'+run,{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({note:note})});
alert(j.result||j.error||'已发起');location.reload()}catch(e){alert('操作失败：'+e.message)}}
</script>"""
        body = (f"<h2>待回复工作台（{pending_total} 条待确认）</h2>"
                f"<p><button class='red' {'disabled' if not pending_total else ''} "
                f"onclick=\"ignoreAll('replies',this,{pending_total})\">忽略全部待回复（{pending_total}）</button> "
                f"<span style='color:#9fb3c0;font-size:12px'>清除全部待回复，保留草稿记录。</span></p>"
                f"<p style='color:#9fb3c0;font-size:12px'>统一展示钉群报警 / @我答疑 / 私聊咨询 / "
                f"审计播报 / 高风险拦截产生的待确认回复草稿；可编辑后发送，发送失败会保留可重试。</p>"
                + _pager("/replies", {}, pending_total, per, page_n)
                + (cards or "<p style='color:#9fb3c0'>当前没有待确认的回复。</p>") + js)
        return page(body)

    @app.get("/private")
    def private_inbox():
        """私聊收件箱已并入消息中枢·私聊分类（V28 边界收敛）：一对一单聊会话
        聚合视图迁移至 /inbox?source=private，本路由重定向保持旧链接可用。"""
        from fastapi.responses import RedirectResponse
        return RedirectResponse("/inbox?source=private", status_code=307)

    @app.get("/private/conv", response_class=HTMLResponse)
    def private_conv(sess: str = "", page_n: str = "1", per: str = "20"):
        """私聊会话详情（仅一对一单聊）：消息流 + 每条消息的分析结论（结论/依据/
        触发的 skill）+ 状态机。@我群消息归消息中枢·钉群分类，本页拒绝非私聊会话。"""
        from . import render as rdr
        page_n = _int(page_n, 1)
        per = _int(per, 20)
        if not sess:
            return page("<h2>私聊会话详情</h2><p class='err'>缺少会话参数。</p>")
        if not sess.startswith("私聊:"):
            return page("<h2>私聊会话详情</h2><p class='err'>非一对一私聊会话："
                        "钉群消息（含@我）请到<a style='color:#38bdf8' "
                        "href='/inbox?source=group'>消息中枢·钉群分类</a>处理。</p>")
        per = per if per in (20, 50, 100) else 20
        total = db.one("SELECT COUNT(*) c FROM messages WHERE group_name=?", sess)["c"]
        rows = db.q("SELECT * FROM messages WHERE group_name=? "
                    "ORDER BY received_at DESC, rowid DESC LIMIT ? OFFSET ?",
                    sess, per, (max(1, page_n) - 1) * per)
        run_ids = [m["run_id"] for m in rows if m["run_id"]]
        status_map = _private_status_map(db, app_ctx.cfg, run_ids)
        runs = {r["run_id"]: dict(r) for r in (
            db.q(f"SELECT run_id, status, report_path, trigger_type FROM runs "
                 f"WHERE run_id IN ({','.join('?' * len(run_ids))})", *run_ids)
            if run_ids else [])}
        drafts = {}
        for r in (db.q(f"SELECT * FROM auth_exec WHERE run_id IN "
                       f"({','.join('?' * len(run_ids))}) AND action_type='message_write' "
                       f"ORDER BY id", *run_ids) if run_ids else []):
            drafts[r["run_id"]] = r  # 同 run 多条草稿取最新（id 最大）
        is_priv = sess.startswith("私聊:")
        name = sess[len("私聊:"):] if is_priv else sess
        items = ""
        for m in rows:
            m = dict(m)
            if m["run_id"] is None and m["matched_rule"] == "private_irrelevant":
                stat, cls = "未分析（闲聊）", "err"
            elif m["run_id"]:
                stat, cls = status_map.get(m["run_id"], ("已分析", "ok"))
            else:
                stat, cls = "已记录", "warn"
            block = ""
            if m["run_id"]:
                ru = runs.get(m["run_id"]) or {}
                d = drafts.get(m["run_id"])
                rp = ru.get("report_path")
                rep_link = (f"<a style='color:#7ee7b0;font-size:12px' "
                            f"href='/reports/view?p={rdr.esc(rp)}'>查看报告</a>" if rp else "")
                skills = ""
                if rp:
                    try:
                        side = json.load(open(os.path.join(app_ctx.cfg.workspace,
                                                            rp[:-3] + ".json"),
                                              encoding="utf-8"))
                        su = side.get("skills_used") or []
                        if su:
                            skills = ("<div style='font-size:11px;color:#9fb3c0'>触发 skill："
                                      + "、".join(rdr.esc(x) for x in su[:6]) + "</div>")
                    except Exception:
                        pass
                if d is not None:
                    try:
                        pl = json.loads(d["payload"] or "{}") or {}
                    except Exception:
                        pl = {}
                    ev = "".join(f"<div style='font-size:11px;color:#9fb3c0'>- ["
                                 f"{rdr.esc(a.get('severity'))}] {rdr.esc(a.get('summary'))}</div>"
                                 for a in (pl.get("anomalies") or [])[:5])
                    pending = d["exec_result"] == "pending_reply"
                    actions = ""
                    if pending:
                        actions = (
                            f"<textarea id='ed_{d['id']}' rows='3' style='width:100%;margin-top:6px;"
                            f"background:#0f1417;color:#e6edf3;border:1px solid #22303a;"
                            f"border-radius:6px;font-size:12px'>"
                            f"{rdr.esc(pl.get('markdown', ''))}</textarea>"
                            f"<div style='margin-top:6px;display:flex;gap:8px;flex-wrap:wrap'>"
                            f"<button style='font-size:11px;padding:1px 8px' "
                            f"onclick='saveReply({d['id']})'>保存编辑</button>"
                            f"<button style='font-size:11px;padding:1px 8px' "
                            f"onclick='sendReply({d['id']})'>发送回复</button>"
                            f"<button class='red' style='font-size:11px;padding:1px 8px' "
                            f"onclick='rejectReply({d['id']})'>丢弃</button></div>")
                    elif pl.get("markdown"):
                        actions = ("<details style='margin-top:4px'><summary style='cursor:"
                                   "pointer;color:#9fb3c0;font-size:12px'>回复内容</summary>"
                                   f"<pre>{rdr.esc(pl.get('markdown', '')[:600])}</pre></details>")
                    block = (f"<div style='margin-top:6px;border-left:2px solid #22303a;"
                             f"padding-left:8px'><div style='font-size:12px'>结论："
                             f"{rdr.esc(pl.get('summary') or ru.get('status') or '-')}</div>"
                             f"{ev}{skills}{actions}"
                             f"<div style='margin-top:4px;font-size:12px'>{rep_link}</div></div>")
            items += (
                f"<div class='card' style='padding:10px'>"
                f"<div style='display:flex;gap:10px;align-items:center;flex-wrap:wrap'>"
                f"<b style='font-size:13px'>{rdr.esc(m['sender'])}</b>"
                f"<span class='{cls}' style='font-size:12px'>{stat}</span>"
                f"<span style='color:#9fb3c0;font-size:12px'>"
                f"{rdr.esc((m['received_at'] or '')[5:16].replace('T', ' '))}</span></div>"
                f"<pre style='margin-top:4px'>{rdr.esc(m['source_text'] or '')}</pre>"
                f"{block}</div>")
        pend_ids = [d["id"] for d in drafts.values() if d["exec_result"] == "pending_reply"]
        back = "<a href='/inbox?source=private'>← 返回私聊分类</a>"
        js = """<script>
async function jfetch(u,opt){const r=await fetch(u,opt);if(!r.ok)throw new Error('HTTP '+r.status);return r.json()}
async function sendReply(id){if(!confirm('确认发送回复？'))return;try{
let j=await jfetch('/api/auth_exec/'+id+'/send_reply',{method:'POST',headers:{'Content-Type':'application/json'},body:'{}'});
if(j.confirm){if(!confirm(j.confirm))return;
j=await jfetch('/api/auth_exec/'+id+'/send_reply',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({force:true})});}
alert(j.result||('失败：'+(j.error||'未知错误')));location.reload()}catch(e){alert('发送失败：'+e.message)}}
async function rejectReply(id){if(!confirm('确认丢弃该回复？'))return;try{
const j=await jfetch('/api/auth_exec/'+id+'/reject_reply',{method:'POST'});
alert(j.result||('失败：'+(j.error||'未知错误')));location.reload()}catch(e){alert('操作失败：'+e.message)}}
async function saveReply(id){const t=document.getElementById('ed_'+id);try{
const j=await jfetch('/api/auth_exec/'+id+'/edit_reply',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({markdown:t.value})});alert(j.ok?'已保存修改':'失败：'+(j.error||''))}catch(e){alert('保存失败：'+e.message)}}
async function replyAll(n){if(!n)return;if(!confirm('批量发送本会话全部 '+n+' 条待回复？'))return;try{
const sess=decodeURIComponent(new URLSearchParams(location.search).get('sess'));
const j=await jfetch('/api/private/reply_all',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({sess:sess})});
alert(j.error||('已发送 '+j.sent+'/'+j.total+' 条'));location.reload()}catch(e){alert('发送失败：'+e.message)}}
</script>"""
        body = (f"<h2>{'私聊' if is_priv else '@我群'}：{rdr.esc(name)}"
                f"<span style='font-size:12px;color:#9fb3c0'> · {total} 条消息</span></h2>"
                f"<p>{back} "
                f"<button {'disabled' if not pend_ids else ''} onclick=\"replyAll({len(pend_ids)})\">"
                f"回复全部待回复（{len(pend_ids)}）</button></p>"
                + _pager("/private/conv", {"sess": sess}, total, per, page_n)
                + (items or "<p style='color:#9fb3c0'>该会话暂无消息。</p>") + js)
        return page(body)

    @app.post("/api/settings/private_collect_toggle")
    def private_collect_toggle():
        import yaml as _yaml
        p = os.path.join(app_ctx.cfg.workspace, "config", "agent.yaml")
        try:
            with open(p, encoding="utf-8") as f:
                agent = _yaml.safe_load(f) or {}
        except Exception as e:
            return {"error": f"agent.yaml 读取失败：{e}"[:200]}
        dt = agent.setdefault("dingtalk", {})
        new = not bool(dt.get("private_collect", True))
        dt["private_collect"] = new
        with open(p, "w", encoding="utf-8") as f:
            _yaml.safe_dump(agent, f, allow_unicode=True, sort_keys=False)
        _reload()
        db.audit("dingtalk", "private_collect_" + ("on" if new else "off"), "",
                 "PRD V5 #5 收件箱开关")
        return {"private_collect": new}

    @app.post("/api/private/reply_all")
    async def private_reply_all(request: Request):
        """批量发送某会话的全部待回复草稿：逐条走 send_reply；含不确定表述的草稿
        跳过不发送（与单发的二次确认安全网一致，无任何绕过路径）。"""
        from .pipeline import UNCERTAIN_MARKERS
        try:
            data = await request.json()
        except Exception:
            data = {}
        sess = str(data.get("sess") or "")
        if not sess:
            return {"error": "缺少会话参数"}
        rows = db.q("SELECT ae.id, ae.payload FROM auth_exec ae "
                    "JOIN messages m ON ae.run_id=m.run_id "
                    "WHERE ae.exec_result='pending_reply' AND m.group_name=? ORDER BY ae.id",
                    sess)
        sent, skipped = 0, []
        for r in rows:
            try:
                pl = json.loads(r["payload"] or "{}") or {}
            except Exception:
                pl = {}
            text = str(pl.get("markdown", "")) + str(pl.get("summary", ""))
            hit = next((m for m in UNCERTAIN_MARKERS if m in text), None)
            if hit:
                skipped.append({"id": r["id"], "reason": f"结论含不确定表述「{hit}」"})
                continue
            try:
                out = app_ctx.pipeline.send_reply(r["id"])
                if out and out[1]:
                    sent += 1
            except Exception as e:
                db.audit("ui", "reply_all_error", sess, repr(e)[:200])
        db.audit("dingtalk", "reply_all_sent", sess, f"{sent}/{len(rows)}", None)
        return {"sent": sent, "total": len(rows), "skipped": skipped}

    @app.get("/api/private/cleanup_preview")
    def private_cleanup_preview_api():
        from . import storage as st
        ign_days, rep_days = _private_retention(app_ctx.cfg)
        try:
            return st.private_cleanup_preview(db, ign_days, rep_days)
        except Exception as e:
            return {"error": str(e)[:200]}

    @app.post("/api/private/cleanup")
    def private_cleanup_api():
        from . import storage as st
        ign_days, rep_days = _private_retention(app_ctx.cfg)
        try:
            out = st.cleanup_private(db, ign_days, rep_days)
        except Exception as e:
            return {"error": str(e)[:200]}
        out["messages"] += out.pop("irrelevant_messages", 0)
        return out

    @app.post("/api/inbox/bulk_delete")
    async def inbox_bulk_delete_api(request: Request):
        """消息中枢/历史记录批量删除（UI 多选，跨页累计）：
        钉群消息按 msg_id、私聊按会话名整会话、历史记录按 run_id。
        msg_ids/sessions 路径级联删除孤儿 run；run_ids 路径整 run 删除（连消息
        /报警/证据/待回复草稿）；仍在运行的 run 跳过（skipped_running 计数）。
        dev_requests 与磁盘报告文件保留。会话参数仅接受 私聊: 前缀。"""
        import urllib.parse as _up
        try:
            data = await request.json()
        except Exception:
            return {"error": "请求体不是合法 JSON"}
        unq = _up.unquote
        msg_ids = sorted({unq(str(x)) for x in (data.get("msg_ids") or []) if x})[:500]
        sessions = [s for s in sorted({unq(str(x)) for x in
                                       (data.get("sessions") or []) if x})
                    if s.startswith("私聊:")][:500]
        run_sel = sorted({unq(str(x)) for x in (data.get("run_ids") or []) if x})[:500]
        if not msg_ids and not sessions and not run_sel:
            return {"error": "未提供要删除的 msg_ids / sessions / run_ids"}
        deleted = {"messages": 0, "runs": 0, "auth_exec": 0, "alerts": 0,
                   "evidence": 0, "reports_meta": 0, "skipped_running": 0}
        run_ids = set()
        if msg_ids:
            ph = ",".join("?" for _ in msg_ids)
            run_ids |= {r["run_id"] for r in db.q(
                f"SELECT DISTINCT run_id FROM messages WHERE msg_id IN ({ph}) "
                "AND run_id IS NOT NULL", *msg_ids)}
            deleted["messages"] += db.conn.execute(
                f"DELETE FROM messages WHERE msg_id IN ({ph})", msg_ids).rowcount
        if sessions:
            ph = ",".join("?" for _ in sessions)
            run_ids |= {r["run_id"] for r in db.q(
                f"SELECT DISTINCT run_id FROM messages WHERE group_name IN ({ph}) "
                "AND run_id IS NOT NULL", *sessions)}
            deleted["messages"] += db.conn.execute(
                f"DELETE FROM messages WHERE group_name IN ({ph})", sessions).rowcount
        if run_ids:
            run_ids = sorted(run_ids)
            ph = ",".join("?" for _ in run_ids)
            orphans = [r["run_id"] for r in db.q(
                f"SELECT run_id FROM runs WHERE run_id IN ({ph}) "
                "AND finished_at IS NOT NULL AND run_id NOT IN "
                "(SELECT run_id FROM messages WHERE run_id IS NOT NULL)", *run_ids)]
            if orphans:
                ph2 = ",".join("?" for _ in orphans)
                for table in ("auth_exec", "alerts", "evidence", "reports_meta"):
                    deleted[table] = db.conn.execute(
                        f"DELETE FROM {table} WHERE run_id IN ({ph2})", orphans).rowcount
                deleted["runs"] = db.conn.execute(
                    f"DELETE FROM runs WHERE run_id IN ({ph2})", orphans).rowcount
        if run_sel:
            ph = ",".join("?" for _ in run_sel)
            existing = {r["run_id"] for r in db.q(
                f"SELECT run_id FROM runs WHERE run_id IN ({ph})", *run_sel)}
            live = ({r["run_id"] for r in db.q(
                f"SELECT run_id FROM runs WHERE run_id IN ({ph}) "
                "AND finished_at IS NULL", *run_sel)} if existing else set())
            deleted["skipped_running"] = len(live)
            targets = [rid for rid in run_sel if rid in existing and rid not in live]
            if targets:
                ph2 = ",".join("?" for _ in targets)
                for table in ("auth_exec", "alerts", "evidence", "reports_meta"):
                    deleted[table] += db.conn.execute(
                        f"DELETE FROM {table} WHERE run_id IN ({ph2})", targets).rowcount
                deleted["messages"] += db.conn.execute(
                    f"DELETE FROM messages WHERE run_id IN ({ph2})", targets).rowcount
                deleted["runs"] += db.conn.execute(
                    f"DELETE FROM runs WHERE run_id IN ({ph2})", targets).rowcount
        db.conn.commit()
        db.audit("ui", "inbox_bulk_delete",
                 "history" if run_sel else ("private" if sessions else "messages"),
                 json.dumps(deleted, ensure_ascii=False))
        return deleted

    @app.get("/api/inbox/ids")
    def inbox_bulk_ids_api(source: str = "", itype: str = "", state: str = "",
                           kw: str = "", days: str = "3", group: str = ""):
        """消息中枢「全部勾选（跨页）」：返回当前筛选下全部可勾选 id。
        消息维度返回 URL-quote 后的 msg_id（与页面 checkbox value 编码一致）；
        私聊维度返回 URL-quote 后的会话名。上限 5000。"""
        import urllib.parse as _up
        from . import inbox as ib
        if source == "private":
            rows, total, *_ = ib.private_sessions(db, app_ctx.cfg, kw=kw, days=0,
                                                  limit=5000, offset=0)
            return {"total": total, "sessions": [_up.quote(r["sess"]) for r in rows]}
        days_v = _int(days, 3)
        items, _t = ib.collect(db, app_ctx.cfg, source=source, itype=itype,
                               state=state, kw=kw, days=days_v, limit=5000)
        if group:
            items = [it for it in items if it["msg"]["group_name"] == group]
        return {"total": len(items),
                "msg_ids": [_up.quote(it["msg"]["msg_id"]) for it in items]}

    @app.get("/api/history/ids")
    def history_bulk_ids_api(days: str = "1", trigger: str = "", status_f: str = "",
                             source: str = "", show_test: str = "0"):
        """历史记录「全部勾选（跨页）」：返回当前筛选下全部 run_id（原始值，
        与页面 checkbox value 一致）。上限 5000。"""
        from datetime import datetime, timedelta
        from .dingtalk import CST
        days_v = min(_int(days, 1), 30)
        show_test_v = _int(show_test, 0)
        cutoff = (datetime.now(CST) - timedelta(days=days_v)).isoformat(
            timespec="seconds")
        sql = ("SELECT DISTINCT r.* FROM runs r LEFT JOIN messages m ON r.run_id=m.run_id "
               f"WHERE r.started_at >= ? AND ({TEST_FILTER} OR ?)")
        args = [cutoff, show_test_v]
        if trigger:
            sql += " AND r.trigger_type=?"
            args.append(trigger)
        if status_f:
            sql += " AND r.status=?"
            args.append(status_f)
        if source:
            sql += " AND r.source LIKE ?"
            args.append(f"%{source}%")
        total = db.one(f"SELECT COUNT(*) c FROM ({sql})", *args)["c"]
        rows = db.q(sql + " ORDER BY r.started_at DESC LIMIT 5000", *args)
        return {"total": total, "run_ids": [r["run_id"] for r in rows]}

    # ---------- 开发集成 Phase 1（PRD V5 #2）：登记为 Aone 需求 ----------
    @app.get("/dev", response_class=HTMLResponse)
    def dev_requests_page():
        """开发需求页：报警→需求草稿→授权→Aone 链接闭环（模式 B 显式任务调用）。"""
        from . import render as rdr
        _e = rdr.esc
        dvc = app_ctx.cfg.agent.get("dev", {})
        space, assignee = dvc.get("aone_space", ""), dvc.get("aone_assignee", "")
        rows = db.q("SELECT * FROM dev_requests ORDER BY id DESC LIMIT 100")
        head = (f"<div class='card'><h2>开发需求（Aone 一键登记）</h2>"
                f"<p style='font-size:12px;color:#9fb3c0'>流程：报警中心点「登记为需求」生成草稿 → "
                f"本页编辑确认 → 授权清单确认执行 skill → Aone 链接回写。"
                f"<b>确认草稿与授权之前零外部写。</b>默认项目空间「{_e(space)}」、指派 {_e(assignee)}（单次可改）。</p></div>")
        parts = []
        for r in rows:
            st, cls = {"draft": ("草稿待编辑", "warn"), "confirmed": ("已确认·待授权", "warn"),
                       "created": ("已创建", "ok"), "failed": ("失败可重试", "err"),
                       }.get(r["status"], (r["status"], "warn"))
            if r["current_step"] == "creating":
                st, cls = "skill 执行中", "warn"
            body = (f"<div class='card' id='dr_{r['id']}'><div style='display:flex;"
                    f"justify-content:space-between;align-items:center'>"
                    f"<b style='font-size:13px'>#{r['id']} <span class='{cls}'>{st}</span></b>"
                    f"<span style='font-size:11px;color:#9fb3c0'>来源 run "
                    f"<a style='color:#7ee7b0' href='/history?run={_e(r['source_run_id'] or '')}'>"
                    f"{_e((r['source_run_id'] or '')[:20])}</a> · {r['ts']}</span></div>")
            if r["status"] == "created":
                body += (f"<p style='font-size:12px'>{_e(r['title'])}</p>"
                         f"<p><a style='color:#7ee7b0' href='{_e(r['aone_url'] or '#')}'>"
                         f"Aone 需求 {_e(r['aone_id'] or '')}</a> · "
                         f"<a style='color:#7ee7b0' href='/reports/view?p={_e(_report_path_of(r['source_run_id']))}'>"
                         f"分析报告</a></p>")
                cur = r["current_step"] or "done"
                body += "<div style='margin:8px 0;padding:8px;border:1px solid #2c3e50;" \
                        "border-radius:6px'><b style='font-size:12px'>退改开发套件编排" \
                        "（每步暂停等确认，止步于计划就绪，不碰业务代码）</b><ol " \
                        "style='margin:8px 0 4px 20px;font-size:12px'>"
                try:
                    arts = json.loads(r["step_artifacts_json"] or "{}")
                except Exception:
                    arts = {}
                if not isinstance(arts, dict):
                    arts = {}  # Phase-1 回写为列表，非套件产物映射
                for key, _skill, risk, name in SUITE_STEPS:
                    ds, cs = _done_state(key), _ing_state(key)
                    mark, c = "·", "#9fb3c0"
                    if cur == ds:
                        mark, c = "✓", "#7ee7b0"
                    elif cur == cs:
                        mark, c = "▶", "#f0c674"
                    links = "".join(
                        f" <a style='color:#7ee7b0;font-size:11px' href='{_e((a or {}).get('ref') or '#')}'>"
                        f"[{_e((a or {}).get('name') or '产物')}]</a>"
                        for a in (arts.get(key) or [])[:3])
                    run_tag = "（执行中）" if cur == cs else ""
                    body += (f"<li style='color:{c};margin:3px 0'>{mark} {name}"
                             f"{run_tag}{links}</li>")
                body += "</ol>"
                if cur == "planned":
                    body += ("<span class='ok'>计划就绪：四步编排完成，编码实施由你在"
                             "Aone 需求侧接手</span>")
                else:
                    nxt = _suite_next_step(cur)
                    if nxt is None and cur.endswith("ing"):
                        body += "<span class='warn'>步骤执行中，请稍候…</span>"
                    elif nxt is not None:
                        key, _skill, risk, name = nxt
                        btn = (f"执行下一步：{name}" +
                               ("（写操作，需在授权清单独立授权）" if risk == "write" else ""))
                        body += (f"<button onclick=\"suiteNext({r['id']})\">{btn}</button>")
                if r["error"]:
                    body += (f"<p class='err' style='font-size:12px;margin:4px 0'>"
                             f"步骤失败（可重试）：{_e(r['error'])}</p>")
                body += "</div>"
            else:
                rows_md = _e(r["draft_md"] or "")
                _t = _e(r["title"]).replace("'", "&#39;")
                if r["status"] in ("draft", "failed"):
                    body += (f"<input id='dt_{r['id']}' style='width:100%;margin:6px 0' "
                             f"value='{_t}'>"
                             f"<textarea id='dm_{r['id']}' style='width:100%;height:140px'>"
                             f"{rows_md}</textarea>"
                             f"<div style='display:flex;gap:8px;margin:6px 0'>"
                             f"<input id='ds_{r['id']}' value='{_e(space)}' placeholder='项目空间' style='flex:1'>"
                             f"<input id='da_{r['id']}' value='{_e(assignee)}' placeholder='指派人' style='flex:1'>"
                             f"</div><button onclick=\"devConfirm({r['id']})\">"
                             f"{'重试并创建' if r['status'] == 'failed' else '确认并创建 Aone 需求'}</button>")
                    if r["status"] == "failed":
                        body += f"<p class='err' style='font-size:12px'>上次失败：{_e(r['error'] or '')}</p>"
                else:
                    body += (f"<p style='font-size:12px'>{_e(r['title'])}</p>"
                             f"<p style='font-size:12px;color:#9fb3c0'>待授权执行 skill "
                             f"<code>aone-requirement-create</code>：请到"
                             f"<a style='color:#7ee7b0' href='/authlist'>授权清单</a>"
                             f"确认执行（critical 提醒已发送）。</p>")
            parts.append(body + "</div>")
        inv = db.q("SELECT * FROM skill_invocations ORDER BY id DESC LIMIT 15")
        tbl = "".join(f"<tr><td>{i['ts']}</td><td>{_e(i['skill'])}</td><td>{_e(i['engine'])}"
                      f"</td><td>{_e(i['status'])}</td><td>{_e(i['result_summary'] or '')}"
                      f"</td><td style='font-size:11px'>{_e(i['error'] or '')}</td></tr>"
                      for i in inv)
        parts.append("<div class='card'><h2>skill 调用观测（最近 15 次）</h2><table>"
                     "<tr><th>时间</th><th>skill</th><th>引擎档案</th><th>状态</th>"
                     f"<th>结果</th><th>错误</th></tr>{tbl}</table></div>")
        js = """<script>
async function jfetch(u,opt){const r=await fetch(u,opt);if(!r.ok)throw new Error('HTTP '+r.status);return r.json()}
async function devConfirm(id){const t=document.getElementById('dt_'+id).value;
const m=document.getElementById('dm_'+id).value;const s=document.getElementById('ds_'+id).value;
const a=document.getElementById('da_'+id).value;
if(!confirm('确认后将以 skill aone-requirement-create 创建 Aone 需求（写操作，仍需在授权清单二次确认）？'))return;
try{const j=await jfetch('/api/dev_request/'+id+'/confirm',{method:'POST',
headers:{'Content-Type':'application/json'},
body:JSON.stringify({title:t,draft_md:m,space:s,assignee:a})});
if(j.error){alert('失败：'+j.error);return}
alert(j.detail||'已提交');location.reload()}catch(e){alert('提交失败：'+e.message)}}
async function suiteNext(id){
const msg='执行退改开发套件下一步？读步骤将后台执行；写步骤（开发分支）仍需在授权清单独立授权。';
if(!confirm(msg))return;
try{const j=await jfetch('/api/dev_request/'+id+'/suite_next',{method:'POST',
headers:{'Content-Type':'application/json'},body:'{}'});
if(j.error){alert('失败：'+j.error);return}
alert(j.detail||'已提交');location.reload()}catch(e){alert('提交失败：'+e.message)}}
</script>"""
        return page(head + "".join(parts) + js)

    def _report_path_of(run_id):
        r = db.one("SELECT report_path FROM runs WHERE run_id=?", run_id)
        return r["report_path"] if r else ""

    @app.post("/api/dev_request/create")
    async def dev_request_create(request: Request):
        """报警 run → 需求草稿（零外部写）：组装结论为标题/描述，落 draft 行。
        V28 意图闸：仅「判定有问题（normal=False）且建议含本域技术需求
        （action_type=tech_requirement）」的 run 允许登记——通知类/外部域/
        无问题分析一律拒绝，机器人通知推送不进开发需求。"""
        try:
            data = await request.json()
        except Exception:
            data = {}
        run_id = str(data.get("run_id") or "")
        run = db.one("SELECT report_path FROM runs WHERE run_id=?", run_id)
        if run is None:
            return {"error": f"run {run_id} 不存在"}
        rep = None
        if run["report_path"]:
            try:
                rep = json.load(open(os.path.join(app_ctx.cfg.workspace,
                                                  run["report_path"][:-3] + ".json"),
                                     encoding="utf-8"))
            except Exception:
                rep = None
        rep = rep or {}
        if rep.get("normal") is not False:
            return {"error": "该 run 判定无问题/未定性为异常，不满足登记技术需求条件"}
        tech = [s for s in (rep.get("suggestions") or [])
                if isinstance(s, dict) and s.get("action_type") == "tech_requirement"]
        if not tech:
            return {"error": "该 run 建议不含本域技术需求（tech_requirement），"
                    "外部域通知类问题请人工跟进，不登记开发需求"}
        draft = _dev_draft(db, app_ctx.cfg, run_id)
        if draft is None:
            return {"error": f"run {run_id} 不存在"}
        if db.one("SELECT 1 FROM dev_requests WHERE source_run_id=? AND "
                  "status IN ('draft','confirmed')", run_id):
            return {"error": "该 run 已有进行中的需求草稿，请到开发需求页处理"}
        title, md = draft
        db.insert("dev_requests", ts=now(), source_run_id=run_id, title=title,
                  draft_md=md, status="draft", aone_url=None, aone_id=None,
                  current_step="draft", step_artifacts_json=None, error=None)
        rid = db.one("SELECT id FROM dev_requests WHERE source_run_id=? AND status='draft'",
                     run_id)["id"]
        db.audit("dev", "request_draft_created", run_id, title[:150], run_id)
        return {"id": rid, "title": title}

    @app.post("/api/dev_request/{rid}/confirm")
    async def dev_request_confirm(rid: int, request: Request):
        """草稿确认 → 提交 skill 任务（write：落 pending_confirm，授权前零外部调用）。"""
        from . import skillrunner as srun
        try:
            data = await request.json()
        except Exception:
            data = {}
        row = db.one("SELECT * FROM dev_requests WHERE id=?", rid)
        if row is None:
            return {"error": "需求草稿不存在"}
        if row["status"] == "created":
            return {"error": "该需求已创建成功"}
        title = str(data.get("title") or row["title"] or "").strip()[:90]
        md = str(data.get("draft_md") or row["draft_md"] or "").strip()
        space = str(data.get("space") or "").strip()
        assignee = str(data.get("assignee") or "").strip()
        if not title or not md:
            return {"error": "标题与描述不能为空"}
        db.update("dev_requests", "id", rid, title=title, draft_md=md,
                  status="confirmed", current_step="submitted", error=None)
        instruction = (f"在 Aone 项目空间「{space}」创建一条需求（工作项类型：需求），"
                       f"指派给 {assignee}，标题：「{title}」。需求描述如下（可直接作为描述正文）：\n"
                       f"{md[:4000]}")
        out = srun.submit_task(app_ctx.cfg, db, app_ctx.notifier,
                               "aone-requirement-create", instruction, md[:4000],
                               str(rid), run_id=row["source_run_id"])
        if out["status"] == "denied":
            db.update("dev_requests", "id", rid, status="failed", error=out["detail"][:300])
            return {"error": out["detail"]}
        db.update("dev_requests", "id", rid, current_step="awaiting_auth")
        db.audit("dev", "request_confirmed", str(rid), out["status"], row["source_run_id"])
        return {"status": out["status"], "detail": out["detail"]}

    def _suite_step_done(rid, key, contract):
        """套件步骤完成回调（read 后台线程与 write 授权执行共用）：
        成功 → current_step 推进到 <step>ed 并累积产物；失败 → 回退上一完成态
        并记录 error（页面可重试该步骤）。"""
        req = db.one("SELECT * FROM dev_requests WHERE id=?", rid)
        if req is None:
            return
        name = next((n for k, _s, _r, n in SUITE_STEPS if k == key), key)
        if contract.get("status") == "success":
            try:
                arts = json.loads(req["step_artifacts_json"] or "{}")
            except Exception:
                arts = {}
            if not isinstance(arts, dict):
                arts = {}  # Phase-1 回写为列表，套件产物重建映射
            arts[key] = contract.get("artifacts") or []
            db.update("dev_requests", "id", rid, current_step=_done_state(key),
                      step_artifacts_json=json.dumps(arts, ensure_ascii=False), error=None)
            db.audit("dev", "suite_step_done", key,
                     (contract.get("summary") or "")[:200], req["source_run_id"])
            try:
                app_ctx.notifier.toast(f"套件步骤「{name}」完成，请到开发需求页确认下一步")
            except Exception:
                pass
        else:
            i = next((i for i, (k, *_r) in enumerate(SUITE_STEPS) if k == key), 0)
            revert = _done_state(SUITE_STEPS[i - 1][0]) if i > 0 else "done"
            db.update("dev_requests", "id", rid, current_step=revert,
                      error=(contract.get("error") or "skill 执行失败")[:300])
            db.audit("dev", "suite_step_failed", key,
                     (contract.get("error") or "")[:200], req["source_run_id"])
            try:
                app_ctx.notifier.critical(f"套件步骤「{name}」失败，可到开发需求页重试")
            except Exception:
                pass

    @app.post("/api/dev_request/{rid}/suite_next")
    async def dev_request_suite_next(rid: int, request: Request):
        """模式 C（Q2：每步暂停等确认）：推进套件下一步。read 步直接后台执行并
        由回调推进状态；branch 步（write）落 pending_confirm 独立授权。"""
        from . import skillrunner as srun
        try:
            await request.json()
        except Exception:
            pass
        row = db.one("SELECT * FROM dev_requests WHERE id=?", rid)
        if row is None:
            return {"error": "需求不存在"}
        if row["status"] != "created":
            return {"error": "套件编排仅对已创建 Aone 需求的需求开放"}
        cur = row["current_step"] or "done"
        if cur in _SUITE_ING.values():
            return {"error": "步骤执行中，请等待完成或到授权清单处理"}
        nxt = _suite_next_step(cur)
        if nxt is None:
            return {"error": "已是计划就绪状态，套件编排完成（止步于计划，不碰业务代码）"}
        key, skill, risk, name = nxt
        instruction, _base = _suite_instruction(key, row)
        try:
            arts = json.loads(row["step_artifacts_json"] or "{}")
        except Exception:
            arts = {}
        if not isinstance(arts, dict):
            arts = {}  # Phase-1 回写为列表，不作为套件前序产物
        ctx = _suite_ctx(row, arts)
        db.update("dev_requests", "id", rid, current_step=_ing_state(key), error=None)
        out = srun.submit_task(app_ctx.cfg, db, app_ctx.notifier, skill, instruction, ctx,
                               str(rid), run_id=row["source_run_id"],
                               extra={"dev_step": key} if risk == "write" else None,
                               on_done=(lambda c, _k=key: _suite_step_done(rid, _k, c))
                               if risk == "read" else None)
        if out["status"] == "denied":
            db.update("dev_requests", "id", rid, current_step=cur, error=out["detail"][:300])
            return {"error": out["detail"]}
        db.audit("dev", "suite_step_submitted", key, out["status"],
                 row["source_run_id"])
        detail = out["detail"]
        if out["status"] == "pending_user":
            detail = f"「{name}」为写操作，已生成待授权记录，请到授权清单确认执行"
        return {"status": out["status"], "step": key, "detail": detail}

    @app.get("/skills", response_class=HTMLResponse)
    def skills_page():
        """本机 Skill 名单（PRD V5 #4）：枚举 ~/.qoder/skills 及场景、风险分级、接入状态。"""
        from . import skillregistry as sreg
        from .render import esc as _e
        from . import toolkb
        data = sreg.policy_summary(cfg, db)
        # 分析链路实际引用的 skill（engine.PROMPT_TEMPLATE 指名：P1 记忆 / P2 取证优先）
        referenced = {"memory", "flyeye-log-query", "sunfire-cli", "flight-order-data-query"}
        in_kb = {t.get("skill") for t in toolkb.load_tools(cfg.workspace)
                 if t.get("type") == "skill"}
        warn = data.get("skill_warnings")
        parts = []
        if warn:
            parts.append(f"<div class='card'><p class='warn'>⚠ 引擎侧 {warn} 个 skill 配置告警"
                         "（部分 skill 未注册，取证能力被削弱）</p></div>")
        head = (f"<h2>本机 Skill 名单（共 {data['total']} 个 · 来源 ~/.qoder/skills）</h2>"
                "<p style='font-size:12px;color:#9fb3c0'>风险策略 config/skill_policy.yaml："
                f"已登记 {data['policy_registered']} 个；<b>未登记一律按 write 处理（默认拒绝自动调用）</b>。"
                " read = 只读取证；write = 外部副作用，调用前必须 auth_exec 授权确认。"
                " 名单实时扫描目录，skill 增删刷新本页即更新。</p>")
        if not data["policy_file"]:
            head += "<p class='warn'>⚠ skill_policy.yaml 不存在：所有 skill 均按未登记（默认拒绝）处理</p>"
        for gname, items in data["groups"]:
            rows = ""
            for s in items:
                risk, reg = data["risk_map"][s["name"]]
                if not reg:
                    risk_html = "<span style='color:#9fb3c0'>未登记 · 默认拒绝</span>"
                elif risk == "read":
                    risk_html = "<span class='ok'>read 只读</span>"
                else:
                    risk_html = "<span class='warn'>write 写（需授权）</span>"
                wired = ("<span class='ok'>分析链路引用</span>" if s["name"] in referenced
                         else "<span style='color:#9fb3c0'>引擎可用</span>")
                if s["name"] in in_kb:
                    wired += "　<span class='ok'>已入工具库</span>"
                desc = _e(s["description"])[:220]
                if len(_e(s["description"])) > 220:
                    desc += "…"
                rows += (f"<tr><td style='white-space:nowrap'><code>{_e(s['name'])}</code></td>"
                         f"<td style='font-size:12px'>{desc}</td>"
                         f"<td style='white-space:nowrap'>{risk_html}</td>"
                         f"<td style='white-space:nowrap'>{wired}</td></tr>")
            parts.append(f"<div class='card'><h3 style='font-size:14px'>{_e(gname)}（{len(items)}）</h3>"
                         "<table><tr><th>skill</th><th>触发场景（SKILL.md description）</th>"
                         "<th>风险分级</th><th>接入状态</th></tr>" + rows + "</table></div>")
        return page(head + "".join(parts))

    @app.post("/api/auth_exec/{exec_id}/confirm")
    def auth_exec_confirm(exec_id: int):
        from . import authlist
        row = db.one("SELECT * FROM auth_exec WHERE id=? AND exec_result='pending_confirm'", exec_id)
        if not row:
            return {"error": "记录不存在或已处理"}
        try:
            payload = json.loads(row["payload"] or "{}")
        except Exception:
            return {"error": "payload 损坏"}
        ok, reason = authlist.check_plan_order(db, row["run_id"],
                                               payload.get("plan_id"), payload.get("step_no"))
        if not ok:
            return {"error": reason}
        if payload.get("step_type") == "skill_task":
            # 模式 B（PRD V5 #2）：授权 write 类 skill 调用——此处是唯一解锁点，
            # 授权前 submit_task 从不发起引擎调用；执行走独立 task-write 档案
            if app_ctx.cfg.agent.get("writes_disabled", False):
                return {"error": "写操作紧急开关已开启，禁止执行"}
            db.update("auth_exec", "id", exec_id, exec_result="executing",
                      reject_reason="skill 任务后台执行中")
            db.audit("skill", "task_confirm_submitted", payload.get("skill", ""),
                     f"request={payload.get('request_id')}", row["run_id"])
            if payload.get("request_id") and not payload.get("dev_step"):
                db.exec("UPDATE dev_requests SET current_step='creating' WHERE id=?",
                        payload["request_id"])

            def _run_skill(eid, pl):
                from . import skillrunner as srun
                import asyncio
                try:
                    contract = asyncio.run(srun.run_task(
                        app_ctx.cfg, db, pl.get("skill"), pl.get("instruction") or "",
                        pl.get("ctx") or "", str(pl.get("request_id")),
                        run_id=pl.get("run_id")))
                except Exception as ex:
                    contract = {"status": "failed", "skill": pl.get("skill"), "summary": "",
                                "artifacts": [], "next_hint": "", "error": str(ex)[:300]}
                if contract.get("status") == "success":
                    db.update("auth_exec", "id", eid, exec_result="executed",
                              reject_reason="")
                    if pl.get("dev_step"):
                        # 模式 C（PRD V5 #2 批次四）：write 类套件步骤（branch）完成，
                        # 只推进 current_step 与产物，不改 status（需求已 created）
                        _suite_step_done(pl.get("request_id"), pl.get("dev_step"), contract)
                    else:
                        url = next(((a or {}).get("ref") for a in contract.get("artifacts") or []
                                    if (a or {}).get("type") == "link"), "")
                        if pl.get("request_id"):
                            db.exec("UPDATE dev_requests SET status='created', aone_url=?, "
                                    "aone_id=?, error='', current_step='done', "
                                    "step_artifacts_json=? WHERE id=?",
                                    url, srun.aone_id_of(contract),
                                    json.dumps(contract.get("artifacts") or [], ensure_ascii=False),
                                    pl["request_id"])
                        db.audit("skill", "dev_request_created", pl.get("skill", ""),
                                 url[:200], pl.get("run_id"))
                        try:
                            app_ctx.notifier.toast(f"Aone 需求已创建：{url}")
                        except Exception:
                            pass
                else:
                    db.update("auth_exec", "id", eid, exec_result="failed",
                              reject_reason=(contract.get("error")
                                             or contract.get("status", ""))[:200])
                    if pl.get("dev_step"):
                        _suite_step_done(pl.get("request_id"), pl.get("dev_step"), contract)
                    elif pl.get("request_id"):
                        db.exec("UPDATE dev_requests SET status='failed', error=?, "
                                "current_step='failed' WHERE id=?",
                                (contract.get("error") or "skill 执行失败")[:300],
                                pl["request_id"])
                        db.audit("skill", "dev_request_failed", pl.get("skill", ""),
                                 (contract.get("error") or "")[:200], pl.get("run_id"))
                        try:
                            app_ctx.notifier.critical(
                                f"skill 任务失败：{pl.get('skill')}，草稿保留可到开发需求页重试")
                        except Exception:
                            pass

            threading.Thread(target=_run_skill, args=(exec_id, payload),
                             daemon=True).start()
            return {"result": f"已授权执行 skill {payload.get('skill')}，"
                              f"结果将回写开发需求页"}
        if payload.get("step_type") == "dingtalk_reply":
            if not app_ctx.cfg.dingtalk.get("reply_enabled", True):
                return {"error": "群回复开关已关闭"}
            md = payload.get("markdown", "")
            if payload.get("plan_id"):
                writes = db.q("SELECT exec_result, payload FROM auth_exec "
                              "WHERE run_id=? AND action_type='ateye_write' ORDER BY id",
                              row["run_id"])
                if writes:
                    lines = []
                    for w in writes:
                        try:
                            wp = json.loads(w["payload"] or "{}")
                            prm = wp.get("suggestion", {}).get("params", {})
                        except Exception:
                            prm = {}
                        mid, sub = prm.get("modifyId"), prm.get("subStatus")
                        if w["exec_result"] == "executed":
                            lines.append(f"审计告警已处理，当前改签单{mid} subStatus已置为{sub}")
                        else:
                            lines.append(f"审计告警处理失败：改签单{mid} 订正未成功，请人工介入")
                    md = "**LocalAgent 方案执行结论**\n\n" + "\n".join(lines)
            if not app_ctx.ding.reply(payload.get("group", ""), md):
                db.audit("dingtalk", "plan_reply_send_failed", payload.get("group", ""),
                         "dws 未投递成功", row["run_id"])
                return {"error": "回复发送失败：消息未投递到钉群，请重试"}
            db.update("auth_exec", "id", exec_id, exec_result="replied", reject_reason="")
            db.audit("dingtalk", "plan_reply_sent", payload.get("group", ""),
                     f"plan step {payload.get('step_no')}", row["run_id"])
            return {"result": f"第{payload.get('step_no')}步已执行：回复已发送到 {payload.get('group')}"}
        entry = next((e for e in app_ctx.cfg.auth_entries if e.get("id") == payload.get("entry_id")), None)
        if entry is None or not entry.get("enabled", False):
            db.update("auth_exec", "id", exec_id, exec_result="rejected", reject_reason="entry missing or disabled")
            return {"error": "授权条目不存在或已停用"}
        params = payload.get("suggestion", {}).get("params", {})
        # 快速预校验：命令渲染失败直接返回，不进后台
        try:
            authlist.render_command(entry, params)
        except ValueError as e:
            db.update("auth_exec", "id", exec_id, exec_result="failed",
                      reject_reason=f"命令渲染失败: {e}"[:200])
            return {"error": f"命令渲染失败：{e}"}
        # 置为执行中并转后台线程，前端立即得到响应，不再阻塞等待 Ateye
        db.update("auth_exec", "id", exec_id, exec_result="executing",
                  reject_reason="后台执行中")
        db.audit("auth", "write_confirm_submitted", entry["id"],
                 f"async exec submitted, entry={entry['id']}", row["run_id"])

        def _run_write(eid, ent, prm, run_id):
            try:
                ok, detail = authlist.execute_write(ent, prm)
            except Exception as ex:
                ok, detail = False, f"执行异常: {ex}"
            db.update("auth_exec", "id", eid,
                      exec_result="executed" if ok else "failed",
                      reject_reason="" if ok else detail[:200])
            mark = "【线上写操作】" if ent.get("env") == "online" else ""
            db.audit("auth", "write_executed_confirmed", ent["id"],
                     mark + detail[:280], run_id)
            if not ok and ent.get("disableOnFailure"):
                authlist.disable_entry(app_ctx.cfg.workspace, ent["id"])
                _reload()

        threading.Thread(target=_run_write,
                         args=(exec_id, entry, params, row["run_id"]),
                         daemon=True).start()
        return {"result": "已提交后台执行，正在运行…（页面将自动刷新结果）"}

    @app.post("/api/auth_exec/{exec_id}/send_reply")
    async def auth_exec_send_reply(exec_id: int, request: Request):
        from .pipeline import UNCERTAIN_MARKERS
        force = False
        try:
            data = await request.json()
            force = bool(data.get("force"))
        except Exception:
            pass
        if not force:
            row = db.one("SELECT payload FROM auth_exec WHERE id=? AND exec_result='pending_reply'",
                         exec_id)
            if row:
                try:
                    pl = json.loads(row["payload"] or "{}")
                except Exception:
                    pl = {}
                text = str(pl.get("summary", "")) + "\n" + str(pl.get("markdown", ""))
                hit = next((m for m in UNCERTAIN_MARKERS if m in text), None)
                if hit:
                    return {"confirm": f"结论含不确定表述「{hit}」，按规范不应回复钉群。仍要发送？"}
        try:
            out = app_ctx.pipeline.send_reply(exec_id)
        except Exception as e:
            db.audit("ui", "send_reply_error", str(exec_id), repr(e)[:200])
            return {"error": f"发送异常：{e}"[:200]}
        if out is None:
            return {"error": "记录不存在或已处理"}
        _run_id, ok = out
        if ok:
            return {"result": "已发送回复到钉群"}
        return {"error": "发送失败：消息未投递到钉群（已保留待回复，可重试），详见审计日志"}

    @app.post("/api/auth_exec/{exec_id}/reject_reply")
    def auth_exec_reject_reply(exec_id: int):
        run_id = app_ctx.pipeline.reject_reply(exec_id)
        if run_id is None:
            return {"error": "记录不存在或已处理"}
        return {"result": "已丢弃该回复"}

    @app.post("/api/auth_exec/{exec_id}/edit_reply")
    async def auth_exec_edit_reply(exec_id: int, request: Request):
        data = await request.json()
        md = data.get("markdown")
        if not isinstance(md, str) or not md.strip():
            return {"error": "回复内容不能为空"}
        row = db.one("SELECT * FROM auth_exec WHERE id=? AND exec_result='pending_reply'", exec_id)
        if row is None:
            return {"error": "记录不存在或已处理"}
        try:
            pl = json.loads(row["payload"] or "{}")
        except Exception:
            pl = {}
        pl["markdown"] = md
        db.exec("UPDATE auth_exec SET payload=? WHERE id=?",
                json.dumps(pl, ensure_ascii=False), exec_id)
        db.audit("dingtalk", "reply_edited", pl.get("group", ""), "", row["run_id"])
        return {"ok": True}

    def _toggle_yaml_flag(key):
        import yaml as _yaml
        p = os.path.join(app_ctx.cfg.workspace, "config", "agent.yaml")
        with open(p, encoding="utf-8") as f:
            agent = _yaml.safe_load(f)
        cur = bool(agent.get(key, False)) if key == "writes_disabled" else bool(agent.get("dingtalk", {}).get(key, True))
        if key == "writes_disabled":
            agent[key] = not cur
        else:
            agent.setdefault("dingtalk", {})[key] = not cur
        with open(p, "w", encoding="utf-8") as f:
            _yaml.safe_dump(agent, f, allow_unicode=True, sort_keys=False)
        _reload()
        return not cur

    @app.post("/api/settings/reply_toggle")
    def reply_toggle():
        return {"reply_enabled": _toggle_yaml_flag("reply_enabled")}

    @app.post("/api/settings/writes_toggle")
    def writes_toggle():
        v = _toggle_yaml_flag("writes_disabled")
        db.audit("auth", "writes_switch_toggled", "", f"writes_disabled={v}", None)
        return {"writes_disabled": v}

    @app.post("/api/settings/pause_toggle")
    def pause_toggle():
        cur = db.get_state("tasks_paused") == "1"
        db.set_state("tasks_paused", "0" if cur else "1")
        db.audit("task", "tasks_pause_toggled", "", str(not cur), None)
        return {"paused": not cur}

    @app.post("/api/settings/process_mode_toggle")
    def process_mode_toggle():
        import yaml as _yaml
        p = os.path.join(app_ctx.cfg.workspace, "config", "agent.yaml")
        with open(p, encoding="utf-8") as f:
            agent = _yaml.safe_load(f) or {}
        dt = agent.setdefault("dingtalk", {})
        new = "all" if dt.get("process_mode", "at_me_only") == "at_me_only" else "at_me_only"
        dt["process_mode"] = new
        with open(p, "w", encoding="utf-8") as f:
            _yaml.safe_dump(agent, f, allow_unicode=True, sort_keys=False)
        _reload()
        db.audit("task", "process_mode_toggled", "", new)
        return {"mode": new}

    @app.post("/api/settings/listen_all_toggle")
    def listen_all_toggle():
        import yaml as _yaml
        p = os.path.join(app_ctx.cfg.workspace, "config", "agent.yaml")
        with open(p, encoding="utf-8") as f:
            agent = _yaml.safe_load(f) or {}
        dt = agent.setdefault("dingtalk", {})
        new = not bool(dt.get("listen_all", False))
        dt["listen_all"] = new
        with open(p, "w", encoding="utf-8") as f:
            _yaml.safe_dump(agent, f, allow_unicode=True, sort_keys=False)
        _reload()
        db.audit("task", "listen_all_toggled", "", f"listen_all={new}")
        return {"listen_all": new}

    @app.post("/api/settings/engine_fallback_toggle")
    def engine_fallback_toggle():
        import yaml as _yaml
        p = os.path.join(app_ctx.cfg.workspace, "config", "agent.yaml")
        with open(p, encoding="utf-8") as f:
            agent = _yaml.safe_load(f) or {}
        eng = agent.setdefault("engines", {})
        new = not bool(eng.get("allow_fallback", False))
        eng["allow_fallback"] = new
        with open(p, "w", encoding="utf-8") as f:
            _yaml.safe_dump(agent, f, allow_unicode=True, sort_keys=False)
        _reload()
        fb = eng.get("fallback") or []
        db.audit("engine", "engine_fallback_toggled", "",
                 f"allow_fallback={new}，fallback={fb}", None)
        return {"allow_fallback": new}

    @app.get("/groups", response_class=HTMLResponse)
    def groups_page():
        from . import configsync
        from .correlate import FAMILIES
        gs = configsync.load_groups(app_ctx.cfg.workspace)
        MODE_DESC = {"alert": "报警全量采集（@我 走报警规则匹配）",
                     "at_me": "仅采集@我消息（轻量接入）",
                     "both": "报警全量 + @我 都采集"}
        rows = ""
        for i, g in enumerate(gs):
            types = g.get("auto_reply_types") or []
            boxes = "".join(
                f"<label style='margin-right:6px;font-size:12px'>"
                f"<input type='checkbox' value='{f}'{' checked' if f in types else ''}>{f}</label>"
                for f in FAMILIES)
            types_cell = (f"<span id='types_lbl_{i}' style='font-size:12px;color:"
                          f"{'#7ee7b0' if types else '#9fb3c0'}'>"
                          f"{'、'.join(types) if types else '未放开（全部转人工确认）'}</span> "
                          f"<button class='gray' onclick=\"gtoggleEdit({i})\">设置</button>"
                          f"<div id='types_{i}' style='display:none;margin-top:6px'>"
                          f"{boxes}<br><button class='gray' onclick=\"gsaveTypes({i})\">保存</button></div>")
            m = g.get("mode")
            mode_cell = (f"{m}<br><span style='font-size:11px;color:#9fb3c0'>"
                         f"{MODE_DESC.get(m, '未配置采集')}</span>")
            if g.get("collect_desc"):
                mode_cell += (f"<br><span style='font-size:11px;color:#9fb3c0'>"
                              f"{g['collect_desc']}</span>")
            if not g.get("enabled", True) or m not in ("alert", "at_me", "both"):
                mode_cell += "<br><span style='font-size:11px;color:#e8a87c'>实际不采集</span>"
            rows += (f"<tr><td>{g.get('name')}</td><td style='font-size:12px'>{mode_cell}</td>"
                     f"<td>{g.get('id') or '-'}</td><td>{'启用' if g.get('enabled', True) else '停用'}</td>"
                     f"<td style='font-size:12px'>{types_cell}</td>"
                     f"<td><button class='gray' onclick=\"gact('toggle',{i})\">启停</button> "
                     f"<button class='gray' onclick=\"gact('resolve',{i})\">解析ID</button> "
                     f"<button class='gray' onclick=\"gact('remove',{i})\">移除</button></td></tr>")
        fam_txt = "、".join(FAMILIES)
        body = f"""<script>
async function gact(op,i){{try{{const r=await fetch('/api/groups/'+op+'/'+i,{{method:'POST'}});
if(!r.ok)throw new Error('HTTP '+r.status);const j=await r.json();if(j.error)alert(j.error);location.reload()}}catch(e){{alert('操作失败：'+e.message)}}}}
async function gadd(){{const name=prompt('钉群名称');if(!name)return;const mode=prompt('模式 alert=报警匹配 / at_me=@我专项 / both','alert');if(!mode)return;
try{{const r=await fetch('/api/groups/add',{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{name:name,mode:mode}})}});
if(!r.ok)throw new Error('HTTP '+r.status);const j=await r.json();if(j.error)throw new Error(j.error);location.reload()}}catch(e){{alert('添加失败：'+e.message)}}}}
function gtoggleEdit(i){{const d=document.getElementById('types_'+i);d.style.display=(d.style.display==='none')?'':'none'}}
async function gsaveTypes(i){{const v=[...document.querySelectorAll('#types_'+i+' input:checked')].map(x=>x.value).join(',');
try{{const r=await fetch('/api/groups/auto_reply_types/'+i,{{method:'POST',headers:{{'Content-Type':'application/json'}},body:JSON.stringify({{types:v}})}});
if(!r.ok)throw new Error('HTTP '+r.status);const j=await r.json();if(j.error)throw new Error(j.error);location.reload()}}catch(e){{alert('保存失败：'+e.message)}}}}
</script>
<div class="card"><h2>钉钉群配置（授权范围）</h2>
<table><tr><th>群名</th><th>模式</th><th>会话ID</th><th>状态</th><th>自动回复报警类型</th><th>操作</th></tr>{rows}</table>
<p><button onclick="gadd()">添加钉群</button>
<span style="color:#9fb3c0;font-size:12px">保存即热加载生效；LocalAgent 仅处理启用群的消息。自动回复精确到「群×报警类型」：仅勾选的类型自动回复，未勾选与未分类报警一律转人工确认卡片。合法类型：{fam_txt}</span></p></div>"""
        listen_all = bool(app_ctx.cfg.dingtalk.get("listen_all", False))
        gmode = app_ctx.cfg.dingtalk.get("process_mode", "at_me_only")
        overrides = "、".join(f"{g['name']}={g['process_mode']}"
                             for g in app_ctx.cfg.groups if g.get("process_mode"))
        body += ("<div class='card'><h2>监听范围</h2>"
                 f"<span style='color:#9fb3c0;font-size:12px'>私聊采集："
                 f"{'开启（默认）' if app_ctx.cfg.dingtalk.get('private_collect', True) else '已关闭'}"
                 "　<a href='/inbox?source=private' style='color:#6db3f2'>去私聊分类开关</a></span><br>"
                 f"<span class='{'warn' if not listen_all else 'ok'}'>"
                 f"{'仅处理@我的消息（非@我不处理、不展示）' if not listen_all else '监听处理所有告警消息'}</span>"
                 + "　<button class='gray' onclick=\"fetch('/api/settings/listen_all_toggle',"
                 "{method:'POST'}).then(()=>location.reload())\">"
                 f"{'开启全量监听' if not listen_all else '恢复仅@我'}</button>"
                 + (f"<br><span style='color:#9fb3c0;font-size:12px'>兼容旧处理模式：默认 {gmode}"
                    + (f"；群覆盖：{overrides}" if overrides else "") + "</span>" if overrides or gmode else "")
                 + "</div>")
        return page(body)

    @app.post("/api/groups/add")
    async def groups_add(request: Request):
        from . import configsync
        data = await request.json()
        name = (data.get("name") or "").strip()
        mode = data.get("mode") or "alert"
        if not name or mode not in ("alert", "at_me", "both"):
            return {"error": "参数无效：name 必填，mode 为 alert/at_me/both"}
        ws = app_ctx.cfg.workspace
        gs = configsync.load_groups(ws)
        if any(g.get("name") == name for g in gs):
            return {"error": "群已存在"}
        gs.append({"name": name, "mode": mode, "id": "", "enabled": True, "auto_reply": False})
        configsync.save_groups(ws, gs)
        _reload()
        return {"ok": True}

    @app.post("/api/groups/auto_reply_types/{idx}")
    async def groups_auto_reply_types(idx: int, request: Request):
        from . import configsync
        from .correlate import FAMILIES
        data = await request.json()
        raw = (data.get("types") or "").strip()
        types = [t.strip() for t in raw.replace("，", ",").split(",") if t.strip()]
        bad = [t for t in types if t not in FAMILIES]
        if bad:
            return {"error": f"非法类型：{'、'.join(bad)}；合法值：{'、'.join(FAMILIES)}"}
        ws = app_ctx.cfg.workspace
        gs = configsync.load_groups(ws)
        if idx < 0 or idx >= len(gs):
            return {"error": "索引越界"}
        gs[idx]["auto_reply_types"] = types
        configsync.save_groups(ws, gs)
        _reload()
        db.audit("config", "auto_reply_types_updated", gs[idx].get("name", ""),
                 ",".join(types) or "(清空)")
        return {"ok": True}

    @app.post("/api/groups/{op}/{idx}")
    def groups_op(op: str, idx: int):
        import json as _json
        import subprocess
        from . import configsync
        ws = app_ctx.cfg.workspace
        gs = configsync.load_groups(ws)
        if idx < 0 or idx >= len(gs):
            return {"error": "索引越界"}
        g = gs[idx]
        if op == "toggle":
            g["enabled"] = not g.get("enabled", True)
        elif op == "remove":
            gs.pop(idx)
        elif op == "resolve":
            r = subprocess.run(["dws", "chat", "search", "--query", g.get("name", ""),
                                "--format", "json"], capture_output=True, timeout=30)
            try:
                items = _json.loads(r.stdout.decode()).get("result", {}).get("groups") or []
                hit = next((x for x in items if x.get("title") == g.get("name")), None)
                if not hit:
                    return {"error": "未搜到同名群，请确认群名"}
                g["id"] = hit.get("openConversationId", "")
            except Exception as e:
                return {"error": f"解析失败：{e}"}
        else:
            return {"error": "未知操作"}
        configsync.save_groups(ws, gs)
        _reload()
        return {"ok": True}

    def _reload():
        from .config import Config
        cfg = Config()
        app_ctx.cfg = cfg
        app_ctx.pipeline.cfg = cfg
        app_ctx.notifier.cfg = cfg
        app_ctx.ding.cfg = cfg
        if hasattr(app_ctx.ding, "groups"):
            app_ctx.ding.groups = {g.get("name"): g for g in cfg.groups}

    @app.get("/solutions", response_class=HTMLResponse)
    def solutions_page():
        from . import solutions as solmod
        sols = solmod.load_solutions(app_ctx.cfg.workspace)
        entries_by_id = {e.get("id"): e for e in app_ctx.cfg.auth_entries}
        wd = bool(app_ctx.cfg.agent.get("writes_disabled", False))
        sol_src = app_ctx.cfg.agent.get("solutions", {})
        src_url = sol_src.get("source_yuque", "")
        src_dir = sol_src.get("source_dir", "")
        tpl_url = sol_src.get("template_url", "")
        body = """<script>
async function gate(code){const r=await fetch('/api/solutions/gate/'+code,{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({})});const j=await r.json();
alert(j.ok?('门禁已：'+(j.enabled?'开启':'关闭')):(j.error||'失败'));location.reload()}
async function sedit(code){const y=prompt('粘贴该方案的完整 YAML（code/name/enabled/write_entry_id/diagnose/steps）：');if(!y)return;
const r=await fetch('/api/solutions/edit/'+code,{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({yaml:y})});const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function sadd(){const y=prompt('粘贴新方案 YAML（必含 code/name；写操作需 write_entry_id 且 enabled 默认 false）：');if(!y)return;
const r=await fetch('/api/solutions/add',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({yaml:y})});const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function sdel(code){if(!confirm('删除方案 '+code+' ？'))return;
const r=await fetch('/api/solutions/delete/'+code,{method:'POST'});const j=await r.json();
if(j.error)alert(j.error);location.reload()}
async function syuque(){const u=prompt('粘贴语雀方案文档 URL（同步后门禁重置为关闭，执行仍需人工开启）：','SYNC_DEFAULT_URL');if(!u)return;
const r=await fetch('/api/solutions/sync_yuque',{method:'POST',headers:{'Content-Type':'application/json'},
body:JSON.stringify({url:u})});const j=await r.json();
alert(j.ok?('已同步方案 '+j.code+'（门禁关闭）'):(j.error||'同步失败'));location.reload()}
</script>"""
        body += (f"<div class='card'><h2>解决方案库（按告警码沉淀）</h2>"
                 f"<p class='{'err' if wd else 'ok'}'>写操作紧急开关：{'已禁用（优先级最高）' if wd else '正常'}</p>"
                 + (f"<p style='font-size:12px;color:#9fb3c0'>默认方案来源："
                    f"<a style='color:#38bdf8' target='_blank' href='{src_url}'>语雀·{src_dir or '团队空间'}</a>"
                    + (f"　<a style='color:#38bdf8' target='_blank' href='{tpl_url}'>解决方案模板</a>" if tpl_url else "")
                    + "（方案默认从该空间获取）</p>" if src_url else "")
                 + f"<p><button onclick='sadd()'>新增方案</button> "
                 f"<button class='gray' onclick='syuque()'>从语雀同步</button> "
                 f"<span style='color:#9fb3c0;font-size:12px'>方案知识始终注入分析；写操作须门禁开启 + 授权条目启用 + 二次确认</span></p>"
                 f"<table><tr><th>告警码</th><th>名称</th><th>写门禁</th><th>动作列表</th><th>方案内容</th><th>操作</th></tr>")
        for s in sols:
            code = s.get("code", "")
            acts_txt = ""
            for a in solmod.normalize_actions(s):
                label = solmod.ACTION_LABELS.get(a.get("type"), a.get("type"))
                extra = ""
                if a.get("type") == "ateye_write" and a.get("write_entry_id"):
                    we = entries_by_id.get(a["write_entry_id"])
                    extra = (f" {a['write_entry_id']} <span class='{'ok' if we and we.get('enabled') else 'err'}'>"
                             f"{'已启用' if we and we.get('enabled') else ('已禁用' if we else '条目不存在')}</span>")
                    if a.get("tool_id"):
                        extra += (f"　<span style='color:#38bdf8'>工具库 {a['tool_id']}</span>")
                elif a.get("feature"):
                    extra = f" {a['feature']}"
                acts_txt += f"<div style='font-size:11px'>· {label}{extra}</div>"
            gate_txt = (f"<span class='{'ok' if s.get('enabled') else 'warn'}'>"
                        f"{'开启' if s.get('enabled') else '关闭'}</span>")
            detail = "".join(f"诊断：{d}<br>" for d in (s.get("diagnose") or [])[:2]) \
                + "".join(f"步骤：{t}<br>" for t in (s.get("steps") or [])[:2])
            body += (f"<tr><td><code style='color:#7ee7b0'>{code}</code></td><td>{s.get('name','')}</td>"
                     f"<td>{gate_txt}</td><td>{acts_txt or '-'}</td>"
                     f"<td style='font-size:11px;color:#9fb3c0'>{detail}"
                     f"<details><summary style='cursor:pointer'>完整</summary><pre>"
                     f"诊断：{chr(10).join(s.get('diagnose') or []) or '无'}{chr(10)}"
                     f"步骤：{chr(10).join(s.get('steps') or []) or '无'}</pre></details></td>"
                     f"<td><button class='gray' onclick=\"gate('{code}')\">切换门禁</button> "
                     f"<button class='gray' onclick=\"sedit('{code}')\">编辑</button> "
                     f"<button class='red' onclick=\"sdel('{code}')\">删除</button></td></tr>")
        body = body.replace("SYNC_DEFAULT_URL", src_url)
        return page(body + "</table></div>")

    @app.get("/api/solutions")
    def api_solutions():
        from . import solutions as solmod
        return {"solutions": solmod.load_solutions(app_ctx.cfg.workspace)}

    @app.post("/api/solutions/gate/{code}")
    async def api_solution_gate(code: str, request: Request):
        from . import solutions as solmod
        data = await request.json()
        sols = solmod.load_solutions(app_ctx.cfg.workspace)
        s = solmod.get_solution(sols, code)
        if s is None:
            return {"error": "方案不存在"}
        new = bool(data.get("enabled")) if "enabled" in data else not bool(s.get("enabled"))
        solmod.set_gate(app_ctx.cfg.workspace, code, new)
        _reload()
        db.audit("auth", "solution_gate_toggled", code, f"enabled={new}")
        return {"ok": True, "enabled": new}

    @app.post("/api/solutions/add")
    async def api_solution_add(request: Request):
        import yaml as _yaml
        from . import solutions as solmod
        data = await request.json()
        try:
            s = _yaml.safe_load(data.get("yaml") or "")
        except Exception as e:
            return {"error": f"YAML 解析失败：{e}"}
        if not isinstance(s, dict) or not s.get("code") or not s.get("name"):
            return {"error": "方案必须包含 code 与 name"}
        sols = solmod.load_solutions(app_ctx.cfg.workspace)
        if solmod.get_solution(sols, s["code"]):
            return {"error": f"方案 {s['code']} 已存在"}
        s.setdefault("enabled", False)
        s["updated_at"] = now()
        sols.append(s)
        solmod.save_solutions(app_ctx.cfg.workspace, sols)
        _reload()
        db.audit("auth", "solution_added", s["code"])
        return {"ok": True}

    @app.post("/api/inbox/solution_draft")
    async def api_inbox_solution_draft(request: Request):
        """P5 沉淀闭环（设计 §4.3）：消息报告侧车 candidate_solution → 方案库草稿。
        服务端取数（客户端只传 msg_id），入库强制 enabled=false（门禁默认关，
        不触发任何执行）；tool_id 引用未沉淀工具一律拒绝（防幻觉）。"""
        import json as _json
        import os as _os
        from . import solutions as solmod
        from . import toolkb
        data = await request.json()
        mid = (data.get("msg_id") or "").strip()
        m = db.one("SELECT * FROM messages WHERE msg_id=?", mid) if mid else None
        if m is None:
            return {"error": "消息不存在"}
        if not m["run_id"]:
            return {"error": "消息无分析记录（run）"}
        run = db.one("SELECT * FROM runs WHERE run_id=?", m["run_id"])
        if run is None or not run["report_path"]:
            return {"error": "消息无分析报告"}
        try:
            with open(_os.path.join(app_ctx.cfg.workspace, run["report_path"][:-3] + ".json"),
                      encoding="utf-8") as f:
                rep = _json.load(f)
        except (OSError, ValueError):
            return {"error": "报告侧车缺失或损坏"}
        cand = rep.get("candidate_solution")
        if not isinstance(cand, dict) or not str(cand.get("code", "")).strip() \
                or not str(cand.get("name", "")).strip():
            return {"error": "报告无有效方案草稿（缺 code/name）"}
        code = str(cand["code"]).strip()
        if not re.match(r"^[A-Z][A-Z0-9_]{3,63}$", code):
            return {"error": f"告警码格式非法：{code}"}
        sols = solmod.load_solutions(app_ctx.cfg.workspace)
        if solmod.get_solution(sols, code):
            return {"error": f"方案 {code} 已存在，勿重复沉淀"}
        tools = toolkb.load_tools(app_ctx.cfg.workspace)
        missing = [a.get("tool_id") for a in (cand.get("actions") or [])
                   if isinstance(a, dict) and a.get("tool_id")
                   and toolkb.get_tool(tools, a["tool_id"]) is None]
        if missing:
            return {"error": f"动作引用工具未沉淀：{('、'.join(missing))}（先在 /tools 沉淀后再试）"}
        s = dict(cand)
        s["enabled"] = False
        s["updated_at"] = now()
        sols.append(s)
        solmod.save_solutions(app_ctx.cfg.workspace, sols)
        _reload()
        db.audit("auth", "solution_draft_added", code,
                 f"msg={mid} 门禁默认关闭", m["run_id"])
        return {"ok": True, "code": code}

    @app.post("/api/solutions/edit/{code}")
    async def api_solution_edit(code: str, request: Request):
        import yaml as _yaml
        from . import solutions as solmod
        data = await request.json()
        try:
            s = _yaml.safe_load(data.get("yaml") or "")
        except Exception as e:
            return {"error": f"YAML 解析失败：{e}"}
        if not isinstance(s, dict) or not s.get("code") or not s.get("name"):
            return {"error": "方案必须包含 code 与 name"}
        sols = solmod.load_solutions(app_ctx.cfg.workspace)
        old = solmod.get_solution(sols, code)
        if old is None:
            return {"error": "方案不存在"}
        s.setdefault("enabled", False)
        s["updated_at"] = now()
        sols[sols.index(old)] = s
        solmod.save_solutions(app_ctx.cfg.workspace, sols)
        _reload()
        db.audit("auth", "solution_edited", code)
        return {"ok": True}

    @app.post("/api/solutions/delete/{code}")
    def api_solution_delete(code: str):
        from . import solutions as solmod
        sols = solmod.load_solutions(app_ctx.cfg.workspace)
        old = solmod.get_solution(sols, code)
        if old is None:
            return {"error": "方案不存在"}
        sols.remove(old)
        solmod.save_solutions(app_ctx.cfg.workspace, sols)
        _reload()
        db.audit("auth", "solution_deleted", code)
        return {"ok": True}

    @app.post("/api/solutions/sync_yuque")
    async def api_solution_sync_yuque(request: Request):
        import subprocess
        import sys as _sys
        from . import solutions as solmod
        data = await request.json()
        url = (data.get("url") or "").strip()
        if not url.startswith("http"):
            return {"error": "请提供语雀文档 URL"}
        script = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                              "scripts", "yuque_solution_sync.py")
        try:
            r = subprocess.run([_sys.executable, script, "--url", url],
                               capture_output=True, timeout=300)
        except subprocess.TimeoutExpired:
            return {"error": "同步超时(300s)"}
        out = r.stdout.decode(errors="replace")
        obj = None
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("{"):
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
        if obj is None:
            return {"error": f"同步失败：{out[:200] or r.stderr.decode(errors='replace')[:200]}"}
        if obj.get("error"):
            return {"error": obj["error"]}
        obj["enabled"] = False  # 同步后门禁强制关闭，执行须人工开启
        obj["updated_at"] = now()
        sols = solmod.load_solutions(app_ctx.cfg.workspace)
        old = solmod.get_solution(sols, obj["code"])
        if old is not None:
            sols[sols.index(old)] = obj
        else:
            sols.append(obj)
        solmod.save_solutions(app_ctx.cfg.workspace, sols)
        _reload()
        db.audit("auth", "solution_synced_yuque", obj["code"], url[:200])
        return {"ok": True, "code": obj["code"], "enabled": False}

    @app.get("/tools", response_class=HTMLResponse)
    def tools_page():
        """工具知识库（D5，设计 §4.2）：写工具完整语义沉淀——参数怎么构造、
        前置条件、副作用、复核方法。与 solutions（何时用）/auth_list（允不允许）
        三库解耦互相引用。编辑保存前校验 + 审计（条目直接影响执行参数构造）。"""
        from . import render as rdr
        from . import skillregistry as skreg
        from . import toolkb
        tools = toolkb.load_tools(app_ctx.cfg.workspace)
        entries_by_id = {e.get("id"): e for e in app_ctx.cfg.auth_entries}
        skills = {s["name"]: s for s in skreg.scan()}
        policy = skreg.load_policy(app_ctx.cfg)
        body = """<script>
async function tadd(){const y=prompt('粘贴新工具 YAML（必含 id/name/type/exec_channel；type=skill 须含 skill 且须在本机注册表）：');if(!y)return;
const r=await fetch('/api/tools/add',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({yaml:y})});
const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function tedit(id){const y=prompt('粘贴该工具的完整 YAML（id/name/type/exec_channel/params/...）：');if(!y)return;
if(!confirm('确认保存工具 '+id+'？工具条目直接影响执行参数构造。'))return;
const r=await fetch('/api/tools/edit/'+id,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({yaml:y})});
const j=await r.json();if(j.error)alert(j.error);location.reload()}
async function tdel(id){if(!confirm('删除工具 '+id+' ？引用该 tool_id 的方案将回退 write_entry_id 直连。'))return;
const r=await fetch('/api/tools/delete/'+id,{method:'POST'});const j=await r.json();
if(j.error)alert(j.error);location.reload()}
</script>"""
        body += ("<div class='card'><h2>工具知识库（Tool KB）</h2>"
                 "<p><button onclick='tadd()'>新增工具</button> "
                 "<span style='color:#9fb3c0;font-size:12px'>动作用什么工具做：参数构造/前置条件/"
                 "副作用/复核。授权终检仍在 <a style='color:#38bdf8' href='/authlist'>授权清单</a>；"
                 "方案引用见 <a style='color:#38bdf8' href='/solutions'>方案库</a>（action.tool_id）</span></p>"
                 "<table><tr><th>ID</th><th>名称</th><th>类型</th><th>应用/平台</th><th>环境</th>"
                 "<th>风险</th><th>授权通道</th><th>参数</th><th>语义</th><th>操作</th></tr>")
        for t in tools:
            cls, label = toolkb.channel_status(entries_by_id.get(t.get("exec_channel")), db)
            risk_cls = "err" if t.get("risk") == "write" else "ok"
            type_txt = {"command": "命令行", "skill": "Skill"}[t.get("type", "")]
            inv = (f"invoker：{rdr.esc(t['invoker'])}<br>nodeGroup：{rdr.esc(t.get('node_group') or '')}"
                   f"<br>unit：{rdr.esc(t.get('unit') or '')}" if t.get("type") == "command" else "")
            if t.get("type") == "skill":
                sname = t.get("skill") or ""
                sk = skills.get(sname)
                srisk = skreg.risk_of(sname, policy)[0] if sname else ""
                sdom = skreg.domain_of(sname, policy)
                inv = (f"skill：{rdr.esc(sname)} "
                       f"<span class='{'ok' if sk else 'err'}'>{'注册表命中' if sk else '本机不存在'}</span><br>"
                       f"策略风险：{srisk}　domain：{sdom or '未标注'}<br>"
                       + (f"触发场景：{rdr.esc((sk.get('description') or '')[:60])}" if sk else ""))
            pt = toolkb.params_table(t)
            params_txt = "".join(
                f"<div style='font-size:11px'>· <code style='color:#7ee7b0'>{rdr.esc(p['key'])}</code>"
                f"：{rdr.esc(p['desc'])}<br><span style='color:#9fb3c0'>来源：{rdr.esc(p['source'])}"
                + (f"　取值：{rdr.esc('；'.join(f'{k}={v}' for k, v in p['values'].items()))}"
                   if p["values"] else "")
                + (f"<br>校验：<code>{rdr.esc(p['validation'])}</code>" if p["validation"] else "")
                + "</span></div>" for p in pt) or "无"
            sem = "".join(f"<div style='font-size:11px'>前置：{rdr.esc(x)}</div>"
                          for x in (t.get("preconditions") or []))
            sem += "".join(f"<div style='font-size:11px'>副作用：{rdr.esc(t['side_effects'])}</div>"
                           if t.get("side_effects") else "")
            sem += (f"<div style='font-size:11px'>复核：{rdr.esc(t['verification'])}</div>"
                    if t.get("verification") else "")
            sem += (f"<div style='font-size:11px;color:#9fb3c0'>{rdr.esc(t.get('usage_notes') or '')}</div>"
                    if t.get("usage_notes") else "")
            body += (f"<tr><td><code style='color:#7ee7b0'>{rdr.esc(t.get('id', ''))}</code></td>"
                     f"<td>{rdr.esc(t.get('name', ''))}</td><td>{type_txt}</td>"
                     f"<td style='font-size:11px'>{rdr.esc(t.get('app', ''))}·{rdr.esc(t.get('platform', ''))}"
                     f"<br>{inv}</td><td>{rdr.esc(t.get('env', ''))}</td>"
                     f"<td><span class='{risk_cls}'>{rdr.esc(t.get('risk', ''))}</span></td>"
                     f"<td style='font-size:11px'>{rdr.esc(t.get('exec_channel', ''))} "
                     f"<span class='{cls}'>{label}</span></td>"
                     f"<td style='font-size:11px'>{params_txt}</td>"
                     f"<td style='font-size:11px'>{sem or '-'}</td>"
                     f"<td><button class='gray' onclick=\"tedit('{rdr.esc(t.get('id', ''))}')\">编辑</button> "
                     f"<button class='red' onclick=\"tdel('{rdr.esc(t.get('id', ''))}')\">删除</button></td></tr>")
        body += ("</table><p style='color:#9fb3c0;font-size:12px'>首条迁移：trp-ateye-modify-substatus "
                 "（方案 TRP_INTER_MODIFY_STATUS_ADUIT 命令模板反解 + 语义补齐）。</p></div>")
        return page(body)

    def _tools_validate_and_save(t, existing_id=None, action=""):
        """新增/编辑共用：YAML 解析 → schema 校验（含 skill 注册表防幻觉）→ 保存 + 审计。"""
        import yaml as _yaml
        from . import skillregistry as skreg
        from . import toolkb
        tools = toolkb.load_tools(app_ctx.cfg.workspace)
        if existing_id is not None:
            old = toolkb.get_tool(tools, existing_id)
            if old is None:
                return {"error": "工具不存在"}
            tools.remove(old)
        errs = toolkb.validate_tool(t, tools=tools,
                                    skills=[s["name"] for s in skreg.scan()] or None)
        if errs:
            return {"error": "校验失败：" + "；".join(errs)}
        t.setdefault("updated_at", now())
        tools.append(t)
        toolkb.save_tools(app_ctx.cfg.workspace, tools)
        _reload()
        db.audit("auth", f"tool_{action or 'saved'}", t.get("id", ""),
                 f"{t.get('type')}/{t.get('app')}/{t.get('exec_channel')}")
        return {"ok": True}

    @app.post("/api/tools/add")
    async def api_tool_add(request: Request):
        import yaml as _yaml
        data = await request.json()
        try:
            t = _yaml.safe_load(data.get("yaml") or "")
        except Exception as e:
            return {"error": f"YAML 解析失败：{e}"}
        return _tools_validate_and_save(t, action="added")

    @app.post("/api/tools/edit/{tid}")
    async def api_tool_edit(tid: str, request: Request):
        import yaml as _yaml
        data = await request.json()
        try:
            t = _yaml.safe_load(data.get("yaml") or "")
        except Exception as e:
            return {"error": f"YAML 解析失败：{e}"}
        return _tools_validate_and_save(t, existing_id=tid, action="edited")

    @app.post("/api/tools/delete/{tid}")
    def api_tool_delete(tid: str):
        from . import toolkb
        tools = toolkb.load_tools(app_ctx.cfg.workspace)
        old = toolkb.get_tool(tools, tid)
        if old is None:
            return {"error": "工具不存在"}
        tools.remove(old)
        toolkb.save_tools(app_ctx.cfg.workspace, tools)
        _reload()
        db.audit("auth", "tool_deleted", tid)
        return {"ok": True}

    @app.get("/audit", response_class=HTMLResponse)
    def audit_page(days: str = "7", cat: str = "", kw: str = "",
                   page_n: str = "1", per: str = "50"):
        from . import render as rdr
        days = _int(days, 7)
        days = 0 if days < 0 else min(days, 30)
        page_n = _int(page_n, 1)
        per = _int(per, 50)
        where, args = _audit_where(days, cat, kw)
        total = db.one(f"SELECT COUNT(*) c FROM audit_logs WHERE {where}", *args)["c"]
        pages = max(1, (total + per - 1) // per)
        page_n = max(1, min(page_n, pages))
        rows = db.q(f"SELECT * FROM audit_logs WHERE {where} "
                    f"ORDER BY log_id DESC LIMIT {per} OFFSET {(page_n - 1) * per}", *args)
        cats = [r["c"] for r in db.q("SELECT DISTINCT category c FROM audit_logs")]
        sensitive = ("writes", "reply", "toggle", "pause", "quit", "delete", "confirm", "edited")
        c_opts = "".join(f"<option value='{rdr.esc(c)}'{' selected' if c == cat else ''}>"
                         f"{rdr.esc(c)}</option>" for c in cats)
        d_sel = "".join(f"<option value='{d}'{' selected' if d == days else ''}>{lb}</option>"
                        for d, lb in ((0, "全部时间"), (1, "近1天"), (7, "近7天"), (30, "近30天")))
        flt = ("<form method='get' action='/audit' style='display:flex;gap:8px;"
               "flex-wrap:wrap;align-items:center;font-size:12px'>"
               f"<select name='days'>{d_sel}</select> "
               f"分类 <select name='cat'><option value=''>全部</option>{c_opts}</select> "
               f"<input name='kw' style='width:140px' placeholder='动作/对象/详情模糊筛选' "
               f"value='{rdr.esc(kw)}'> "
               "<button class='gray' style='font-size:11px;padding:2px 8px'>筛选</button></form>")
        bar = ("<div style='margin:8px 0;display:flex;gap:10px;align-items:center;"
               "font-size:12px;flex-wrap:wrap'>"
               "<label style='cursor:pointer'><input type='checkbox' "
               "onchange='audSelPage(this)'>全选本页</label>"
               "<button class='gray' style='font-size:11px;padding:2px 8px' "
               "onclick='audSelAllIds()'>全部勾选（跨页，按当前筛选）</button>"
               "<button class='gray' style='font-size:11px;padding:2px 8px' "
               "onclick='audBulkDelete()'>删除选中</button>"
               "<button class='gray' style='font-size:11px;padding:2px 8px' "
               "onclick='audDelAll()'>全部删除（按当前筛选）</button>"
               "<span id='audSelCount' style='color:#38bdf8'></span>"
               "<button class='gray' style='font-size:11px;padding:2px 8px' "
               "onclick='audSelClear()'>清空选择</button>"
               "<span style='color:#9fb3c0'>勾选跨页/跨筛选累计；删除动作本身会留审计"
               "记录</span></div>")
        js = """<script>
const AUD_KEY='auditBulkLogIds';
const audLoad=()=>{try{return JSON.parse(localStorage.getItem(AUD_KEY))||[]}catch(e){return[]}};
const audSave=a=>localStorage.setItem(AUD_KEY,JSON.stringify(a));
function audSelUI(){const s=audLoad();
const all=[...document.querySelectorAll('.sel')];
all.forEach(x=>{if(s.includes(String(x.value)))x.checked=true});
const el=document.getElementById('audSelCount');
if(el)el.textContent=s.length?('已选 '+s.length+' 条（跨页累计）'):''}
function audTrack(cb){let s=audLoad();
if(cb.checked){if(!s.includes(cb.value))s.push(cb.value)}
else{s=s.filter(x=>x!==cb.value)}
audSave(s);audSelUI()}
function audSelPage(cb){let s=audLoad();
document.querySelectorAll('.sel').forEach(x=>{
if(cb.checked){if(!s.includes(x.value))s.push(x.value)}
else{s=s.filter(v=>v!==x.value)}
x.checked=cb.checked});
audSave(s);audSelUI()}
function audSelClear(){audSave([]);
document.querySelectorAll('.sel').forEach(x=>x.checked=false);audSelUI()}
async function audSelAllIds(){try{
const r=await fetch('/api/audit/ids'+location.search);
const j=await r.json();if(j.error)throw new Error(j.error);
audSave(j.log_ids||[]);audSelUI();
alert('已勾选当前筛选下全部 '+(j.log_ids||[]).length+' 条（共 '+j.total+' 条，跨页累计）')
}catch(e){alert('全部勾选失败：'+e.message)}}
async function audBulkDelete(){const ids=audLoad();
if(!ids.length){alert('请先勾选要删除的日志');return}
if(!confirm('删除已选的 '+ids.length+' 条审计日志（跨页/跨筛选累计）？不可恢复。'))return;
let del=0,err=null;
for(let i=0;i<ids.length;i+=400){try{
const r=await fetch('/api/audit/bulk_delete',{method:'POST',
headers:{'Content-Type':'application/json'},
body:JSON.stringify({log_ids:ids.slice(i,i+400)})});
const j=await r.json();if(j.error)throw new Error(j.error);del+=j.deleted
}catch(e){err=e;break}}
if(err){alert('部分删除失败：'+err.message+'（已删 '+del+' 条），选择已保留可重试');return}
audSave([]);alert('已删除 '+del+' 条审计日志');location.reload()}
async function audDelOne(id){if(!confirm('删除该条审计日志？'))return;try{
const r=await fetch('/api/audit/bulk_delete',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({log_ids:[id]})});
const j=await r.json();if(j.error)throw new Error(j.error);
let s=audLoad().filter(x=>x!==String(id));audSave(s);location.reload()
}catch(e){alert('删除失败：'+e.message)}}
async function audDelAll(){try{
const r=await fetch('/api/audit/ids'+location.search);
const j=await r.json();if(j.error)throw new Error(j.error);
if(!j.total){alert('当前筛选下没有日志');return}
if(!confirm('删除当前筛选下全部 '+j.total+' 条审计日志？不可恢复。'))return;
const p=new URLSearchParams(location.search);
const r2=await fetch('/api/audit/bulk_delete',{method:'POST',
headers:{'Content-Type':'application/json'},body:JSON.stringify({all:true,
days:p.get('days')||'7',cat:p.get('cat')||'',kw:p.get('kw')||''})});
const j2=await r2.json();if(j2.error)throw new Error(j2.error);
audSave([]);alert('已删除 '+j2.deleted+' 条审计日志');location.reload()
}catch(e){alert('全部删除失败：'+e.message)}}
audSelUI();
</script>"""
        body = (f"<div class='card'><h2>审计日志（"
                + ("全部时间" if days == 0 else f"最近 {days} 天")
                + f"，共 {total} 条，<span class='err'>红色=敏感操作</span>）</h2>"
                + flt + bar + "<table>"
                "<tr><th><input type='checkbox' onchange='audSelPage(this)' "
                "title='全选本页'></th><th>时间</th><th>分类</th><th>动作</th>"
                "<th>对象</th><th>详情</th><th>run</th><th>操作</th></tr>")
        for a in rows:
            act = a["action"] or ""
            is_sens = a["category"] == "auth" or any(k in act for k in sensitive)
            cls = " style='color:#f87171'" if is_sens else ""
            body += (f"<tr{cls}><td><input type='checkbox' class='sel' "
                     f"value='{a['log_id']}' onchange='audTrack(this)' "
                     f"title='勾选以批量删除（跨页累计）'></td>"
                     f"<td>{a['ts']}</td><td>{a['category']}</td><td>{act}</td>"
                     f"<td>{a['target']}</td><td>{(a['detail'] or '')[:120]}</td>"
                     f"<td>{a['run_id'] or '-'}</td>"
                     f"<td><button class='gray' style='font-size:11px;padding:1px 6px' "
                     f"onclick='audDelOne({a['log_id']})'>删</button></td></tr>")
        body += "</table>"
        body += _pager("/audit", {"days": days, "cat": cat, "kw": kw}, total, per, page_n)
        return page(body + js + "</div>")

    @app.get("/api/audit/ids")
    def audit_bulk_ids_api(days: str = "7", cat: str = "", kw: str = ""):
        """审计日志「全部勾选（跨页）」：当前筛选下全部 log_id（原始值，
        与页面 checkbox value 一致）。上限 5000。"""
        where, args = _audit_where(days, cat, kw)
        rows = db.q(f"SELECT log_id FROM audit_logs WHERE {where} "
                    "ORDER BY log_id DESC LIMIT 5000", *args)
        total = db.one(f"SELECT COUNT(*) c FROM audit_logs WHERE {where}", *args)["c"]
        # str 化与页面 checkbox value 类型一致（localStorage 选择集去重依赖）
        return {"total": total, "log_ids": [str(r["log_id"]) for r in rows]}

    @app.post("/api/audit/bulk_delete")
    async def audit_bulk_delete_api(request: Request):
        """审计日志批量删除：{log_ids} 按主键删（含单条删除）；{all: true,
        days/cat/kw} 按当前筛选整删（单条 SQL，无上限）。删除动作本身
        在删除完成后落审计（新记录保留删除痕迹）。"""
        try:
            data = await request.json()
        except Exception:
            return {"error": "请求体不是合法 JSON"}
        if data.get("all"):
            where, args = _audit_where(data.get("days", 7), data.get("cat", ""),
                                       data.get("kw", ""))
            deleted = db.conn.execute(
                f"DELETE FROM audit_logs WHERE {where}", args).rowcount
            db.conn.commit()
            db.audit("ui", "audit_bulk_delete", "all",
                     f"deleted={deleted} days={data.get('days', 7)} "
                     f"cat={data.get('cat', '')} kw={data.get('kw', '')}")
            return {"deleted": deleted}
        log_ids = sorted({_int(x, 0) for x in (data.get("log_ids") or [])
                          if _int(x, 0) > 0})[:500]
        if not log_ids:
            return {"error": "未提供要删除的 log_ids"}
        ph = ",".join("?" for _ in log_ids)
        deleted = db.conn.execute(
            f"DELETE FROM audit_logs WHERE log_id IN ({ph})", log_ids).rowcount
        db.conn.commit()
        db.audit("ui", "audit_bulk_delete", "selected", f"deleted={deleted}")
        return {"deleted": deleted}

    @app.get("/storage", response_class=HTMLResponse)
    def storage_page():
        from . import storage as st
        ws = app_ctx.cfg.workspace
        sizes = st.scan(ws)
        quota_gb = int(app_ctx.cfg.agent.get("storage", {}).get("quota_gb", 5))
        used_gb = sizes["total"] / 1024 ** 3
        pct = min(100, used_gb / quota_gb * 100)
        rows = "".join(f"<tr><td>{k}</td><td>{v/1024/1024:.2f} MB</td></tr>"
                       for k, v in sizes.items() if k != "total")
        counts = {t: db.one(f"SELECT COUNT(*) c FROM {t}")["c"]
                  for t in ("runs", "reports_meta", "evidence", "audit_logs", "messages")}
        body = f"""<script>async function sact(op){{if(!confirm('执行 '+op+' ？'))return;
const r=await fetch('/api/storage/'+op,{{method:'POST'}});const j=await r.json();alert(JSON.stringify(j));location.reload()}}</script>
<div class="card"><h2>存储概览</h2>
<table><tr><td>工作区路径</td><td>{ws}</td></tr>
<tr><td>总占用 / 配额</td><td>{used_gb:.2f} GB / {quota_gb} GB（{pct:.1f}%）</td></tr></table>
<table><tr><th>目录</th><th>大小</th></tr>{rows}</table>
<p>记录数：runs={counts['runs']} reports={counts['reports_meta']} evidence={counts['evidence']} audit={counts['audit_logs']} messages={counts['messages']}</p></div>
<div class="card"><h2>存储管理</h2>
<p><button onclick="sact('cleanup_expired')">清理超期数据</button>
<button onclick="sact('cleanup_analysis')">清理分析记录</button>
<button onclick="sact('archive')">归档 6-12 个月数据</button>
<button onclick="sact('purge_year')">清空 1 年以上数据</button>
<button onclick="sact('enforce_quota')">超容量清理</button></p>
<p style="color:#9fb3c0;font-size:12px">保留策略：报告 90 天 / 证据 30 天 / 审计 180 天 / 分析记录与报警消息 3 天；6-12 个月压缩归档；&gt;1 年清空。可在 agent.yaml storage 段调整。</p></div>"""
        return page(body)

    @app.post("/api/storage/{op}")
    def storage_op(op: str):
        from . import storage as st
        ws = app_ctx.cfg.workspace
        if op == "cleanup_expired":
            return st.cleanup_expired(db, ws, app_ctx.cfg)
        if op == "cleanup_analysis":
            days = int(app_ctx.cfg.agent.get("storage", {}).get("analysis_days", 3))
            return {"deleted": st.cleanup_analysis(db, days)}
        if op == "archive":
            return {"archived": len(st.archive_old(db, ws))}
        if op == "purge_year":
            return st.purge_year(db, ws)
        if op == "enforce_quota":
            return {"cleaned": st.enforce_quota(db, ws, app_ctx.cfg)}
        return {"error": "未知操作"}

    @app.get("/api/open")
    def api_open(path: str = "/"):
        """供悬浮窗/菜单栏调用：在系统默认浏览器打开管理页。
        不走 pywebview api，避免 WKWebView 把小窗自身导航成目标页。"""
        import webbrowser
        safe = path if path.startswith("/") else "/" + path
        webbrowser.open(f"http://127.0.0.1:{app_ctx.cfg.web.get('port', 8765)}{safe}")
        return {"ok": True}

    @app.get("/api/state")
    def api_state():
        has_running = db.one("SELECT 1 FROM runs WHERE status='running' LIMIT 1") is not None
        pending = app_ctx.notifier.pending()
        last = db.one("SELECT source, status, started_at FROM runs WHERE "
                      "(trigger_type IS NULL OR trigger_type != 'simulate')"
                      " ORDER BY started_at DESC LIMIT 1")
        if has_running:
            status = "working"
        elif pending:
            status = "attention"
        elif last and last["status"] in ("failed", "engine_unavailable"):
            status = "error"
        else:
            status = db.get_state("agent_status", "idle")
        return {
            "status": status,
            "pending": pending,
            "toast": db.get_state("pet_toast", ""),
            "toast_ts": db.get_state("pet_toast_ts", ""),
            "last_report": db.get_state("last_report", ""),
            "ding_conn": db.get_state("dingtalk_conn", "unknown"),
            "dws_auth": db.get_state("dws_auth", ""),
            "dws_last_poll": db.get_state("dws_last_poll", ""),
            "dws_last_hit": db.get_state("dws_last_hit", ""),
            "writes_disabled": bool(app_ctx.cfg.agent.get("writes_disabled", False)),
            "paused": db.get_state("tasks_paused") == "1",
            "today_alerts": db.one("SELECT COUNT(*) c FROM alerts WHERE date(created_at)=date('now','localtime')")["c"],
            "last_run": (f"{last['source']} {last['status']} {last['started_at'][:16]}"
                         if last else ""),
        }

    @app.get("/assets/{path:path}")
    def asset(path: str):
        fp = os.path.normpath(os.path.join(app_ctx.cfg.workspace, "assets", path))
        base = os.path.normpath(os.path.join(app_ctx.cfg.workspace, "assets"))
        if not fp.startswith(base) or not os.path.exists(fp):
            return HTMLResponse("not found", status_code=404)
        return FileResponse(fp)

    @app.post("/api/simulate")
    async def simulate(request: Request):
        data = await request.json()
        import uuid
        msg = {"msg_id": data.get("msg_id") or f"sim-{uuid.uuid4().hex[:8]}",
               "group": data["group"], "sender": data.get("sender", "tester"),
               "text": data["text"], "at_me": data.get("at_me", False),
               "no_aggregate": True}
        result = await app_ctx.pipeline.process(msg)
        if result.get("run_id") and msg["msg_id"].startswith("sim-"):
            db.update("runs", "run_id", result["run_id"], trigger_type="simulate")
        return result

    return app
