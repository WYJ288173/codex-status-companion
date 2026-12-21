import asyncio
import base64
import hashlib
import hmac
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from .db import now

CST = timezone(timedelta(hours=8))

VALID_MODES = ("alert", "at_me", "both")

# 私聊机器人发送者默认名单：报警助手等官方 bot 的播报私聊不采集不处理
# （私聊仅处理真人消息）；dingtalk.private_bot_senders 可追加扩展
DEFAULT_PRIVATE_BOT_SENDERS = ("报警助手",)


def private_bot_senders(cfg):
    """私聊机器人发送者名单（默认 + dingtalk.private_bot_senders 扩展）。"""
    names = list(DEFAULT_PRIVATE_BOT_SENDERS)
    for n in (cfg.dingtalk.get("private_bot_senders") or []):
        n = str(n).strip()
        if n and n not in names:
            names.append(n)
    return names


def collect_of(groups_cfg, group_name):
    """D1 统一采集判定（设计 §2.1）：groups.yaml 为采集唯一事实源。
    返回 alert / at_me / both / off——未配置、停用或非法 mode 一律 off。"""
    for g in groups_cfg or []:
        if g.get("name") == group_name and g.get("enabled", True):
            return g.get("mode") if g.get("mode") in VALID_MODES else "off"
    return "off"


def _iso(dt):
    return dt.astimezone(CST).isoformat(timespec="seconds")


def _fmt_list_time(dt):
    return dt.astimezone(CST).strftime("%Y-%m-%d %H:%M:%S")


class MockDingTalk:
    """mock 模式：不连真实钉钉；回复写入审计与 conn_state 供管理页面展示。"""

    def __init__(self, cfg, db):
        self.cfg = cfg
        self.db = db

    async def start(self):
        self.db.set_state("dingtalk_conn", "mock")
        self.db.audit("dingtalk", "conn_started", "", "mock mode")

    def reply(self, group, markdown):
        self.db.audit("dingtalk", "reply_sent", group, markdown[:300])
        self.db.set_state("last_reply", f"{group}: {markdown[:120]}")
        return True

    def reply_private(self, user_id, markdown):
        self.db.audit("dingtalk", "reply_sent_private", f"private:{user_id}", markdown[:300])
        self.db.set_state("last_reply", f"私聊:{user_id}: {markdown[:120]}")
        return True


def _is_single_chat(conv):
    """list-all 会话是否一对一单聊。singleChat 缺失/非真值一律按群聊处理
    （用户要求：未配置采集的钉群不允许落地，宁可漏采不可误采）。"""
    v = conv.get("singleChat")
    if isinstance(v, bool):
        return v
    if isinstance(v, str):
        return v.strip().lower() == "true"
    return False


class DwsDingTalk:
    """dws CLI 模式：receive=stream 走钉钉个人事件 Stream 长连接实时采集
    （ESA 不拦此通道）；receive=poll 保留 list-mentions/list 轮询兼容回退。
    发送统一走 dws chat message send / webhook。"""

    def __init__(self, cfg, db, on_message):
        self.cfg = cfg
        self.db = db
        self.on_message = on_message
        self.auth_watch = None  # main.run() 注入 DwsAuthWatch；鉴权类失败自动拉起登录
        dt_cfg = cfg.dingtalk
        self.poll_seconds = int(dt_cfg.get("poll_seconds", 20))
        self.backfill_hours = int(dt_cfg.get("backfill_hours", 1))
        self.send_channel = dt_cfg.get("send", "dws")
        self.groups = {g.get("name"): g for g in cfg.groups}
        # receive=stream：钉钉个人事件 Stream 长连接采集（ESA 不拦此通道，
        # launchd 守护可用）；dws CLI 仅保留发送职责
        self.receive = str(dt_cfg.get("receive", "poll"))
        self.groups_by_id = {g.get("id"): g.get("name") for g in cfg.groups
                             if g.get("id") and g.get("enabled", True)}
        # Stream 至少一次投递：分析中消息约 13 分钟后才落库，库查重有空窗，
        # 进程内 seen 集合兜底防重投二次触发分析/回复
        self._seen_ids = {}

    async def start(self):
        if self.receive == "stream":
            return await self._stream_run()
        return await self._poll_run()

    # ---------- Stream 流式采集 ----------

    async def _stream_run(self):
        """每个启用报警群一个 user_im_message_receive_group 订阅 + 一个
        user_im_message_receive_at（@我）订阅，事件实时走现有 pipeline。"""
        subs = [(g["id"], g["name"]) for g in self.cfg.groups
                if g.get("id") and g.get("enabled", True)
                and g.get("mode") in ("alert", "both")]
        self.db.set_state("dingtalk_conn", "stream_starting")
        self.db.audit("dingtalk", "conn_started", "",
                      f"stream mode: {len(subs)} groups + @me")
        await asyncio.gather(
            *[self._stream_consumer(cid, name) for cid, name in subs],
            self._stream_consumer(None, "@me"))

    async def _stream_consumer(self, cid, gname):
        """单个订阅常驻消费：NDJSON 逐行解析，异常退出按退避重启。"""
        if cid:
            argv = ["dws", "event", "consume", "user_im_message_receive_group",
                    "--group", cid, "--flatten", "-f", "ndjson"]
        else:
            argv = ["dws", "event", "consume", "user_im_message_receive_at",
                    "--flatten", "-f", "ndjson"]
        backoff = 10
        while True:
            started = time.time()
            try:
                proc = await asyncio.create_subprocess_exec(
                    *argv, stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE)
                self.db.audit("dingtalk", "stream_consumer_started",
                              gname, f"pid={proc.pid}")
                await self._pump_stream(proc, cid, gname)
            except Exception as e:
                self.db.audit("dingtalk", "stream_consumer_error",
                              gname, str(e)[:200])
            if time.time() - started > 300:
                backoff = 10
            self.db.set_state("dingtalk_conn", "stream_restarting")
            self.db.audit("dingtalk", "stream_consumer_restart",
                          gname, f"backoff={backoff}s")
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 300)

    async def _pump_stream(self, proc, cid, gname):
        async def drain_err():
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    return
                s = raw.decode(errors="replace").strip()
                if "ready" in s:
                    self.db.set_state("dingtalk_conn", "dws_stream")
                if self.auth_watch is not None:
                    try:
                        self.auth_watch.on_poll_error(s)
                    except Exception:
                        pass

        err_task = asyncio.create_task(drain_err())
        try:
            while True:
                raw = await proc.stdout.readline()
                if not raw:
                    await proc.wait()
                    return
                s = raw.decode(errors="replace").strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s)
                except Exception:
                    continue
                if str(ev.get("type", "")).startswith("user_im_"):
                    await self._dispatch_event(ev, cid, gname)
        finally:
            err_task.cancel()
            if proc.returncode is None:
                try:
                    proc.terminate()
                except Exception:
                    pass

    async def _dispatch_event(self, ev, cid, gname):
        """Stream 事件 → pipeline 消息（字段口径与轮询路径对齐）。
        @我事件若来自已订阅群事件的群，跳过等群事件按报警口径投递。"""
        mid = ev.get("message_id") or ""
        if not mid or mid in self._seen_ids or self.db.one(
                "SELECT 1 FROM messages WHERE msg_id=?", mid):
            return
        self._seen_ids[mid] = True
        while len(self._seen_ids) > 20000:
            del self._seen_ids[next(iter(self._seen_ids))]
        conv = ev.get("conversation_id") or cid or ""
        at_me = ev.get("type") == "user_im_message_receive_at"
        g = self.groups.get(self.groups_by_id.get(conv) or "")
        if at_me and g and g.get("enabled", True) and g.get("mode") in ("alert", "both"):
            return
        group = (self.groups_by_id.get(conv)
                 or ev.get("conversation_title") or ev.get("title")
                 or (gname if cid else "") or f"cid:{conv[:12]}")
        if not at_me and collect_of(self.cfg.groups, group) == "off":
            return
        msg = {"msg_id": mid, "group": group,
               "sender": ev.get("sender") or "unknown",
               "text": ev.get("content") or "",
               "msg_time": ev.get("create_time") or "",
               "at_me": at_me}
        await self.on_message(msg)

    # ---------- 轮询采集（receive=poll 兼容回退） ----------

    async def _poll_run(self):
        self.db.set_state("dingtalk_conn", "dws_polling")
        self.db.audit("dingtalk", "conn_started", "", "dws polling mode")
        last = self.db.get_state("dws_last_poll")
        err_since = None
        down_alert_at = None
        was_down = False
        while True:
            ok = False
            err_text = ""
            # 失败快速重试：瞬时网络错误 10s 退避重试，避免干等下一轮扩大采集空窗
            for attempt in range(3):
                try:
                    await self.poll_once(last)
                    # dws 接口吐消息延迟可达 15 分钟以上：游标回退 30 分钟安全余量，
                    # 避免迟到的消息因 createTime 早于游标被永久漏采；
                    # msg_id 去重保证重叠窗口不会重复处理
                    last = (datetime.now(CST) - timedelta(minutes=30)).isoformat(timespec="seconds")
                    self.db.set_state("dws_last_poll", last)
                    self.db.set_state("dingtalk_conn", "dws_polling")
                    ok = True
                    break
                except Exception as e:
                    self.db.set_state("dingtalk_conn", "dws_error")
                    err_text = str(e)[:200]
                    if self.auth_watch is not None:
                        try:
                            self.auth_watch.on_poll_error(str(e))
                        except Exception as ae:
                            self.db.audit("dingtalk", "auth_watch_error", "", str(ae)[:200])
                    if attempt < 2:
                        await asyncio.sleep(10)
            now_dt = datetime.now(CST)
            # 审计口径（V32）：采集故障只记状态转换——进入失败 1 条、恢复 1 条（含中断时长），
            # 重试与持续失败不逐条写审计；中断时长由 err_since→poll_recovered 完整还原
            if not ok and not was_down:
                self.db.audit("dingtalk", "poll_failed", "", err_text)
            if ok and was_down and err_since is not None:
                mins = int((now_dt - err_since).total_seconds() // 60)
                self.db.audit("dingtalk", "poll_recovered", "", f"中断 {mins} 分钟后恢复")
            if ok:
                err_since = None
                down_alert_at = None
                was_down = False
            else:
                if err_since is None:
                    err_since = now_dt
                # 断采提醒：持续失败超 5 分钟显式提醒，之后每 10 分钟提醒一次
                if (now_dt - err_since) >= timedelta(minutes=5) and (
                        down_alert_at is None
                        or (now_dt - down_alert_at) >= timedelta(minutes=10)):
                    mins = int((now_dt - err_since).total_seconds() // 60)
                    self.db.set_state("dingtalk_conn", "dws_down")
                    self.db.set_state("pet_toast", f"⚠ 钉钉采集中断已 {mins} 分钟，请检查网络/dws")
                    self.db.set_state("pet_toast_ts", now())
                    down_alert_at = now_dt
                was_down = True
            await asyncio.sleep(self.poll_seconds)

    async def _dws(self, argv):
        proc = await asyncio.create_subprocess_exec(
            "dws", *argv, "--format", "json",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=60)
        if proc.returncode != 0:
            raise RuntimeError(f"dws {argv[1:3]} rc={proc.returncode}: {err.decode()[:200]}")
        return json.loads(out.decode() or "{}")

    async def poll_once(self, last_iso):
        end = datetime.now(CST)
        start = (datetime.fromisoformat(last_iso) if last_iso
                 else end - timedelta(hours=self.backfill_hours))
        hits = 0
        data = await self._dws(["chat", "message", "list-mentions",
                                "--start", _iso(start), "--end", _iso(end),
                                "--limit", "50"])
        for conv in (data.get("result", {}).get("conversationMessagesList") or []):
            title = conv.get("title") or "unknown"
            # D1 采集归一：未配置采集（含停用/非法 mode）的群 @我 不落地不进分析，
            # 拒因 not_configured 与「配置了但读授权收紧」的 unauthorized 区分
            if collect_of(self.cfg.groups, title) == "off":
                continue
            for m in conv.get("messages") or []:
                if await self._dispatch(title, m, at_me=True):
                    hits += 1
        for name, g in self.groups.items():
            if not g.get("id") or not g.get("enabled", True) or g.get("mode") not in ("alert", "both"):
                continue
            data = await self._dws(["chat", "message", "list", "--group", g["id"],
                                    "--time", _fmt_list_time(start),
                                    "--direction", "newer", "--limit", "50"])
            for m in (data.get("result", {}).get("messages") or
                      data.get("result", {}).get("conversationMessagesList", [{}])[0].get("messages") or []):
                if await self._dispatch(name, m, at_me=False):
                    hits += 1
        # 私聊采集默认开（PRD V5 #5 / Q3 决策）：仅采集 PRIVATE_WORK_KW 命中的工作相关
        # 私聊进分析，闲聊只记录不分析；可在 /private 收件箱一键关闭
        if self.cfg.dingtalk.get("private_collect", True):
            hits += await self._poll_private(start, end)
        if hits:
            self.db.set_state("dws_last_hit", f"{hits} @ {now()}")
        return hits

    async def _poll_private(self, start, end):
        """私聊采集（spike 已验证 dws list-all 可拉全量会话消息）：
        跳过已配置群聊会话、自己发送的消息与机器人播报（报警助手等 bot 的
        私聊不采集，仅处理真人消息），其余单聊消息按私聊分发；
        list-all 混入的未配置群聊会话（singleChat 非真值）按 D1 拒因
        not_configured 丢弃（不落地不进分析）。"""
        hits = 0
        try:
            data = await self._dws(["chat", "message", "list-all",
                                    "--start", _fmt_list_time(start),
                                    "--end", _fmt_list_time(end),
                                    "--limit", "50"])
        except Exception as e:
            # 审计口径（V32）：私聊采集失败按「连续失败只记首条」，
            # 成功取到数据即复位，避免逐轮刷屏
            if not getattr(self, "_priv_err_on", False):
                self.db.audit("dingtalk", "private_poll_failed", "", str(e)[:200])
                self._priv_err_on = True
            return 0
        self._priv_err_on = False
        group_conv_ids = {g.get("id") for g in self.groups.values() if g.get("id")}
        self_name = self.cfg.dingtalk.get("owner_name", "")
        whitelist = self.cfg.dingtalk.get("private_whitelist") or []
        blocklist = self.cfg.dingtalk.get("private_blocklist") or []
        bots = set(private_bot_senders(self.cfg))
        for conv in (data.get("result", {}).get("conversationMessagesList") or []):
            conv_id = conv.get("openConversationId") or conv.get("conversationId") or ""
            if conv_id and conv_id in group_conv_ids:
                continue  # 群聊由群轮询处理
            if not _is_single_chat(conv):
                continue
            for m in conv.get("messages") or []:
                sender = m.get("sender") or ""
                if self_name and sender == self_name:
                    continue  # 自己发的消息不采集
                # 机器人播报私聊（报警助手等）不采集：仅处理真人消息
                if sender in bots:
                    continue
                # D1 私聊联系人过滤（可选）：blocklist 精确排除，whitelist 存在时仅采白名单；
                # 静默跳过不落库——被过滤消息无 msg_id 去重锚点，审计会在重叠窗口重复刷屏
                if blocklist and sender in blocklist:
                    continue
                if whitelist and sender not in whitelist:
                    continue
                if not (m.get("senderOpenDingTalkId") or m.get("senderId")):
                    continue  # 无发送者 ID 无法作为回复目标
                msg = {"msg_id": m.get("openMessageId") or m.get("messageId") or "",
                       "group": f"私聊:{sender}", "sender": sender,
                       "text": m.get("content") or "",
                       "msg_time": m.get("createTime") or "",
                       "at_me": True, "conv_type": "private",
                       "conv_id": conv_id,
                       "reply_target": m.get("senderOpenDingTalkId") or m.get("senderId") or ""}
                if not msg["msg_id"] or self.db.one(
                        "SELECT 1 FROM messages WHERE msg_id=?", msg["msg_id"]):
                    continue
                if await self.on_message(msg):
                    hits += 1
        return hits

    async def _dispatch(self, group, m, at_me):
        msg = {"msg_id": m.get("openMessageId") or m.get("messageId") or "",
               "group": group,
               "sender": m.get("sender") or "unknown",
               "text": m.get("content") or "",
               "msg_time": m.get("createTime") or "",
               "at_me": at_me}
        if not msg["msg_id"] or self.db.one("SELECT 1 FROM messages WHERE msg_id=?", msg["msg_id"]):
            return False
        await self.on_message(msg)
        return True

    def _group_id(self, group):
        g = self.groups.get(group)
        return g.get("id") if g else None

    def reply(self, group, markdown):
        """同步发送，返回是否投递成功；失败/超时必留 reply_failed 审计。"""
        text = markdown[:4000]
        ok = False
        if self.send_channel == "dws":
            gid = self._group_id(group)
            if not gid:
                self.db.audit("dingtalk", "reply_skipped", group, "no conversationId configured")
                self.db.set_state("last_reply", f"{group}: {text[:120]}")
                return False
            import subprocess
            err = ""
            for attempt in (1, 2):
                try:
                    r = subprocess.run(["dws", "chat", "message", "send", "--group", gid,
                                        "--title", "LocalAgent", "--content", text, "-y"],
                                       capture_output=True, timeout=30)
                    if r.returncode == 0:
                        ok = True
                        err = (r.stdout or b"").decode()[:200]
                        break
                    err = f"rc={r.returncode}: " + (r.stderr or r.stdout or b"").decode()[:160]
                except subprocess.TimeoutExpired:
                    err = "dws send 超时(30s)"
                    break
                except Exception as e:
                    err = f"dws send 异常: {e}"[:200]
                    break
            self.db.audit("dingtalk", "reply_sent" if ok else "reply_failed", group, err)
        else:
            ok = self._reply_webhook(group, text)
        self.db.set_state("last_reply", f"{group}: {text[:120]}")
        return ok

    def reply_private(self, user_id, markdown):
        """私聊发送（spike 已验证 dws chat message send --user 可用）。失败/超时必留审计。"""
        import subprocess
        text = markdown[:4000]
        if not user_id:
            self.db.audit("dingtalk", "reply_skipped", "private", "no reply_target userId")
            return False
        if self.send_channel != "dws":
            self.db.audit("dingtalk", "reply_skipped", "private", "webhook 不支持私聊")
            return False
        ok, err = False, ""
        for attempt in (1, 2):
            try:
                r = subprocess.run(["dws", "chat", "message", "send", "--user", user_id,
                                    "--title", "LocalAgent", "--content", text, "-y"],
                                   capture_output=True, timeout=30)
                if r.returncode == 0:
                    ok = True
                    err = (r.stdout or b"").decode()[:200]
                    break
                err = f"rc={r.returncode}: {(r.stderr or r.stdout or b'').decode()[:160]}"
            except subprocess.TimeoutExpired:
                err = "dws 私聊发送超时(30s)"
                break
            except Exception as e:
                err = f"dws 私聊发送异常: {e}"[:200]
                break
        self.db.audit("dingtalk", "reply_sent_private" if ok else "reply_failed",
                      f"private:{user_id}", err)
        self.db.set_state("last_reply", f"私聊:{user_id}: {text[:100]}")
        return ok

    def _reply_webhook(self, group, text):
        url = self.cfg.dingtalk.get("webhook_url", "")
        secret = self.cfg.dingtalk.get("webhook_secret", "")
        if not url:
            self.db.audit("dingtalk", "reply_skipped", group, "no webhook_url configured")
            return False
        if secret:
            ts = str(round(time.time() * 1000))
            sign = urllib.parse.quote_plus(base64.b64encode(hmac.new(
                secret.encode(), f"{ts}\n{secret}".encode(), hashlib.sha256).digest()))
            url += f"&timestamp={ts}&sign={sign}"
        body = json.dumps({"msgtype": "markdown",
                           "markdown": {"title": "LocalAgent", "text": text}}).encode()
        req = urllib.request.Request(url, data=body,
                                     headers={"Content-Type": "application/json"})
        for attempt in (1, 2):
            try:
                with urllib.request.urlopen(req, timeout=15) as resp:
                    self.db.audit("dingtalk", "reply_sent", group, resp.read().decode()[:200])
                return True
            except Exception as e:
                if attempt == 2:
                    self.db.audit("dingtalk", "reply_failed", group, str(e)[:200])
        return False


def build(cfg, db, on_message=None):
    if cfg.mock or cfg.dingtalk.get("mode", "dws") == "mock":
        return MockDingTalk(cfg, db)
    return DwsDingTalk(cfg, db, on_message)
