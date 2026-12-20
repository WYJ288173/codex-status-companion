"""Skill 任务调用器（PRD V5 #2 / 技术方案 V2 §2.2.3，模式 B 显式任务调用）。

统一 skill 任务入口：注册表校验（防幻觉 skill 名）→ 风险策略 →
write 类先落 auth_exec pending_confirm（授权前不发起引擎调用）→
授权后以独立引擎档案（qodercli-task / qodercli-task-write）执行 →
解析输出契约 JSON → skill_invocations 观测 + dev_requests 回写闭环。

引擎档案与风险隔离（技术方案 §2.2.2）：分析链路继续用 qodercli 档案；
skill 任务用独立档案，read 走非交互 default 档（写工具自动拒绝，等价只读沙箱），
write 走 auto 档且仅授权后可用。task 档案不做引擎链降级（codex 默认禁用），
失败显式报错、草稿可重试。
"""
import hashlib
import json
import threading

from .db import now

READ_PROFILE = "qodercli-task"
WRITE_PROFILE = "qodercli-task-write"

CONTRACT_SPEC = """{
  "status": "success | failed | pending_user | timeout",
  "skill": "<skill 名>",
  "summary": "一句话结果（建了什么/产出什么）",
  "artifacts": [{"type": "link", "name": "产物名", "ref": "https://… 或文件路径"}],
  "next_hint": "建议下一步 skill（仅建议，不自动执行）",
  "error": "失败原因（成功时留空）"
}"""


def extract_contract(raw):
    """从引擎输出提取输出契约 JSON（status+skill 双键识别，区别于分析结论 JSON）。"""
    import json as _json
    dec = _json.JSONDecoder()
    best = None
    for i, ch in enumerate(raw):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(raw[i:])
        except Exception:
            continue
        if isinstance(obj, dict) and "status" in obj and "skill" in obj:
            best = obj
    return best


def compose_task_prompt(skill_name, description, instruction, ctx_md):
    return f"""使用 skill `{skill_name}` 完成以下任务。

skill 说明：{description}

任务指令：
{instruction}

来源上下文（分析结论与证据，供任务使用，可引用但不得篡改）：
{ctx_md}

完成后严格只输出一个 JSON 对象（不要输出其他文字）：
{CONTRACT_SPEC}
要求：artifacts 的链接/路径必须真实可访问；失败时 status=failed 且 error 写明原因；
需要用户提供更多信息时 status=pending_user。"""


def _digest(prompt):
    return hashlib.sha256(prompt.encode("utf-8")).hexdigest()[:16]


def _mock_contract(skill, instruction, request_id):
    """mock 模式契约：模拟 Aone 需求创建成功，供状态机与页面链路测试。"""
    ref = f"https://project.aone.alibaba-inc.com/mock/{request_id}/requirement/4" + \
          str(abs(hash(request_id)) % 10000)
    return {"status": "success", "skill": skill,
            "summary": "mock：Aone 需求创建成功",
            "artifacts": [{"type": "link", "name": "Aone 需求", "ref": ref}],
            "next_hint": "", "error": ""}


def _record(db, **kw):
    db.insert("skill_invocations", ts=now(), **kw)


def aone_id_of(contract):
    """从契约 artifacts 链接提取 Aone 工作项编号（路径末段数字），取不到返回空。"""
    import re
    for a in contract.get("artifacts") or []:
        ref = (a or {}).get("ref") or ""
        m = re.search(r"/(\d{3,})(?:[/?#]|$)", ref)
        if m:
            return m.group(1)
    return ""


async def run_task(cfg, db, skill, instruction, ctx_md, request_id, run_id=None):
    """执行 skill 任务（调用方已保证授权：read 风险或 write 已 confirmed）。
    不抛异常：一切失败都收敛为契约 dict（status=failed/timeout）+ 观测行 + 审计。"""
    import asyncio
    from . import engine as eng
    from . import skillregistry as sreg
    started = now()
    policy = sreg.load_policy(cfg)
    risk, _reg = sreg.risk_of(skill, policy)
    profile = WRITE_PROFILE if risk == "write" else READ_PROFILE
    meta = sreg.scan()
    desc = next((s["description"] for s in meta if s["name"] == skill), "")
    prompt = compose_task_prompt(skill, desc, instruction, ctx_md)
    _record(db, run_id=run_id, request_id=request_id, skill=skill, mode="task",
            engine=profile, status="running", duration_ms=None,
            prompt_digest=_digest(prompt), result_summary=None,
            artifacts_json=None, error=None)
    if cfg.mock:
        await asyncio.sleep(0.1)
        contract = _mock_contract(skill, instruction, request_id)
    else:
        try:
            contract = await eng.run_profile(cfg, db, profile, prompt, run_id=run_id,
                                             extract=extract_contract)
        except Exception as e:
            contract = {"status": "failed", "skill": skill, "summary": "",
                        "artifacts": [], "next_hint": "", "error": str(e)[:300]}
    ok = contract.get("status") == "success"
    db.exec("UPDATE skill_invocations SET status=?, duration_ms=?, result_summary=?, "
            "artifacts_json=?, error=? WHERE id=(SELECT MAX(id) FROM skill_invocations "
            "WHERE request_id=? AND skill=?)",
            contract.get("status"), 0, (contract.get("summary") or "")[:200],
            json.dumps(contract.get("artifacts") or [], ensure_ascii=False),
            (contract.get("error") or "")[:300], request_id, skill)
    db.audit("skill", "task_" + ("success" if ok else contract.get("status", "failed")),
             skill, (contract.get("summary") or contract.get("error") or "")[:200], run_id)
    return contract


def submit_task(cfg, db, notifier, skill, instruction, ctx_md, request_id, run_id=None,
                extra=None, on_done=None):
    """模式 B 提交入口（同步判定，授权前零外部调用）：
    - 未注册 skill → 拒绝（防幻觉）
    - write → 落 auth_exec pending_confirm + critical 提醒，返回 pending_user
    - read → 后台线程直接执行，返回 submitted
    extra 合并进 auth_exec payload（模式 C 携带 dev_step 等）；on_done(contract)
    在 read 后台执行完成时回调（模式 C 套件步骤状态推进）。
    返回 {"status": "pending_user"|"submitted"|"denied", "detail": …}。"""
    from . import skillregistry as sreg
    names = {s["name"] for s in sreg.scan()}
    if skill not in names:
        db.audit("skill", "task_denied", skill, "skill 未在注册表中（防幻觉拒绝）", run_id)
        return {"status": "denied", "detail": f"skill {skill} 未注册，拒绝调用"}
    policy = sreg.load_policy(cfg)
    risk, _reg = sreg.risk_of(skill, policy)
    if risk == "write":
        if cfg.agent.get("writes_disabled", False):
            return {"status": "denied", "detail": "写操作紧急开关已开启，禁止触发"}
        payload = json.dumps({"step_type": "skill_task", "skill": skill,
                              "instruction": instruction, "ctx": ctx_md,
                              "request_id": request_id, "run_id": run_id,
                              **(extra or {})}, ensure_ascii=False)
        db.insert("auth_exec", entry_id=f"skill:{skill}", run_id=run_id,
                  action_type="skill_task", matched=1,
                  reject_reason="write 类 skill 授权前不执行，请在授权清单确认",
                  exec_result="pending_confirm", ts=now(), payload=payload)
        db.audit("skill", "task_pending_auth", skill, f"request={request_id}", run_id)
        if notifier is not None:
            notifier.critical(f"skill 任务待授权：{skill}（开发需求 {request_id}），"
                              f"请在授权清单确认执行")
        return {"status": "pending_user",
                "detail": "已生成待授权记录，请在「授权清单」页确认执行"}

    def _bg():
        import asyncio
        try:
            contract = asyncio.run(run_task(cfg, db, skill, instruction, ctx_md,
                                            request_id, run_id))
        except Exception as e:
            db.audit("skill", "task_bg_error", skill, str(e)[:200], run_id)
            contract = {"status": "failed", "skill": skill, "summary": "",
                        "artifacts": [], "next_hint": "", "error": str(e)[:300]}
        if on_done is not None:
            try:
                on_done(contract)
            except Exception as e:
                db.audit("skill", "task_callback_error", skill, str(e)[:200], run_id)

    threading.Thread(target=_bg, daemon=True).start()
    return {"status": "submitted", "detail": f"{skill} 为只读风险，已后台执行"}
