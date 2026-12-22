import asyncio
import subprocess
from datetime import datetime, timedelta

from .db import new_id, now


def _parse(ts):
    return datetime.fromisoformat(ts)


class Notifier:
    """提醒分级：toast（正常）/ 持久弹框（异常，关闭≠确认，30 分钟重弹）/ 合并列表。"""

    def __init__(self, cfg, db, ui=None):
        self.cfg = cfg
        self.db = db
        self.ui = ui  # 实现 toast(text) / modal(alerts:list)
        self.reopen_min = cfg.notify.get("reopen_minutes", 30)

    def _sys_notify(self, text):
        try:
            subprocess.run(["osascript", "-e", f'display notification "{text}" with title "LocalAgent"'],
                           capture_output=True, timeout=5)
        except Exception:
            pass

    def toast(self, text):
        self.db.audit("ui", "toast", "", text)
        if self.ui:
            self.ui.toast(text)
        else:
            self._sys_notify(text)

    def critical(self, text):
        """关键事件（鉴权过期需扫码等）：toast + macOS 系统通知双通道，确保用户看到。"""
        self.db.audit("ui", "critical_notice", "", text)
        if self.ui:
            self.ui.toast(text)
        self._sys_notify(text)

    def raise_alerts(self, run_id, group, anomalies):
        """一报警数据一报警行（V36）：一个 run = 一条去重后的报警数据，只产一行报警，
        严重级取批内最高、摘要串联全部异常；报警行与其 run 报告 1:1 对应。"""
        if not anomalies:
            return []
        rank = {"P1": 3, "P2": 2, "P3": 1}
        sev = max((a.get("severity", "P3") for a in anomalies),
                  key=lambda s: rank.get(s, 1))
        parts = list(dict.fromkeys(a.get("summary", "") for a in anomalies
                                   if a.get("summary")))
        summary = "；".join(parts) if parts else "未命名异常"
        detail = "\n".join(a.get("detail", "") for a in anomalies if a.get("detail"))
        alert_id = new_id("al")
        reopen = (datetime.now().astimezone() + timedelta(minutes=self.reopen_min)).isoformat(timespec="seconds")
        self.db.insert("alerts", alert_id=alert_id, run_id=run_id, source_group=group,
                       severity=sev, summary=summary, detail=detail, status="pending",
                       created_at=now(), acked_at=None, ignore_until=None, reopen_at=reopen)
        self.db.audit("ui", "modal_raised", group,
                      f"1 alert ({len(anomalies)} anomalies)", run_id)
        self._push_modal()
        return [{"alert_id": alert_id, "severity": sev, "summary": summary,
                 "source": group, "run_id": run_id}]

    def _push_modal(self):
        pending = self.pending()
        if not pending:
            return
        if self.ui:
            self.ui.modal(pending)
        else:
            self._sys_notify(f"发现 {len(pending)} 个待确认异常，请打开管理页面处理")

    def pending(self):
        from .correlate import alert_time_of
        rows = self.db.q("SELECT a.*, r.report_path AS report_path, r.source_text AS run_text "
                         "FROM alerts a "
                         "LEFT JOIN runs r ON a.run_id=r.run_id "
                         "WHERE a.status='pending' AND "
                         "(r.trigger_type IS NULL OR r.trigger_type != 'simulate') "
                         "ORDER BY a.severity, a.created_at")
        # 与报警中心一致：预警时间超过 2 小时的老告警不再提醒（dws 延迟回填产物）
        cutoff = (datetime.now().astimezone() - timedelta(hours=2)).strftime("%Y-%m-%d %H:%M:%S")
        out = []
        for r in rows:
            at = alert_time_of(r["run_text"] or "")
            if at and at + ":00" < cutoff:
                continue
            out.append(dict(r))
        return out

    def ack(self, alert_id):
        self.db.update("alerts", "alert_id", alert_id, status="acked", acked_at=now())
        self.db.audit("ui", "alert_acked", alert_id)
        self._push_modal()

    def ignore(self, alert_id, hours=None):
        hours = hours or self.cfg.notify.get("ignore_cooldown_hours", 4)
        until = (datetime.now().astimezone() + timedelta(hours=hours)).isoformat(timespec="seconds")
        self.db.update("alerts", "alert_id", alert_id, status="ignored", ignore_until=until)
        self.db.audit("ui", "alert_ignored", alert_id, f"cooldown {hours}h")
        self._push_modal()

    def ignore_all(self):
        """一次清除全部真实待确认报警，不受页面筛选、时间和分页限制。"""
        hours = self.cfg.notify.get("ignore_cooldown_hours", 4)
        until = (datetime.now().astimezone() + timedelta(hours=hours)).isoformat(timespec="seconds")
        count = self.db.exec(
            "UPDATE alerts SET status='ignored', ignore_until=?, reopen_at=NULL "
            "WHERE status='pending' AND NOT EXISTS "
            "(SELECT 1 FROM runs r WHERE r.run_id=alerts.run_id AND r.trigger_type='simulate')",
            until)
        self.db.audit("ui", "alerts_ignored_all", "", f"count={count}, cooldown {hours}h")
        return count

    async def reopen_loop(self):
        while True:
            await asyncio.sleep(20)
            n = datetime.now().astimezone().isoformat(timespec="seconds")
            rows = self.db.q("SELECT alert_id FROM alerts WHERE status='pending' AND reopen_at <= ?", n)
            if rows:
                for r in rows:
                    nxt = (datetime.now().astimezone() + timedelta(minutes=self.reopen_min)).isoformat(timespec="seconds")
                    self.db.update("alerts", "alert_id", r["alert_id"], reopen_at=nxt)
                self._push_modal()
