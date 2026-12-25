# LocalAgent 任务交接存档（2026-08-13）

## 项目要点
- 钉钉报警值班分析智能体：FastAPI 后台 http://127.0.0.1:8765 + launchd（com.huayang.localagent）
- 重启：`bash scripts/stop.sh && bash scripts/start.sh`（启动需 ~15s）
- workspace：`/Users/huayang/developer/localagent/workspace`，DB：`workspace/data/localagent.sqlite`
- 测试：`./.venv/bin/python tests/test_v1_closure.py ... test_v5_correlation.py acceptance.py`（当前 213 项全过）
- git main 最新：fcd8187（已推送 github）

## 已交付能力
1. 引擎可用性治理：model/model_fallback 降级链（qodercli→codex）、额度/限流判 EngineUnavailable
   （run 状态 engine_unavailable，不算分析失败、不产假报警）、引擎探针、一键重跑。
2. reanalyze/rerun 后台化：prepare/execute 拆分 + BackgroundTasks，客户端断开不中断分析。
3. codex 降级卡 stdin 修复：所有引擎子进程 stdin=DEVNULL。
4. 归因体系（engine.py PROMPT_TEMPLATE）：
   - conclusion 必须以【外部域问题】/【域内问题】开头；
   - 域边界 = 外部域 → 改签底座(change-flight-tp)；底座/flycp/atr 均属改签域，域内交互不是归因边界；
   - 必须先取证外部返回原文（成功/失败）再结合本地代码归因；
   - 外部失败区分「不应返回失败」vs「数据缺失」；外部成功区分域内「兼容性缺陷」vs「逻辑漏洞」vs 外部数据缺失；
   - 取证缺口写【归因待定】，禁止臆断。
5. 建议动作规范：≤40字；notify_external 说清问题性质、不替外部域决策；
   tech_requirement 说清缺陷类型 + 类/模块级修复方向。
6. 一键创建 Aone 需求（aone.py）：报告页 tech_requirement 建议按钮 → 草稿确认（标题=归因摘要，
   描述=结论+证据+修复方向，项目可编辑）→ 引擎调 aone-requirement-create skill → 回写链接
   （报告侧车/报警记录/审计），幂等防重复。
7. 同类报警归类（correlate.py）：10 分钟窗口关键词家族归组（验价/询价/验座等）；
   单订单=单用户不升级；多订单=批量信号，引擎须查 sunfire 趋势 + 近 30 分钟发布/变更；
   批量至少 P2（兜底升级+审计）；报警中心聚合卡片（多订单标红）。

## 回归基准
- run-678f0085fb66：验价报警归因正确样例（外部域 no fare + iacs jar 伴生缺陷）。
- run-a106cb45cded：一键创建 Aone 需求可用的 tech_requirement 样例。

## 遗留问题
- skill config "2 warnings" 根因未定位（flyeye-log-query 已注册可用，不影响功能）。
- LocalAgent 引擎侧 memory skill 认证未配置（P1 记忆检索跳过）：需配置 user-memory authTicket。

## 关键文件
- localagent/engine.py（提示词+引擎链）、pipeline.py（路由/关联/重分析）、correlate.py（归类）、
  aone.py（需求创建）、webapp.py（后台页）、reports.py/render.py（报告）、notify.py（通知）

---

# 交接存档追加（2026-08-14）

## 当日已交付（测试 249 项全过，服务已重启生效）
1. /alerts 重构：默认窗口近 2 小时（range=2h/today/yesterday/3d）、统一搜索条（时间/群/级别/关键词/匹配规则）、
   待回复操作内联进消息卡片（run_id 关联+兜底卡片）、4 张历史状态表折叠、监听范围卡移入 /groups。
2. 采集过滤：审计播报 owner≠华扬 不采集（matched_rule=broadcast_not_my_owner）；
   监控报警支持 owner 标记命中（@华扬/华扬(主班)/owner=华扬，auth_list.yaml rule1 compound_or）；
   抑制标题报警（[YYYY-MM-DD HH:MM] 开头，/ 和 - 分隔均兼容）纳入采集；owner_name 配置在 agent.yaml dingtalk 段。
3. 批量失败风险分级（correlate.py）：窗口扩 30 分钟；high（近10分钟≥5单 或 跨度>10分钟且近10分钟持续有新单）→P1；
   medium（3-4单）→P2；low（≤2单无持续）→不升级。
4. engine.py 提示词先验：
   - 供销 NPE 实锤链路（ServiceProxy.java:2422 裸 return → CreatePnrAdapterServiceImpl:104 拆箱 NPE → :150 吞码 C-1-4004）；
     无堆栈帧禁止推测抛出点；
   - 生单超时轮询机制：超时后上游轮询是设计机制，禁止「超时诱发重试」归因；
   - 终态判定先验：禁止以报警停止作为「已恢复」依据，订单终态必须实证；
   - flyeye 取证 bizGroup 必须显式传 reverse/all。
5. 深入分析报告：workspace/reports/2026-08-14/run-6242377411dd-deepdive.md
   （订单 10061676337629 占座失败：4 次改签申请全部 closeType=13 关闭；超时兜底「提交中」比外部失败早 36ms 透出、
   用户重试命中已关闭单抛 TradeBizException 的透出缺陷）。

## 【未完事项·新会话执行】
1. ~~订单 10061676337629 终态核验~~（已完成·2026-08-14）：
   - flight-order-data-query skill → flight_datafactory queryOrder（errorCode=200，分类 ORDER）；
   - 实证：4 张改签单（810544577629/825993860629/826007735629/817073405629）trp 全部 CLOSE，
     无第 5 张改签单；主订单交易成功[70]、出票销采单已完成、航班仍为原 9C8546 NGB-CGQ 08-15
     → 订单未改签成功，结论②已升级为实证表述；
   - deepdive 报告【未验证】段落、结论②、审计摘要均已更新。
   - 注：qodercli 会话未注册该 MCP，走 mcp-remote stdio 桥接（token 已缓存于 ~/.mcp-auth），
     复用脚本 workspace/tmp/mcp_query_order.py。
2. 可选后续处置结果：
   - ~~超时兜底透出缺陷（P-1008-99-003 竞态）是否提 Aone 技术需求~~（已确认·2026-08-14：owner 认定
     P-1008-99-003 文案与超时兜底为设计机制、非缺陷，不提需求；deepdive 结论③已改判「设计机制·非缺陷」、
     建议动作2已撤回；engine.py 生单超时先验已收紧「不得登记缺陷/建议修复」，服务重启后生效）；
   - 报警中心遗留 7 条 P3 待确认（用户操作项，非 agent 待办）。

## 备注（2026-08-14 更新）
- 测试基线更新为 249 项（v1:79/v2:60/v3:40/v4:19/v5:30/acceptance:21）。
- 改 prompt/匹配规则后必须重启服务才生效（scripts/stop.sh && scripts/start.sh）。
- git 状态：当日改动未提交未推送（用户未指示）。

---

# 交接存档追加（2026-08-17）

## 当日已交付（测试 278 项全过，服务已重启生效）
1. 【bug 修复】/alerts 发送回复假死：根因=共享 sqlite 连接并发 IndexError（实证 2 次）+ dws 发送
   TimeoutExpired 未捕获 → 500 HTML → 前端 r.json() 静默抛异常（35 条 pending 从未发出过一条）。
   修复：db.py RLock 串行化全部读写；dingtalk.reply 30s 超时捕获/返回 bool/失败必留审计；
   pipeline.send_reply 按结果如实流转（失败保持 pending 可重试）；webapp 端点 try/except 永返 JSON；
   前端 jfetch 统一 r.ok+try/catch 错误提示。
2. 【功能】报警类型自动回复白名单落地：_group_auto_reply 仅认 auto_reply_types（废除 auto_reply=true
   一刀切直通，unclassified 永不自动）；自动发送失败转人工卡（reply_auto_failed 审计）；
   /groups 页 checkbox 类型编辑器（替换 prompt 输入）；待回复卡片带 alert_type 徽标；
   groups.yaml 初始白名单=改签底座质量监控群×[验价,验座]（用户批准）。
3. 真机验证 G3：POST /api/auth_exec/171/send_reply → 1.4s 返回成功，auth_exec=replied，
   audit reply_sent_manual+reply_sent（dws openTaskId），消息已到「改签底座质量监控」群。
4. 新增 tests/test_v6_reply_gate.py（25 项：DB 8 线程并发压测、dws 超时/rc 失败/无 gid 路径、
   白名单门控矩阵、自动失败转人工、前端错误处理源码断言）；v1 同步更新到新语义（+4 项）。

## 备注（2026-08-17 更新）
- 测试基线更新为 278 项（v1:83/v2:60/v3:40/v4:19/v5:30/v6:25/acceptance:21）。
- G4 自动回复端到端（真实验价/验座报警进来→自动发群）待下一条真实报警自然验证；单测已覆盖门控。
- git 状态：改动未提交未推送（用户未指示）。

# 交接存档追加（2026-08-18 ~ 08-19）

## 已交付（测试 406 项全过，服务已重启生效，全部已提交推送至 origin/main）

### 08-18：回复可读性与关联准确性
1. 【/alerts 页面】消息卡片报告链接后内联「回复到钉群/丢弃」按钮，移除误导性独立待回复块；
   待确认/历史表时间拆「预警时间/采集时间」两列；状态列中文化（pending→待确认 等）。
2. 【V7 回复身份】回复卡片头部固定带：规则名（parse_sunfire_alert 新增 rule_name=触发行前两行
   监控项组·指标名）、预警时间、采集时间、应用。解决"群里看不出回复的是哪条报警"。
3. 【V7 降噪】迟到投递守卫：预警时间迟于采集 >60 分钟（stale_delivery_minutes 可配）→
   matched_rule=stale_delivery 只记录不分析不回复；同家族+同预警时间已分析 → duplicate_alert 跳过。
4. 【V8 关联准确性】（背景：2 单已值机拦截被误判 P1 批量）
   - 订单提取降噪：剔除 URL/采样行/IP#Err# 串与时间戳形态数字（alarmTime 不再当订单）；
   - 自回复拦截：LocalAgent 自己的结论消息读回后不当新报警（self_reply）；
   - 关联窗口锚定预警时间而非分析时间，迟到投递不再被"拉近"误判同批；
   - 定级门槛收紧：high 需近 10 分钟 ≥5 单，或跨度 ≤10 分钟且 ≥3 单持续；
     ≤2 单一律 low 并注入「严禁 P1/P2」约束；引擎提示词定级矩阵同步（跨度 >30 分钟按偶发）。

### 08-19：聚合与回复体验
5. 【V9 采集/分析解耦】轮询只入队（pipeline.enqueue），worker_loop 串行消费——采集不再被
   引擎阻塞（此前引擎跑 30+ 分钟期间采集停摆，报警延迟 16~90 分钟才入库）。
6. 【V9 同群聚合窗口】aggregate_minutes（默认 5 分钟）：窗口内同群报警合批，一次分析、
   一条统一回复；窗口内报警不被 cooldown 丢弃；@我/审计播报/模拟注入（no_aggregate）即时处理。
7. 【V10 聚合回复头统计式】批头不再逐条罗列：按规则聚合「规则 N次（预警时间范围）」，
   超 200 字符截断前 3 规则+等N条；引擎提示词要求批量 summary 以「近 N 分钟同类报警累计
   M 次，…」汇总句式开头；批回复「采集」标签取批内最早到达时间（不再误显分析完成时刻）。
8. 【修复】应用名解析优先带连字符标准名，Sunfire 发送方 publish 不再误识别为 app。
9. 【V11 无问题自动确认】判定无问题的报警自动回群「已确认：…，无需处理」（reply_on_normal
   开关默认开），发送失败转 pending_reply 人工补发；避免群里报警"无人认领"。

## 备注（2026-08-19 更新）
- 测试基线 406 项：v1:83/v2:60/v3:40/v4:19/v5:30/v6:80/v7:19/v8:15/v9:17/v10:11/v11:11/acceptance:21。
- 已知边界：进程重启会中断进行中的批分析（标记 failed，需手动「重新分析」）；
  自动重排队中断批分析为待评估优化项（用户未批准实施）。
- 关键配置（workspace/config/agent.yaml）：notify.aggregate_minutes=5、
  notify.stale_delivery_minutes 默认 60、dingtalk.reply_on_normal=true。

# 交接存档追加（2026-08-19 · Reply Risk Gate）

## 已交付（按《休假值守自治能力 Goal 校验报告》§8 完成阶段 1-3，测试全过，已推送）

1. 【P0-1 新增模块】localagent/reply_policy.py：独立 Reply Risk Gate。
   - 场景分类：low_risk_qa / monitor_recovered / history_duplicate / monitor_anomaly /
     audit_solution / unknown；
   - 风险标记：has_order_id / has_modify_id / has_refund_id / has_trace_id / has_amount /
     has_audit_loss_risk / needs_write / needs_external_attribution / batch_impact /
     tool_failed / evidence_missing / unknown_scope；
   - 证据分级：代码路径/语雀链接/历史报告 run_id → A 档，仅 action/finding → B 档，
     监控恢复原文可推导 A 档（§8.2）；
   - 决策：auto_reply / pending_confirm / no_reply，输出 reply_reason 可回溯。
2. 【P0-3 配置】workspace/config/reply_policy.yaml：白名单场景=low_risk_qa/
   monitor_recovered/history_duplicate；require_evidence_strength=A；
   require_evidence_in_reply=true；12 个阻断标记。**当前 enabled=false 灰度保守态：
   所有结论回复一律转待确认**；验收通过后可对低风险场景开启。
3. 【P0-2 Pipeline 接入】_reply_if_allowed 重写：群级 auto_reply/auto_reply_types
   仅作外层放行条件，不能绕过门禁；门禁通过后再过确定性门禁（UNCERTAIN_MARKERS）；
   自动回复使用「结论+依据 source_ref+免责」短模板并带报警身份头；
   待确认草稿 payload 带 gate（决策/原因/markers/证据等级）。
4. 【P0-4 决策落盘】reply_decision/reply_reason/risk_markers/scenario_type/
   evidence_grade 写回报告 JSON 侧车（_patch_report_meta）与审计（reply_pending/
   reply_auto/reply_no_reply 均带 gate 摘要）。
5. 【配套】_reply_normal 增加资损类守卫：has_amount/has_audit_loss_risk/needs_write/
   needs_external_attribution 命中时不自动发「无问题确认」（reply_normal_blocked 审计）。
6. 【测试】新增 test_v12_reply_risk_gate.py（24 项，覆盖 §8.9 全部 12 用例+接入断言）；
   v1/v6 旧自动回复语义断言更新到门禁语义。

## 备注（Reply Risk Gate）
- 对照 §8.10 验收：群级配置不能绕过门禁✓、无 A 档证据不自动✓、自动回复必带依据✓、
  高风险标记转待确认✓、报告/payload 可见决策✓、全套回归通过✓。
- P1-3 已完成：tests/replay_risk_gate.py 真实回放集——79 条历史报告按 Goal 业务口径
  标注期望决策，门禁决策 100% 一致；真实数据全部标注为 pending_confirm（均为含订单/
  批量/审计等高风险内容的监控报警），验证了保守门禁不漏放。auto_reply 正向路径由
  test_v12 合成用例覆盖。
- P1-2 已完成（提示词层）：引擎输出 schema 的 evidence 增加 source_type（code|yuque|
  report|log|monitor_raw）/source_ref/strength（A|B）结构化字段；@我答疑类问题强制至少
  一条只读语雀/代码取证（A 档 source_ref），查不到须标注「证据不足」。reply_policy 分级
  逻辑直接消费这些字段。test_v12 含提示词断言。
- 开启路径：验收后将 reply_policy.yaml 的 auto_reply.enabled 置 true，
  仅 low_risk_qa/monitor_recovered/history_duplicate 场景可能自动回复，
  监控异常/审计/写操作场景永远待确认。

# 交接存档追加（2026-08-20 · 钉钉消息工作台改造）

## 已交付（Goal 阶段1-5，测试 476 项全过，commit 63986d3 已推送）

1. 【阶段1】/replies 待回复工作台：统一展示 pending_reply（钉群/私聊徽标、场景、
   门禁决策、风险标记、拦截原因、原始消息、异常摘要），支持编辑/发送/丢弃/
   重新分析/查看报告；发送失败保留可重试；alerts 页面能力不退化。
2. 【阶段2】会话模型：messages 增 conversation_type/conversation_id/reply_target
   （ALTER TABLE 兼容旧行 NULL）；auth_exec payload 带 reply_channel/reply_target；
   报告 JSON gate_meta 记 source_type。send_reply 按 reply_channel 分发
   （private→reply_private，group→reply）。
3. 【阶段3】私聊采集 Spike 结论：dws chat message list-all 可拉全量会话消息
   （含 openMessageId/sender/senderOpenDingTalkId/openConversationId），
   chat message send --user 可发私聊；采集开关 dingtalk.private_collect 默认 false，
   生产未开启。
4. 【阶段4】私聊链路：PRIVATE_WORK_KW 命中→建 run（trigger=dingtalk_private）分析
   生成草稿进工作台；无关私聊仅记录（private_irrelevant，不建 run）；私聊强制
   group_auto=False 永不自动回复；高风险标记（订单/金额/traceId 等）照常拦截。
5. 【阶段5】自动回复仍由 Reply Risk Gate 硬门禁控制；生产 reply_policy.yaml
   auto_reply.enabled=true（用户已批准灰度），白名单场景+群级 auto_reply_types
   双重放行；私聊不在自动回复范围。
6. 【测试】新增 tests/test_v14_workbench.py（19 项：私聊路由/会话模型/风险拦截/
   工作台页面/编辑/发送/丢弃/群自动回复）；全量回归 v1-v14（476 项断言）+
   acceptance + replay_risk_gate + 真实报告回归全部通过；服务重启后 /alerts、
   /replies 均 200。

## 灰度建议
- 当前态：群低风险自动回复已灰度开启（改签底座质量监控群×[验价,验座]），
  私聊采集未开启、私聊永不自动回复。
- 开启私聊采集：agent.yaml 设 dingtalk.private_collect=true，先观察
  private_irrelevant 噪音量与草稿质量 1 周。
- 私聊自动回复暂不开放，后续单独评估。

# 交接存档追加（2026-12-19 · dws 鉴权看护与授权续期）

## 背景
- dws refresh token 2026-10-21 过期后轮询持续失败近 2 个月（poll_failed 累计 26 万条，
  小窗 toast 未能引起注意）；当日手动 `dws auth login` 后采集即恢复，证实根因为鉴权过期。
- 10-21 断链初始诱因是 DNS 故障（recovery/last_error.json 实证），30 天后演变为鉴权失效。

## 已交付（v16 测试 34 项 + 全量回归通过，服务已重启生效）
1. 【新模块】localagent/dwsauth.py：DwsAuthWatch 鉴权看护
   - 启动 + 每 24h（auth_check_hours）本地读 ~/.dws/profiles.json（零网络）判断 refreshExpAt；
   - 剩余 < auth_renew_days（默认 5 天）时提前拉起 `dws auth login`，避免过期才补救；
   - 轮询报 category=auth 错误立即拉起登录（DNS/网络故障不误触发）；单飞 + 60 分钟冷却；
   - 登录看护：profiles 恢复健康→通知恢复；10 分钟未扫码终止待冷却重试；输出落
     workspace/logs/dws_auth.log；全程审计（dws_login_triggered/success/failed/timeout）。
2. 【双通道提醒】Notifier.critical()：pet toast + macOS 系统通知，关键事件不再只靠小窗。
3. 【接线】main 启动/每日循环（mock 跳过）+ 热加载刷新；dingtalk 轮询失败路径联动（异常隔离）；
   webapp 首页新增「dws 鉴权」行与 /api/state.dws_auth；agent.yaml 4 个可调参数。
4. 【授权续期】ateye-write-modify-substatus expiry 2026-09-30 → 2027-06-19（用户确认业务仍需，
   6 个月窗），审计 authlist_entry_renewed；flyrp-write-fix-fee 保持失效示例态。
5. 【测试去墙钟】v1/v13 对写条目改用相对有效期，不再随业务授权窗口到期变红。

## 遗留
- v1 84/84、v13 18/18、v2~v15、v16 34/34 全绿。
- git：本批（含 10-26 未提交批次）已分两笔提交并推送。

# 交接存档追加（2026-12-20 · PRD-V5 批次一：宠物窗自愈 / 统一分页 / Skill 名单 / 模式 A）

## 背景
- PRD-V5（工作区 PRD-V5-开发集成与控制台优化.html）与技术方案 V2 已获用户认可，
  按批准顺序执行批次一（#1/#3/#4 + 模式 A）；批次二（私聊收件箱 + skillrunner
  模式 B + dev_requests 一键建需）待 Q1/Q3/Q4 决策，批次三（模式 C 编排）待 Q2。

## 已交付（v17 17 项 + v18 24 项 + 全量回归 EXIT=0，服务已重启生效）
1. 【PRD #1 宠物窗自愈】pet.py：onload 隐藏状态点、onerror 5 秒定时重试并带
   cache-buster（?t=Date.now() 绕过 WKWebView 失败缓存）、状态切换统一走 setImg。
   蓝圈根因 = onerror 永久降级 + 启动竞态 + WKWebView 失败缓存，纯前端自愈不再依赖重启。
   实机验证：100x100 窗口 657 颜色桶、最高占比 4%，非纯色圆圈。
2. 【PRD #3 统一分页】webapp._pager 模块级组件（常驻「共 N 条 · 第 x/y 页」、
   页码窗口含首末页/省略号、跳页表单、每页条数切换且透传筛选参数）；
   /history（per=20/50/100）、/alerts 消息清单（msg_per=10/20/50，range/筛选透传）、
   /replies（从 LIMIT 200 截断改为真分页）三页接线。
3. 【PRD #4 Skill 名单】新模块 localagent/skillregistry.py：扫描
   ~/.qoder/skills/*/SKILL.md frontmatter（只读前 8KB，目录 mtime 缓存）、
   risk 分级读 workspace/config/skill_policy.yaml（未登记一律 write=默认拒绝）、
   前缀分组、policy_summary 汇总引擎 skill 告警。新增 /skills 路由：总数/分组表/
   风险分级/未登记·默认拒绝标记/「分析链路引用」标记/策略未覆盖告警横幅。
   本机实况：85 个 skill、7 组、34 个已登记。
4. 【模式 A 只读 skill 注入】engine._skill_hints：按上下文关键词（汉字 2-4 /
   字母词，前 60 个）匹配策略登记为 read 的 skill，注入 prompt 尾部，限 3 个；
   策略文件缺失或零命中时返回空串（存量 mock/真实链路行为零变化）。
   输出契约新增 skills_used，reports JSON 侧车落盘，run 详情页新增
   「本次分析使用的 Skill」卡片（报告 JSON 有值才显示）。

## 测试与验证
- tests/test_v17_skill_registry.py（17 项）：scan/frontmatter 回退/mtime 缓存/
  load_policy/risk_of 默认拒绝/search 只返回 read/grouped/policy_summary。
- tests/test_v18_v5_batch1.py（24 项）：pet 源码断言、_pager 单测（505 条 11 页
  出省略号、单页常驻计数、自定义字段名、参数透传）、三页接线、_skill_hints
  封闭测试（SKILL_DIR 指向 fixture）。
- test_v2_ui_engine.py 适配：标题文案改为「钉群消息清单（最近2小时）」+
  分页常驻计数断言。全量回归 v1-v16 EXIT=0。
- 服务重启前确认无 running runs；/skills、/history、/replies、/alerts 实测 200，
  分页与 34 项登记渲染正常。

## 遗留与下一步
- 批次二：私聊收件箱 /private（Q3 private_collect 默认值）、skillrunner + 模式 B
  （dev_requests Phase 1 一键建 Aone 需求，Q1 项目空间/指派人）、清理保留期 Q4。
- 批次三：模式 C 退改套件四步编排（Q2 确认粒度）。
- engine 侧 qodercli-task / qodercli-task-write profile 待批次二按技术方案落地。

# 交接存档追加（2026-12-20 · PRD-V5 批次二：私聊与@我收件箱 #5）

## 背景
- 用户决策：Q3 私聊采集默认开启；Q4 ignored/expired 30 天可清理、replied 保留 90 天；
  Q1（批次三用）交通-退改需求履约空间 + 指派本人；Q2 留批次四单独确认。
- 目标：私聊与@我问题统一收件箱、结论状态机、授权前零发送红线、手动清理防存储膨胀。

## 已交付（v19 49 项 + 全量回归 v1-v18 全绿）
1. 【采集默认开】dingtalk.poll_once：private_collect 缺省 True（Q3），
   /private 页一键开关（agent.yaml 持久化 + _reload 热生效 + 审计 on/off）。
2. 【/private 收件箱】私聊 + @我群消息统一聚合：会话卡片（类型徽标/消息数/最近时间/
   待回复·已过期·未分析计数/最近结论）、占用统计（条数+估算体积）、
   采集开关引导态、清理入口（预览→确认→执行）、统一分页（_pager）。
3. 【/private/conv 详情】消息流（时间/发送者/原文/结论/依据/触发 skill）+
   状态机徽标（待回复/已回复/已忽略/已过期/未分析（闲聊）/无发送通道）+
   逐条草稿编辑（保存/发送/丢弃）+「回复全部待回复（N）」批量入口 + 报告链接。
4. 【状态机】new→analyzed→replied/ignored/expired；expired 渲染期计算
   （pending_reply 超 ignored_days 即视为过期，不写库、无后台任务）。
5. 【红线：授权前不发送】@我正常结论从 V11 自动回复改为生成待回复草稿
   （PRD §5.2 已批准的行为变化）；批量回复对含不确定表述（疑似/待确认/无法确认/
   建议）的草稿一律跳过并列明原因，无任何绕过路径。
6. 【存储分层】cleanup_analysis（3 天自动清扫）豁免私聊：dingtalk_private run
   及关联行、conversation_type='private' 消息不删；cleanup_private 手动清理
   （30/90 天）：ignored/expired/未分析闲聊超 30 天可删、replied 保留 90 天、
   等待处理草稿永不删；private_cleanup_preview 预览；均写审计。
7. 【顺带修复 V14 真实缺陷】_process_private 原先预插 run+message 后
   _analyze_items 又建第二个 run，INSERT OR IGNORE 使消息挂靠永远 running 的
   前者（每条私聊留一个孤儿 running run）。现统一由 _analyze_items 落库，
   消息补 conversation_type/conversation_id/reply_target 三字段。

## 测试与验证
- tests/test_v19_private_inbox.py（49 项）：采集默认开/显式关、私聊工作咨询进分析、
  闲聊只记录、授权前零投递（私聊+@我）、收件箱/详情页渲染、expired 渲染、
  批量回复跳过不确定→正常发送→状态置已回复、toggle 持久化+热生效+引导态、
  cleanup_analysis 豁免、cleanup_private 边界矩阵（31 天三类删/10 天两类留/
  闲聊 31 删 5 留）、预览与页面 API。
- 全量回归 v1-v18 全绿（pipeline @我草稿化与 storage 豁免守卫验证无存量破坏）。
- 修复 webapp 新页面闭包 cfg 陈旧问题：_reload() 后 /private 读 app_ctx.cfg
  （与既有 listen_all 显示同一模式）。

## 遗留与下一步
- 批次三（开发集成 Phase 1）：skillrunner + 模式 B + dev_requests 一键建 Aone 需求
  （Q1：交通-退改需求履约空间 + 指派本人，页面单次可改）；engine qodercli-task profiles。
- 批次四：模式 C 四步编排（Q2 确认粒度单独确认）。

# 交接存档追加（2026-12-20 · PRD-V5 批次三：开发集成 Phase 1 模式 B 一键建 Aone 需求）

## 背景
- 用户决策 Q1：需求默认创建到「交通-退改需求履约空间」+ 指派本人（华扬），/dev 页单次可改。
- 目标（PRD V5 #2 Phase 1）：报警 → 需求草稿 → 授权 → Aone 链接回写闭环；
  确认与授权之前零外部写；失败明确报错且草稿可重试。

## 已交付（v20 51 项 + 全量回归 v1-v19 全绿）
1. 【skillrunner.py 新模块】模式 B 统一任务入口 submit_task/run_task：
   注册表校验（防幻觉 skill 名）→ 风险策略（skill_policy.yaml）→
   write 落 auth_exec pending_confirm + critical 提醒（授权前零引擎调用红线）；
   read 后台直跑。输出契约 JSON（status/skill/summary/artifacts/next_hint/error），
   extract_contract 与分析 JSON（normal/conclusion）双键区分。
2. 【引擎档案】engines.list 新增 qodercli-task（非交互 default 档＝只读沙箱等价）与
   qodercli-task-write（auto，仅授权后用）；分析链路 qodercli/codex 条目一字未动。
   engine.run_profile 公共入口（不做链降级：失败显式报错可重试——codex 默认禁用，
   降级延后，属显式简化）；_run_engine 增可选 extract 参数（存量默认行为不变）。
3. 【新表】skill_invocations（观测：每次任务一行，running→终态）+ dev_requests
   （draft→confirmed→created/failed，current_step 细分 awaiting_auth/creating/done）。
4. 【/dev 页 + API】草稿列表（标题/描述可编辑、空间/指派默认值单次可改、Q1）、
   确认并创建（提示仍需二次授权）、已创建显示 Aone 链接+编号+报告链接、
   失败显示原因+重试入口、skill 调用观测表。
   /api/dev_request/create（run→草稿，重复拦截）、{rid}/confirm（draft/failed→提交）。
5. 【授权闭环】/api/auth_exec/{id}/confirm 新增 skill_task 分支：唯一解锁点，
   授权后后台线程走 task-write 档案执行 → 契约解析 → aone_url/aone_id 回写
   dev_requests、报警中心「✅需求已登记」闭环链接、toast 通知；失败置 failed
   + error + critical 提醒，草稿保留可重试（重试生成新授权记录）。
6. 【报警中心】pending 行新增「登记为需求」按钮；已有需求时显示状态徽标/闭环链接。
7. 【agent.yaml】dev 段（aone_space/aone_assignee，Q1）。

## 测试与验证
- tests/test_v20_dev_requests.py（51 项）：档案与 Q1 配置、prompt/契约提取、
  草稿生成（零引擎调用零授权记录红线）、重复/不存在 run 拦截、确认→pending_confirm
  （授权前零引擎调用）、防幻觉拒绝、紧急开关拦截、read 直跑（只读档案+观测行、
  不产生授权记录）、授权→mock 执行→created 回写（链接/编号/审计/页面渲染）、
  失败注入→failed→重试→created、两次调用两次观测行。
- skill fixture 独立于真实 ~/.qoder/skills（测试可复现）。
- 全量回归 v1-v19 全绿。

## 遗留与下一步
- 真实链路首次使用：mock=0 下走 qodercli-task-write 实际执行 aone-requirement-create，
  首次建单建议用户盯全程（引擎子进程 + coop MCP 链路）。
- 批次四（Phase 2 模式 C）：退改套件四步编排 brainstorm→design→branch-prep→
  plan-writing，dev_requests.current_step 状态机已预留；Q2 确认粒度（每步暂停 vs
  brainstorm/design 串联）待用户单独确认。
- task 档案引擎链降级（→codex）延后：codex 默认禁用（allow_fallback=false），
  当前失败显式报错可重试即可满足 PRD 验收。

# 交接存档追加（2026-12-20 · PRD-V5 批次四：模式 C 退改开发套件四步编排）

## 背景
- 用户决策 Q2：四步每步暂停等用户确认（不自动串联）。
- 目标（PRD V5 #2 Phase 2）：已创建 Aone 需求 → tech-brainstorm → tech-design →
  branch-prep → plan-writing 四步编排，产物逐级传递；止步于「计划就绪」不碰业务代码；
  branch（write）走 auth_exec 独立授权（授权前零引擎调用红线）。

## 已交付（v21 53 项 + 全量回归 v1-v20 全绿）
1. 【skillrunner 扩展】submit_task 增 extra（合并进授权 payload 携带 dev_step）与
   on_done（read 后台执行完成回调，bg 异常也收敛为 failed 契约再回调）。
2. 【webapp 模块级状态机】SUITE_STEPS（brainstorm/design/branch/plan，风险与
   skill 名单来自 skill_policy.yaml：前三 read、branch write）；_SUITE_DONE/_SUITE_ING
   状态映射（plan 双写 n：planning/planned，不能用 key+ed/+ing 拼接——v21 首跑抓出
   planed 拼写缺陷后改为显式映射）；_suite_next_step（done/回退态→首步、<step>ed→
   下一步、planned→None、ing 态不推进）；_suite_instruction（四步各自任务指令，
   branch 声明只备分支不改业务代码、plan 声明止步于计划）；_suite_ctx（需求标题/
   描述/Aone 链接 + 前序步骤产物 JSON 逐级传递）。
3. 【/api/dev_request/{rid}/suite_next】推进一步：仅 status=created 开放；ing 态阻塞；
   终态拒绝（「已是计划就绪」）；read 步 submit_task(on_done=_suite_step_done) 后台
   执行；branch 步落 pending_confirm 独立授权（extra dev_step=branch），denied 回退。
4. 【_suite_step_done 完成回调】read/write 共用：成功 → current_step=<step>ed +
   产物入 step_artifacts_json 映射（Phase-1 列表产物兼容重建 dict）+ suite_step_done
   审计 + toast；失败 → 回退上一完成态（brainstorm 失败回 done）+ error 留存可重试 +
   suite_step_failed 审计 + critical。
5. 【授权执行分支】auth_exec_confirm 的 _run_skill 增 dev_step 分支：branch 完成只
   推进 current_step 与产物、不改 status（区别于 Phase-1 created 回写）；
   Phase-1 creating 前置更新仅在无 dev_step 时生效；Phase-1 失败审计/提醒收进
   elif 分支不与套件失败重复触发。
6. 【/dev 页套件卡】created 行内嵌四步进度（✓/▶/· + 执行中标注）、完成步产物链接
   （取 artifacts ref）、下一步按钮（write 步标注「需在授权清单独立授权」）、
   计划就绪终态徽标（编码实施由用户在 Aone 侧接手）、步骤失败原因与可重试入口；
   suiteNext JS（confirm 弹窗声明 read/write 语义）。

## 测试与验证
- tests/test_v21_suite_orchestration.py（53 项）：状态机推导矩阵（含 suite_failed
  回退态）、三步指令与 ctx 产物传递断言、页面卡渲染（四步/按钮/止步声明）、
  brainstorm/design read 后台直跑（只读档案+观测行+无授权记录+审计）、branch 落
  pending_confirm（payload 携带 dev_step 与前序产物 ctx、授权前零引擎调用红线）、
  授权→branched（task-write 档案、不改 status、产物入映射、auth executed）、plan→
  planned 终态（拒绝再推进+页面徽标+无按钮）、失败注入→回退→error 留存→重试成功、
  紧急开关拦截+回退、非 created 拒绝、执行中阻塞、四步各留观测行、Phase-1 列表
  产物兼容。
- 全量回归 v1-v20 全绿（v20 51 项确认 Phase-1 模式 B 链路无回归）。

## 遗留与下一步
- PRD V5 五项优化全部交付（#1 宠物弹窗修复-批次一 / #2 开发集成 Phase1+Phase2-批次三/四 /
  #3 历史分页-批次一 / #4 Skill 名单页-批次二 / #5 私聊收件箱-批次二）。
- 真实链路首次使用：mock=0 下四步实际执行（brainstorm/design/plan 走 qodercli-task
  只读档、branch 走 task-write 档），建议首次全程盯执行与产物链接真实性。
- 部署跟踪（PRD #2 Phase 2 提及的 Aone CR 状态跟踪）未做：CR 存在于 Aone 侧，
  LocalAgent 无读取入口，待用户实际使用套件后再评估是否接入 aone-pipeline 类 skill。

# 待真实验证事项（用户验收清单）

> 以下事项代码与 mock 回归已全绿，但**尚未在 mock=0 生产链路真实执行**。
> 用户后续主动使用验证通过后，自行删除对应条目。

- [ ] **批次四 退改开发套件四步编排**（2026-12-20 记录）：/dev 页对已创建需求点
  「执行下一步」，真实跑通 brainstorm → design → branch（含授权清单确认）→ plan
  四步，确认每步产物链接真实可访问、失败可重试、止步于计划就绪。
- [ ] **批次三 一键建 Aone 需求**（2026-12-19 记录）：真实链路 mock=0 下确认草稿 →
  授权清单确认 → qodercli-task-write 实际执行 aone-requirement-create，Aone 空间
  「交通-退改需求履约空间」建单成功且链接可访问（当前线上 dev_requests id=1 为
  mock 链接，非真实建单）。
- [ ] **批次二 私聊采集与分析**：真实私聊关键词命中 → 分析结论 → 收件箱草稿 →
  授权回复全链路（部分已在日常使用中验证，剩授权回复发送链路）。

# 交接存档追加（2026-12-20 · 统一消息中枢 Phase 1 批次一：D1 采集归一）

## 背景
- 用户确认设计决策：Q1 旧页收敛采方案 A（重定向）；Q2 预判/AI 理解冲突以 AI 理解层
  为准 + 执行判定精确性原则（execute 需明确动作诉求且 confidence ≥ 0.8，低于阈值按
  consult 保守，宁可只回答不执行；执行类场景少但确定）。
- 设计文档：`/Users/huayang/developer/LocalAgent工作区/设计方案-统一消息中枢与工具知识库.html`
  （11 节全定稿，Q1-Q4 全部已采纳）。实施分三批：批次一 D1 采集归一、批次二 D3 意图
  分类、批次三 D6 收件箱读视图。

## 已交付（v22 26 项 + 全量回归 v1-v21 全绿）
1. 【dingtalk.collect_of】D1 统一采集判定函数：groups.yaml 为采集唯一事实源，
   返回 alert/at_me/both/off（未配置、停用、非法 mode 一律 off）。
2. 【poll_once list-mentions 采集过滤】未配置/停用群的 @我消息不再派发进 pipeline，
   落 msg_dropped_not_configured 审计（拒因与「读授权收紧」的 unauthorized 区分）；
   配置群（at_me/both/alert）@我照旧派发——alert 群 @我走报警规则匹配为现状语义，
   保持零回归。
3. 【pipeline @我拒因细分】elif at_me 的 entry-None 分支：群 mode 不含 at_me →
   not_configured（语义准确的「未配置@我采集」）；配置了 at_me/both 但读授权被
   auth_list 直改收紧 → 保持 unauthorized（兜底防 configsync 脱同步）。
4. 【私聊联系人过滤】agent.yaml dingtalk 段可选 private_whitelist/private_blocklist；
   静默跳过不落库（被过滤消息无 msg_id 去重锚点，审计会在 30 分钟重叠窗口重复刷屏）。
5. 【/groups 页】模式列语义化（alert=报警全量采集 / at_me=仅采集@我消息 /
   both=两者）+ collect_desc 展示 + 停用/非法 mode 标注「实际不采集」；监听范围卡
   增私聊采集状态行（跳 /private 开关）。
6. 【测试修复】v20 存量时间依赖 bug：alert fixture 时间固定 2026-12-20 10:03 而
   /alerts 默认窗口 2h，随日期推移必然失败——改为相对 now 生成（git stash 验证与
   本批次改动无关）。

## 测试与验证
- tests/test_v22_collection_unify.py（26 项）：collect_of 判定矩阵、poll_once
  list-mentions 按群采集过滤（未配置/停用拒因聚合计数）、群全量 list 仅对
  alert/both 拉取、落地消息带 at_me 标记、pipeline 拒因三分（not_configured /
  unauthorized / unrecognized 现状）、at_me 群 @我直连走分析现状保持（run 回写）、
  私聊 whitelist/blocklist、/groups 页语义化展示。
- 全量回归 v1-v22 全绿。

## 遗留与下一步
- 批次二（D3 意图分类）：路由预判层粗标签 + 结论 JSON intent 节点（execute 需
  confidence ≥ 0.8，Q2 精确性原则）+ messages intent 落库 + skill_policy domain
  选取增强。
- 批次三（D6 收件箱读视图）：统一状态推导器 + /inbox 页。
- 真实验证：mode=at_me 新群接入（现 groups.yaml 的「底座机器人」为 at_me 但停用）、
  private_whitelist/blocklist 实际生效。

# 待真实验证事项（批次一追加）
- [ ] **D1 采集过滤生产生效**（2026-12-20 记录）：真实未配置群 @我消息被拒且审计
  拒因为 msg_dropped_not_configured；启用一个 mode=at_me 真实群验证 @我采集直连。

# 交接存档追加（2026-12-20 · 统一消息中枢 Phase 1 批次二：D3 意图分类）

## 背景
- 设计 §3.1 意图分层落地：路由预判层（消息采集后、调用 AI 引擎前，纯代码关键词/
  格式匹配打粗标签，毫秒级）+ AI 理解层（分析 run 结论 JSON intent 节点，覆盖预判）。
- Q2 精确性原则（用户已确认）：intent.type=execute 仅当明确动作诉求且 confidence ≥
  0.8；未达标一律降级 consult（最差原则：宁可只回答不执行）；兜底标签永不构成执行
  依据（执行链触发依据是分析结论+方案匹配+授权，不是意图标签）。

## 已交付（v23 41 项 + 全量回归 v1-v23 全绿）
1. 【intent.py 新模块】pre_classify 预判层（报警/审计解析命中或报警格式→execute、
   动作动词+单号→execute、问句特征→consult、无显著特征→unknown）；finalize_intent
   统一收敛（AI intent 节点优先，execute 且 conf ≥ 0.8 才保留，低置信降级 consult
   并落 downgraded 标记；引擎无节点回退预判标签，FALLBACK_CONF=0.3 +
   source=pre_classify_fallback）；intent_of 读行兼容 NULL/损坏。
2. 【engine.py】PROMPT_TEMPLATE 增意图分类说明（含 Q2 精确性原则与「按语义独立
   判定并覆盖 extra.pre_intent」）与 intent 输出节点（type/confidence/ask/reason/
   entities）；_mock_analyze 四分支各带 intent（报警类 execute 0.9/0.95/0.85、
   正常 consult 0.7，entities 提取订单号）；_skill_hints 增 pre_type 参数按
   INTENT_DOMAINS 过滤候选域（consult→consult-biz、execute→forensics）。
3. 【db.py】messages 表 ALTER 增 intent_type/intent_json 可空列（旧行 NULL=unknown）。
4. 【skillregistry.py】domain_of 读取策略可选 domain 标签；search 增 domain 参数
   （domain 匹配优先、未打标签 skill 照常关键词参与、其他 domain 过滤出局）。
5. 【pipeline.py】process/_process_private 构造 item 时打预判标签随 pre_intent
   传递；_analyze_items 把 pre_intent 塞进引擎 extra、分析成功后 _store_intent
   统一收敛落库（messages UPDATE WHERE run_id）并回写 result 使报告侧车一致、
   EngineUnavailable/Exception 路径回退预判低置信；intent/classified 审计。
6. 【reports.py】报告 JSON 侧车增 intent 节点（收敛后结果）。
7. 【skill_policy.yaml】read skill 打 domain 标签：业务咨询解答类 consult-biz
   （business-analysis/knowledge-query/tech-design 等 11 个）、排查取证类
   forensics（flyeye-log-query/sunfire-cli/db-assets/funds-analysis 等 11 个）；
   未打标签（memory 等）两种意图照常参与。

## 测试与验证
- tests/test_v23_intent_classification.py（41 项）：预判矩阵、finalize 收敛
  （阈值/降级/AI 覆盖预判双向/回退低置信）、intent_of 兼容、domain 选取过滤、
  _skill_hints 预判注入过滤、prompt 契约、mock intent、DB 迁移、pipeline 全链路
  （预判随 extra 传入、AI 覆盖、落库、报告侧车一致、低置信降级、EngineUnavailable
  回退预判）。
- 全量回归 v1-v23（24 个测试文件）全部 exit 0。

## 遗留与下一步
- 批次三（V24 D6 收件箱读视图）：统一状态推导器（messages→runs→alerts→
  auth_exec，读时推导不迁移）+ /inbox 页 + 导航。
- 真实验证：真实引擎 run 的 intent 节点质量（mock 契约已验证，真实 LLM 输出需
  观察 confidence 分布与降级触发）；domain 标签对真实 skill 注入命中的影响。

# 交接存档追加（2026-12-20 · 统一消息中枢 Phase 1 批次三：D6 收件箱读视图）

## 背景
- 设计 §3.3/§5.1 落地：统一收件箱 /inbox 聚合私聊/@我/报警群三来源，读时推导
  统一处理状态（messages → runs → alerts → auth_exec 实时投影），不新增状态列、
  不迁移数据、无双写不一致风险。Phase 1 为读视图：动作仍留在旧页
  （/alerts /replies /private /authlist），收件箱提供筛选与钻入；动作区迁移是
  Phase 3。

## 已交付（v24 57 项 + 全量回归 v1-v24 全绿）
1. 【inbox.py 新模块】derive_state 统一状态推导全矩阵（设计 §3.3 表逐行）：
   无 run 跳过类→已忽略 / 非跳过→待分析；run running→分析中；写执行
   failed/rejected→需人工介入、executing→执行中、pending_confirm→执行待授权；
   message_write pending_reply→回复待确认（ts 早于过期阈值→已过期）、replied→
   已回复闭环、rejected→已忽略、skipped（无发送通道）→需人工介入；run
   failed/engine_unavailable→失败可重试；alerts pending→异常待处理（优先于已执行，
   仍有待确认项）；写执行 executed 且报警无 pending→已执行闭环；acked→已确认
   闭环；ignored→已忽略；兜底→已分析无问题。derive_source 来源判定（私聊/@我/
   报警）；severity_of 取最重 P0-P3；collect 读时组装（SQL 拉近 N 天 messages
   JOIN runs，批量查 alerts/auth_exec 按类分箱，内存过滤五维
   source/itype/state/kw/days，需人工介入置顶）；why 失败原因（needs_human→
   reject_reason、failed_retry→run error_msg，截断 120 字）；entities_of 实体
   提取；action_href 按状态给出旧页处理入口；state_counts 分组计数。
2. 【webapp.py】主导航增「消息中枢」入口；/inbox 页（inbox_hub）：筛选表单
   （来源/意图类型/状态分组含计数/时间窗/关键词）、统计行（需人工介入置顶
   标红）、消息卡片（来源徽标私聊紫/@我灰/报警橙、统一状态徽标、意图标签
   [咨询]/[执行]/[未分类]+ask 摘要、异常等级、时间、跳过消息规则注记、报告
   链接、钻入 action_href、preview 100 字、失败原因行、实体标签、原文
   details 折叠、needs_human 红边框）、分页透传筛选参数。
3. 【intent.py】intent_of 兼容 dict 行（inbox collect 传 dict 而非 sqlite Row）。

## 测试与验证
- tests/test_v24_inbox.py（57 项）：derive_state 全矩阵 21 项（设计表逐行，含
  报警 pending 优先于已执行）；辅助推导 11 项（来源/severity/entities/
  action_href）；E2E（pipeline 私聊真实链路产出 + 7 条定向 fixture：acked 闭环/
  执行待授权/失败可重试/需人工介入/重复报警跳过/@我咨询）；/inbox 页渲染
  （导航入口、状态徽标、置顶标红含原因、意图标签、来源徽标、筛选区、钻入链接、
  规则注记）；五维筛选逐项；私聊真实链路推导为回复待确认 + 意图列落库；旧三页
  零回归（/alerts /replies /private 照常渲染 + 筛选参数透传）。
- 全量回归 v1-v24（25 个测试文件）全部 exit 0。

## 遗留与下一步
- Phase 1 收尾：真实数据渲染验证（用户自验 /inbox 真实消息状态分布后清理
  待验证事项）。
- Phase 2（工具知识库）：tools.yaml + /tools 页 + 首条迁移（ateye 工具）→
  action.tool_id 引用 → 执行链三级卡片 → 方案草稿沉淀闭环。
- Phase 3（动作迁移与收敛）：收件箱动作区迁移（确认回复/授权执行/忽略/登记
  需求/沉淀方案）→ 旧页重定向（/replies→/inbox?state=reply 等）→ 导航收敛为
  「消息中枢」单项。

# 交接存档追加（2026-12-20 · 统一消息中枢 Phase 2 批次四：D5 工具知识库基建）

## 背景
- 设计 §4.2 落地首批：Tool KB 三库解耦（solutions=何时用 / tools.yaml=用什么
  工具做、参数怎么构造 / auth_list=允不允许执行，授权语义终检不变）。本批次
  为基建：schema + /tools 页 + 首条迁移 + action.tool_id 引用并存过渡——
  执行行为零改动（L2 解析与三级卡片在批次五）。

## 已交付（v25 50 项 + 全量回归 v1-v25 全绿）
1. 【toolkb.py 新模块】load/save/get_tool；validate_tool schema 校验（必填
   id/name/type/exec_channel、type ∈ command|skill、risk ∈ read|write、
   skill 类须含 skill 字段且注册表防幻觉、params 须为含 key 对象列表、
   id 唯一）；resolve 并存过渡入口（action 有 tool_id 且 KB 命中返回条目，
   否则 None 走 write_entry_id 直连）；channel_status 授权通道状态灯
   （条目不存在/停用/过期/次数耗尽/已启用——列表展示预检，终检仍走
   check_write 全量校验）；params_table（values 键转 str）。
2. 【workspace/kb/tools.yaml 首条迁移】trp-ateye-modify-substatus：从现有唯一
   方案 TRP_INTER_MODIFY_STATUS_ADUIT 的 ateye-write-modify-substatus 命令
   模板反解 invoker/node_group/unit + 授权白名单键与正则对齐 + 语义字段
   （params 来源/取值说明、preconditions、side_effects、verification、
   usage_notes）入库。
3. 【solutions.yaml】ateye_write 动作增 tool_id: trp-ateye-modify-substatus
   （并存过渡：执行计划 build_execution_plan 行为不变，仍 write_entry_id 直连）。
4. 【webapp.py】主导航增「工具库」入口；/tools 页（列表：id/名称/类型/应用·
   平台+invoker·nodeGroup·unit 或 skill 反查/环境/风险/exec_channel 状态灯/
   参数表/前置·副作用·复核/操作；编辑保存前 confirm + schema 校验 + 审计
   tool_edited）；/api/tools/add|edit|delete（YAML prompt 编辑模式复用
   /solutions 交互；skill 类入库时反查 skillregistry 防幻觉拒绝）；
   /solutions 页动作行展示「工具库 {tool_id}」引用；/skills 页 skill 条目增
   「已入工具库」标记。
5. 【config.py】cfg.tools 属性热加载 workspace/kb/tools.yaml。

## 测试与验证
- tests/test_v25_toolkb.py（50 项）：首条迁移三库对齐（invoker/node_group/
   unit 与命令模板、params 与白名单键/正则一致）、tool_id 引用与 resolve
   并存过渡、执行计划行为不变、模块单元（load/save/get_tool/validate 全
   矩阵/channel_status 四态/params_table）、/tools 页渲染（导航/列表/状态灯/
   参数语义/取值约束/前置副作用复核/invoker）、/api/tools CRUD（skill 类
   入库、重复 id 拒绝、防幻觉拒绝、缺必填拒绝、编辑刷新、删除、三类审计
   落库）、/skills 已入工具库标记、/solutions 与 /authlist 零回归。
- 全量回归 v1-v25（26 个测试文件）全部 exit 0。

## 遗留与下一步
- 批次五（V26 D4 执行链三级视图）：/inbox 消息详情页 + 执行链卡片
  （L1 方案命中 / L2 工具+参数预览构造：消息实体+引擎建议+方案固定值+KB
  校验 / L3 授权状态）+ 引擎工具 KB 摘要注入。
- 批次六（V27 P5 方案草稿沉淀闭环）：candidate_solution 节点 + 详情页
  「沉淀为方案」按钮 + sadd 入库（enabled: false）+ tool_id 存在性校验。
- 待真实验证：/tools 页真实数据浏览；skill 类工具真实入库（如
  aone-requirement-create）后 exec_channel skill-task-aone 的授权语义走查。

# 交接存档追加（2026-12-20 · 统一消息中枢 Phase 2 批次五：D4 执行链三级显式化）

## 背景
- 设计 §4.1/§5.1 落地：执行类消息的处置决策链显式化为三级（L1 方案匹配
  沉淀层 → L2 工具解析（本设计新增）→ L3 授权检查（门禁层红线不变）），
  在 /inbox 消息详情页以执行链卡片呈现；引擎注入命中方案相关工具的 KB 摘要
  （suggestions 参数构造有据可依）。Phase 2 读视图：动作仍留在旧页。

## 已交付（v26 39 项 + 全量回归 v1-v26 全绿）
1. 【solutions.py】render_solution_context 增 workspace 参数 + _render_tool_brief
   工具 KB 摘要注入（仅命中方案相关工具：名称/invoker、参数说明/来源/取值
   约束/校验正则、前置条件、复核方法——§9 上下文膨胀对策只注入摘要行；
   无 workspace 走旧调用零变化；tool_id 未沉淀提示）；pipeline 两个调用点
   传 self.cfg.workspace。
2. 【inbox.py】D4 执行链读时推导：ENTITY_PARAM_ALIASES 实体→参数别名
   （modifyId←modify_ids/order_ids 等）；load_report_json 读报告 JSON 侧车
   （引擎建议/结论/证据）；param_preview 参数预览（取值优先级：方案固定值
   > 引擎建议（按 feature 匹配）> 消息实体 > 未取到（计划截断标注）；KB
   校验：validation 正则 + values 白名单，预检定位、授权条目正则为终检）；
   l3_status 授权状态汇总（ready/blocked/missing，check_write 读时复用）；
   chain_of 三级组装（告警码重解析 BCP 播报 → solutions 命中 → write 动作
   逐个 L2/L3）。
3. 【webapp.py】/inbox/detail 消息详情页（设计 §5.1）：返回入口+统一状态徽标、
   需人工介入横幅置顶标红含失败原因、原文与实体+意图标签、分析结论+证据+
   报告链接、执行链卡片（L1 命中方案+写门禁/未命中 miss 码；L2 工具名+应用·
   平台·环境+风险+参数预览表（参数/值/来源/KB 校验四列）+复核方法+
   legacy 直连标注+工具未沉淀截断；L3 授权状态+去授权清单解锁入口）、
   回复草稿区（pending_reply 草稿 markdown 预览+去工作台）/执行确认区；
   /inbox 列表卡片增「详情」钻入链接。

## 测试与验证
- tests/test_v26_chain.py（39 项）：工具摘要注入（命中/无 workspace 零变化/
  未沉淀提示）、param_preview 全矩阵（固定值优先/引擎建议次优/实体兜底/
  未取到截断/KB 校验未通过/白名单外）、l3_status 三态、chain_of（BCP 播报
  重解析命中/未知告警码 miss）、E2E pipeline 审计链路（引擎上下文含工具
  知识库摘要 spy 捕获、参数预览 modifyId=引擎建议、报告侧车建议被读取）、
  /inbox/detail 渲染（L1/L2/L3 卡片、参数预览表、复核方法、咨询类无执行链、
  需人工介入横幅含原因、无 run/不存在容错、列表钻入链接）。
- 全量回归 v1-v26（27 个测试文件）全部 exit 0。

## 遗留与下一步
- 批次六（V27 P5 方案草稿沉淀闭环）：引擎 prompt candidate_solution 节点
  （未命中方案时按 solutions schema 产出草稿骨架）→ 详情页「沉淀为方案」
  按钮 → 预览 YAML（enabled: false 写门禁关）→ 复用 /api/solutions/add
  入库 + 审计 + tool_id 存在性校验。
- 待真实验证：真实引擎 run 的执行链卡片渲染（真实 suggestions params 质量
  与来源分布）；BCP 审计播报真实消息的 L1 重解析命中率。

## 批次六（V27）：P5 方案草稿沉淀闭环（Phase 2 收官）

### 交付内容（设计 §4.3）
未命中方案 → 引擎产出 candidate_solution 草稿 → 详情页预览 → 一键入库
（enabled=false 门禁默认关）→ 同码告警下次 L1 命中。草稿只是知识，
不触发任何执行。

### 关键实现
1. 【engine.py】PROMPT_TEMPLATE 输出契约增 candidate_solution 节点
   （code/name/diagnose/steps/actions，执行类且上下文无【沉淀解决方案】
   指令即未命中方案时输出；命中方案或咨询类省略）+ 方案草稿规范
   （强制）：入库默认 enabled=false 不触发执行；动作 type 只允许
   ateye_write/dingtalk_reply，写类须给授权清单真实条目 write_entry_id；
   禁止发明 tool_id（工具未沉淀时省略该字段）。
   _mock_analyze REFUND_FEE_MISMATCH 分支同规则产出草稿（无【沉淀解决方案】
   指令时），命中方案上下文抑制。
2. 【reports.py】报告 JSON 侧车增 candidate_solution（供详情页预览与
   沉淀 API 读源）。
3. 【webapp.py】/inbox/detail L1 未命中段：报告侧车有草稿 → 可折叠
   YAML 预览（强制 enabled: false 展示门禁关）+「沉淀为方案」按钮
   （confirm 后 POST）；无草稿 → 「引擎未产出方案草稿」说明；命中方案
   不出现按钮。新端点 POST /api/inbox/solution_draft：服务端取数
   （客户端只传 msg_id，防粘贴篡改）→ 侧车 candidate_solution 校验
   （code/name 必填、code 大写下划线格式）→ 重复 code 拒绝 →
   动作 tool_id 未在工具 KB 沉淀一律拒绝（防幻觉，提示先 /tools 沉淀；
   无 tool_id 的 write_entry_id-only 动作放行）→ 入库 enabled=False +
   updated_at → _reload + audit("auth","solution_draft_added",code,msg)。
4. 【inbox.py】零改动（chain_of/report 读链路批次五已就绪）。

### 设计落点核验
- 草稿入库不触发执行：入库强制 enabled=false，写门禁须人工在 /solutions
  开启；执行链终检仍走 auth_list（草稿动作未配 tool_id 时不参与 L2 解析）。
- 防幻觉双闸：prompt 规范禁发明 tool_id（产出侧）+ 入库 tool_id 存在性
  校验（沉淀侧）。
- 沉淀闭环：同码告警下次 chain_of L1 直接命中（enabled=false 仍命中
  方案卡片、标注门禁关）；引擎上下文含【沉淀解决方案】指令后不再产出
  草稿（抑制重复沉淀）。

## 测试与验证（批次六）
- tests/test_v27_draft.py（25 项）：prompt 契约（节点+草稿规范）、
  mock 草稿产出/命中抑制/动作无 tool_id、E2E 未命中 run → 侧车
  candidate_solution → 详情页预览（enabled: false）+ 按钮 → API 入库
  （方案库新增门禁关 + 审计 + 闭环 L1 命中 + 详情页转命中态无按钮）、
  重复拒绝、同码新消息引擎不再产草稿（抑制闭环）、tool_id 幻觉拒绝
  （ghost 侧车 fixture）、消息不存在/无 run 拒绝、命中方案消息无按钮。
- 全量回归 v1-v27（28 个测试文件）全部 exit 0。

## 遗留与下一步（批次六）
- 待真实验证：真实引擎 run 的 candidate_solution 质量（code 命名规范、
  write_entry_id 是否真实条目、草稿预览可读性）；真实 BCP 未命中消息的
  沉淀操作走查。
- Phase 3（后续）：收件箱动作区迁移（确认回复/授权执行/忽略/登记需求/
  沉淀方案统一到 /inbox）→ 旧页重定向（/replies→/inbox?state=reply 等）→
  导航收敛「消息中枢」单项。

### 真实数据验证（批次六交付后）
- 真实审计播报消息详情页走查：执行链卡片/未命中 miss 码/引擎未产出草稿
  文案均正常；发现并修复两处真实数据瑕疵（commit a3fdf08）：播报同码多条
  导致 miss 码重复（chain_of 去重）、「命中方案无写类动作」文案误在未
  命中场景渲染（限定 L1 命中）。
- V14 自愈验证：重启时中断的背靠背 run 正确标记 failed「进程重启，执行
  中断（PRD 12.8）」，30 分钟游标回退重分析链路正常，dws 轮询恢复正常。
- 待观察：重启后新未命中告警的真实引擎 run 是否产出合规 candidate_solution
  （code 命名/真实 write_entry_id/详情页草稿预览呈现）。

---

## 批次七（V28）：消息中枢分类边界重优化 + 开发需求意图闸（用户指令 B）

### 背景
用户三条反馈：①钉群 @我 消息被当成私聊展示（/private 页
PRIVATE_FILTER 混含 at_me_direct）；②私聊收件箱与消息中枢边界不清；
③机器猪通知类消息进入开发需求（意图闸缺失）。

### 关键改动
1. 【inbox.py】collect source 边界：group=钉群（at_me+alert）与
   private=一对一单聊（conversation_type='private'）构成两大分类；
   action_href @我闭环态入口改 /inbox?source=group「去钉群分类」；
   新增 private_sessions（自 /private 移植：仅一对一单聊会话聚合，
   待回复/过期/最近结论计数，kw 检索，不加时间窗）。
2. 【webapp.py】/inbox 两大分类：tabs（全部/钉群消息/私聊消息）+
   筛选下拉（钉群（@我+报警）/私聊（一对一）/钉群·仅@我/钉群·仅报警）；
   source=private 渲染会话聚合卡片（紫私聊徽标 + 采集开关 + 清理入口 +
   占用统计，完整移植旧 /private 功能与 JS）；/private 307 重定向到
   /inbox?source=private（旧链接保留）；/private/conv 非一对一私聊会话
   拒绝（引导去钉群分类）；导航去掉独立私聊收件箱入口；PRIVATE_FILTER
   纯化后无引用删除。
3. 【webapp.py】V28 意图闸双闸：/api/dev_request/create 校验报告
   normal is False 且 suggestions 含 action_type=tech_requirement 才
   允许登记（通知类/外部域/无问题一律拒绝）；报警中心「登记为需求」
   按钮仅 eligible run 渲染，否则占位符说明。
4. 【生产库】悬挂 dev_requests 行（机器猪残留 run-e3702a0add80）删除 +
   审计 request_purged_dangling。
5. 【边界设计答复（用户 Q2）】私聊收件箱已并入消息中枢·私聊分类
   （/private 重定向、/private/conv 保留为会话详情钻入页）；@我群消息
   归钉群分类；动作区 Phase 3 统一收敛到 /inbox。

### 测试与验证
- tests/test_v28_boundary.py（31 项）：collect source 过滤矩阵、
  action_href 分类入口、/inbox tabs 与筛选、@我群不进私聊视图、
  /private 307、/private/conv 拒绝钉群会话、导航收敛、dev API 双闸、
  报警中心按钮 gating。
- tests/test_v19_private_inbox.py 更新（50 项）：/private 307 断言、
  会话视图检查改走 /inbox?source=private、@我群不入私聊分类翻转断言。
- tests/test_v20_dev_requests.py 更新（55 项）：fixture 补
  tech_requirement 建议 + 通知类/外部域拒绝闸检查。
- tests/test_v24_inbox.py 更新（58 项）：筛选区新标签 + 私聊页重定向。
- 全量回归 29 个测试文件全部 exit 0。

### 遗留与下一步
- Phase 3（后续批次）：收件箱动作区迁移 → 旧页重定向 → 导航收敛。
- 待真实验证：/inbox?source=group 与 ?source=private 渲染、/private
  重定向、报警中心按钮 gating 真实效果。

### 真实数据验证（批次七交付后，2026-12-21 10:02 重启）
- 重启按用户指令直接中断执行中 run：V14 自愈正确标记 run-211407ffbd0a
  failed「进程重启，执行中断（PRD 12.8）」，26 秒后游标回退自动重分析
  （run-2410e20456cd @10:02:22）。
- /inbox 两大分类真实验证：默认页 tabs（全部/钉群消息/私聊消息）渲染；
  ?source=group 仅钉群消息（改签审计报警群/改签底座质量监控，无私聊）；
  ?source=private 仅一对一单聊会话（报警助手，@我群不在）。
- /private 307 重定向到 /inbox?source=private；/private/conv?sess=答疑群
  正确拒绝（非一对一私聊会话，引导去钉群分类）；私聊:报警助手正常钻入。
- 导航无独立私聊收件箱入口；/dev 页空态（dev_requests=0，机器猪悬挂行
  已清）；报警中心「登记为需求」按钮对 run-155093cb8eed（normal=False +
  tech_requirement 建议）正确渲染，通知类 run 无按钮。
- 拒采审计聚合：未配置群（出海订单监控等）全部按 not_configured 拒绝，
  机器猪误采问题未复发。服务重启后零新增 traceback。

# 交接存档追加（2026-12-21 · V32 审计口径收紧）

## 背景
- 审计表堆至 45 万行，用户明确口径：审计日志只记「对 LocalAgent 的操作有变化影响、
  有利于判断决策、对开发者有取证参考价值」的事件；轮询重试类流水账无意义。
- 三大刷屏源（历史构成 87%）：poll_failed 24.9 万（token 过期后 2 个月里每次重试
  逐条写审计，3 次/轮 × 14s/轮）、modal_reopen 7.7 万（弹窗 20s 节拍循环逐条写）、
  msg_dropped_* 3.7 万（@me 全量订阅逐条拒因）。
- 数据事实由 messages.matched_rule / runs 行承载，审计行本身是冗余复制。

## 已交付（v32 20 项 + 全量 33 个测试文件全绿，服务已重启生效）
1. 【pipeline】13 处流水打点摘除：msg_matched / alert_batched /
   alert_batch_analyzed / msg_dropped_unauthorized / msg_dropped_not_configured /
   msg_skipped_stale / stale_delivery_skipped / duplicate_alert_skipped /
   self_reply_skipped / broadcast_skipped_other_owner / at_me_unrecognized /
   msg_skipped_paused。拒因语义保留在 process() 返回 reason；事实注记保留在
   messages.matched_rule（页面中文样式不变）。
2. 【dingtalk 轮询】采集故障改状态转换式审计：poll_failed 仅进入失败写 1 条、
   恢复写 poll_recovered（含中断时长），中断时长由 err_since 完整还原；
   poll_down_alert 逐次审计移除（断采 5 分钟/10 分钟 toast 提醒保留）；
   3 次快速重试与鉴权看护 on_poll_error 逐次触达不变。
3. 【dingtalk 私聊】private_poll_failed 按「连续失败只记首条」（_priv_err_on
   成功复位）；list-all 混入群聊会话静默丢弃。
4. 【notify】modal_reopen 弹窗节拍审计移除（modal_raised 首次弹起保留）。
5. 【测试】v6/v7/v8/v9/v22/v30 断言口径同步（流水审计断言翻转为不写）；
   新增 test_v32_audit_semantics.py（源码口径 + 运行时零流水审计 + 行为不变）。

## 测试与验证
- 重启后审计动作仅：agent_started / conn_started / stream_consumer_started ×3 /
  auth_checked / pet / menubar——零流水；stream 3 消费者正常（dws_stream）。
- 历史脏数据（45 万行）由用户自行用 /audit 页「全部删除（按当前筛选）」清理，
  此后正常量级预计 <100 条/天。

# 交接存档追加（2026-12-21 · V33 审计契约白名单）
## 背景
- 用户再次收紧口径：「流水账太多开发者根本没办法短时间内去阅读审核，我需要的是
  有价值的审计日志」。V32 是逐个调用点摘除，新增打点仍可能漏进审计表；
  V33 把契约固化到 db 层，从结构上杜绝未来的流水泄漏。

## 契约（固化在 localagent/db.py）
- AUDIT_ACTIONS frozenset 白名单 + db.audit() 入口把关：白名单外动作一律
  静默丢弃，不再落 audit_logs。新增打点必须先对照五类判据进白名单。
- 五类判据（注释写在 AUDIT_ACTIONS 上方）：
  ① 数据变更（谁在什么时候动了什么数据）；
  ② 对外发声（agent 发出的钉群/私聊消息与发送决策）；
  ③ 安全/授权决策（写闸、方案闸、条目、开关、skill 执行授权）；
  ④ 关键故障与恢复（含降级、断采、鉴权异常）；
  ⑤ 生命周期（进程/连接启停）。
- 不落库：流水/遥测类（环境快照、消息路由、弹窗节拍、待确认队列状态、
  例行心跳、消费体启动、意图分类结果、task_success/task_failed）——
  事实由 messages / runs / auth_exec / skill_invocations 等业务表承载。

## 已交付（34 个测试文件全绿 + acceptance 21/21，服务已重启生效）
1. 【db】AUDIT_ACTIONS（约 110 个动作）+ audit() 入口过滤；
   动态名逐一核对：entry_{op} / tool_{action} / mode+"_process_spawned" /
   mode+"_spawn_failed" / write_executed|write_failed / private_collect_* /
   aone_req 四动作（create_requested/created/create_failed/engine_unavailable）/
   用户操作三件套（reanalyze/rerun_submitted/manual_trigger_solution）。
2. 【storage】cleanup_expired 零删除不写审计（实际删除才留痕）。
3. 【测试】新增 test_v33_audit_contract.py（契约级回归：白名单外不落库、
   五类代表动作落库、零删除清理静默）；v3/v4/v6/v16/v23/v31/v32/acceptance
   断言口径同步（流水断言翻转为不写、种子数据改用白名单动作）。
4. 【acceptance 顺手修】写条目 fixture 时间炸弹：auth_list.yaml 的
   flyrp-write-fix-fee expiry='2026-09-30' 已过期导致 B4 失败（存量问题，
   HEAD 上同样失败）；acceptance 复制配置时把 expiry 归一到 2099。

## 测试与验证
- 重启后仅 4 行且全在白名单内：agent_started / conn_started /
  stale_runs_marked_failed / skill_config_warnings（旧代码重启写 13 行，
  其中 10 行是流水）；稳态零流水，conn_state=dws_stream 流消费正常。
- 历史行仍由用户在 /audit 页自行清理（V33 不删数据，只管新写入）。

# 交接存档追加（2026-12-21 · V34 报警中心三项体验修复）
## 背景
用户三项诉求：① P3 分析引擎失败的报警，重试分析不应强制输入意见；
② 出票失败与 no fare 失败的报告混在同一份报告里，是错误的；
③ 分析内容过于简单、没有明确根因与建议解决方案——改签报警要走改签业务分析
skill、退票报警要走退票业务分析 skill 排查后总结提炼结论。

## 已交付（35 个测试文件全绿 + acceptance 21/21，服务已重启生效）
1. 【pipeline 批聚合】聚合键从「群」升级为「群 + 报警家族」（correlate.family_key）：
   同群窗口内出票失败与验价no fare 各开各批、各产独立 run/报告/回复；
   同家族仍合并去刷屏；开批 cooldown 加家族维度（跨家族不误伤、同家族
   flush 后仍被抑制）；_flush/_schedule_flush 键参数同步更名。
2. 【engine 域路由】detect_domain（改签/退票关键词计数，平局不路由）+
   _build_prompt：改签域报警注入「必须优先调用 change-flight-business-analysis
   skill 按流程排查，conclusion 明确根因与影响面、suggestions 给可执行方案」
   强制指令；退票域同理注入 refund-business-analysis；中性文本不注入。
3. 【webapp 报警中心】报警行查询带 r.status：failed / engine_unavailable 的
   P3 引擎失败报警渲染「重试分析」按钮（rerun 按原始报警直跑，零输入）；
   仅正常完成的 run 才保留「重新分析」（prompt 要求补充线索）。
4. 【测试】v9/v10 flush 键适配；新增 test_v34_alert_domain_routing.py
   （24 项：域判定/prompt 注入/批分离/回复不混/cooldown 家族维度/源码接线）。

## 验证
- 全量 35 测试文件 + acceptance 21/21 全绿；重启后 dws_stream 正常、
  报警中心页面按钮正常渲染（重试分析/重新分析并存）。

# 交接存档追加（2026-12-21 · V35 报告主题一致性·一报一题）
## 背景
用户反馈：报警中心点击【报告】跳转的内容与报警不符。自查结论：
链接映射本身正确（alerts.run_id → runs.report_path 一一对应），
V34 也已解决多消息批混题；真正根因在**引擎单消息分析路径**——
「被抑制报警取证」prompt 要求把窗口内"新规则/新指标异常单独列为新
anomaly"，导致一次 no fare 调查把 21 小时前的出票长稳报警等无关报警
抬进 anomalies → 一份报告混多个主题 → 报警行（每 anomaly 一行）
点开的是别的主题的报告。

## 已交付（36 个测试文件全绿 + acceptance 21/21，服务已重启生效）
1. 【engine b 款收紧】被抑制报警取证：不同根因的新规则/新指标异常
   严禁写入 anomalies，只进 evidence 记「窗口内旁路发现：xxx，独立问题
   未深入分析，待其自身报警触发时单独分析」；同根因仍合并计为同一问题。
2. 【engine 一报一题】新增「异常明细规范（强制，一报一题）」段落：
   anomalies 只收录与主报警同根因/同次调查直接相关的问题；独立问题、
   窗口内其他规则的持续报警、无关伴生异常一律进 evidence 标注旁路发现。
   报警中心每条报警与其报告主题一一对应。
3. 【测试】新增 test_v35_report_topic_integrity.py（8 项：prompt 契约
   断言 + 运行时契约「每条报警摘要必须出现在其 run 报告的异常明细中」）。

## 验证与遗留
- 全量 36 测试文件 + acceptance 21/21 全绿；重启后 dws_stream 正常。
- 存量混题报警/报告（修复前生成，如出票报警行指向 no fare 报告）是
  历史数据，由用户在报警中心自行 忽略/确认 清理；新分析受一报一题约束。

# 交接存档追加（2026-12-22 · V36 一报警数据一报告 + 报告内容重构）
## 背景
用户两条明确契约：
① 「一个报警数据对应一个报告」：同一条订单触发的 N 条报警，去重后算一条报警数据
   → 只对应一次分析、一份报告；不得与其他报警数据的报告混淆。
② 报告内容重构：结论/建议可精简，但问题分析的实质内容必须写出来供开发者审核；
   【排查证据】全是执行动作对审核无帮助，降级为压缩执行记录。
（V35 的 report topic 修复只堵了「引擎旁路发现」路径；同家族不同订单仍会混批
（family 批键不带订单维度），且每 anomaly 一行报警造成一行多报告的观感错位。）

## 已交付（37 个测试文件全绿 + acceptance 21/21，服务已重启生效）
1. 【matcher】alert_oid_of：提取报警业务身份（Sunfire 摘要行 [业务id,错误码]
   → URL 业务id 参数 → 泛化订单号）；parse_sunfire_alert 增加 oid 字段。
2. 【pipeline 批聚合】批键 = 群 + 报警数据身份（oid 优先，无 oid 聚合型报警退回
   家族维度）：同订单多规则报警同批一个 run；不同订单绝不混报告；
   开批 cooldown 带 oid 维度。
3. 【pipeline 跨窗去重】runs.alert_oid 落库（迁移+索引）；同订单重复报警在
   notify.dedup_minutes（默认 240 分钟）窗口内归并进既有 run（running/success），
   消息 matched_rule=duplicate_alert 挂既有 run、审计 alert_merged，不重析；
   上次分析失败照常重新分析。旧「同家族+同预警时间」去重仅对无 oid 报警生效。
4. 【notify】raise_alerts 一报警数据一行：严重级取批内最高、摘要串联全部异常、
   detail 合并——报警行与其报告 1:1。
5. 【engine】输出契约新增 analysis（问题分析正文：①现象②关键事实③根因链
   ④责任域判定⑤排除项，报告主体）；evidence finding 降为一句话结果（≤60字）；
   一报一题明确到报警数据口径（同规则不同订单 = 其他报警数据，只进 evidence
   旁路发现）；mock 各分支产出 analysis。
6. 【reports/render】报告结构：结论 / 问题分析 / 异常明细 / 建议动作 /
   排查执行记录（原排查过程与证据）/ 审计摘要；渲染层新增问题分析卡片；
   引擎未输出 analysis 时以证据行兜底展示；旧报告（排查过程与证据标题）仍可解析。
7. 【测试】新增 test_v36_alert_data_dedup.py（33 项）；v2/v9/v10/v34 按
   新契约翻转断言（同订单并批、跨窗归并、不同订单开新批不误伤、
   排查执行记录标题、问题分析渲染）。

## 验证与遗留
- 全量 37 测试文件 + acceptance 21/21 全绿；重启后 dws_stream 正常；
  /alerts 页面渲染正常（重试分析/重新分析并存）。
- run-98ff6385b7aa 为重启时在途批任务中断（stale_runs_marked_failed），
  报警中心可用「重试分析」重跑。
- 存量混题报警行（V36 前生成，一行一 anomaly）为历史数据，由用户自行
  忽略/确认清理；新数据按一报警数据一行落库。
- 已知取舍：短窗内不同订单的爆发（如 42 个订单）会各自开批、各自分析
  （串行 worker 排队），符合用户「一报警数据一报告」模型；量大时如需限流
  再加并发上限。

# 交接存档追加（2026-12-24 · V39 采集/落库与分析解耦）
## 背景
事故：串行 worker 被一次 58 分钟引擎分析占用（21:18→22:16），期间新到消息只进
asyncio.Queue 不落库，消息中枢「失明」；30 分钟引擎超时也因主循环同步阻塞未触发。
用户选定修复方向：**采集/落库与分析解耦**——消息在采集（enqueue）时先落库，
worker 再忙中枢也实时可见。

## 已交付（37 个测试文件全绿 + 新增 test_v37 14 项）
1. 【pipeline enqueue】采集即落库（最小行）：matched_rule/run_id/matched_entry_id
   留空（中枢推导「待分析」）、received_at 取真实到达时刻；flush 标记与
   自回复回声（"LocalAgent 分析结论"开头）不落库；落库失败降级为只入队
   （process 兜底插入），采集侧不丢消息。
2. 【pipeline _mark_msg】process 阶段统一回写：原 12 处 INSERT messages 全部改为
   UPDATE（仅回写路由/分析列，received_at 不覆盖）；行不存在（直调 process 的
   模拟注入/测试合成消息）时兜底补插完整行（含会话字段），process 保持独立可用。
   新增 _conv_fields 统一会话字段口径（私聊带 conv_id，群聊按 groups 反查）。
3. 【pipeline 早退分支注记】tasks_paused / non_at_me_silent / no_read_entry /
   not_configured / no_match 原先不落库直接丢弃，现回写注记 rule（中枢可见
   「已忽略」）；self_reply 分支保持双侧零落库（降噪契约）。
4. 【inbox SKIP_RULES】上述 5 个新注记规则加入跳过集合，run 为空时推导
   「已忽略」而非长期顶着「待分析」；webapp _rule_style 补全对应文案。
5. 【测试】新增 test_v39_collect_persist.py（14 项）：worker 忙时落库可见、
   分析回写 run_id、received_at 不覆盖、跳过规则回写、兜底插入、回声不落库、
   flush 透传、私聊会话字段、derive_state 新契约、listen_all 关闭注记；
   test_v2 「开关关闭：非@我不入库」按新契约翻转为「带注记入库不开 run」。

## 行为变化说明（相对 V36）
- 消息不再「分析后才可见」：enqueue 即入 messages 表。listen_all=true 下
  非报警闲聊会以 no_match 注记落库（已忽略），量级由 3 天清理兜底。
- 采集侧 DB 去重即刻生效：重复流事件在 enqueue 落库后即被 _dispatch_event
  的 DB 检查拦下（原先是分析后才可见去重）。
- worker 崩溃/重启时批窗口内消息不再消失，以 NULL 规则行留存为「待分析」。
- _poll_private 的 hits 计数在 V9 切换 enqueue 时即已失效（返回 None），
  dws_last_hit 不含私聊命中——遗留，非本次回归。

## 验证
- 37 个测试文件全绿（含 acceptance 不变）；本次未重启服务，
  生效需 `bash scripts/stop.sh && bash scripts/start.sh`。

## 遗留（本次未做，另立任务）
- 30 分钟引擎超时未生效的根因（主循环同步阻塞点）未定位——解耦后
  中枢失明已消除，但 worker 卡死仍会拖慢分析吞吐。
- 建议后续：stale running run 看门狗、alert_oid 从分析 summary 回填。

# 交接存档追加（2026-12-25 · V40 十分钟 SLA 提效包）

## 背景
用户报告：预订指标报警（改签底座质量监控群）采集后半小时无分析结果。
诊断出三层叠加延迟（以 12-25 09:05 报警为例，实际 28 分钟产出报告）：
① 串行 worker 排队：前一分析未结束时后续报警全部排队（当日 09:09 报警
   排队 24 分钟）；② 聚合窗口从 dequeue 起算，排队时间叠加进窗口；
③ 引擎探索式分析 7-58 分钟（中位 16），每条报警从零探索取证路径。
用户拍板：**并发 2 路**、**聚合窗口 5→2 分钟**，SLA 目标采集→报告 ≤10 分钟，
且重复性报警须沉淀分析方案优先复用。

## 已交付（39 个测试套件全绿，新增 test_v40 24 项）
1. 【pipeline worker defer】路由与分析解耦：worker 仍串行消费（守卫/去重判定
   有序），process(defer=True) 完成路由/落库/开批即返回，引擎分析经
   _execute_analysis 提交有界并发池（信号量 notify.max_concurrent_analyses，
   默认 2）；直调 process（测试/模拟注入/rerun）保持同步等待语义。
   _analyze_items 拆为同步准备段（run 插入+回写+上下文+方案命中）与可并发
   执行段（引擎+报告+回复）；defer 任务未捕获异常兜底置 failed 不悬挂。
2. 【聚合窗口到达时刻起算】enqueue 给消息定格 arrived_at；process 开批时
   剩余窗口 = agg_min -（now - 首条到达时刻），排队超窗开批即冲刷（剩余 0），
   排队时间不再吃窗口。agent.yaml aggregate_minutes 5→2。
3. 【分析方案沉淀与复用（analysis_playbooks 表）】
   - 签名 matcher.alert_signature：报警规则名（监控项+指标行）+摘要错误码细分
     （rule:X|err:C-1-6007）；无规则名（非 Sunfire）不沉淀不复用。
   - 沉淀 _sediment_playbook：run 成功且结论确定（非 normal、非归因待定、
     无不确定表述）自动落库根因+已验证排查路径（evidence）+skills_used；
     同签名再沉淀以最新 run 覆盖，hits 复用计数保留。
   - 复用 _find_playbook/_render_playbook：同类报警命中时注入引擎上下文
     「沉淀分析方案」，要求按历史路径快速核验、证据一致按历史结论快速出报告、
     发现差异立即放弃沉淀路径回标准全面分析——质量不降级（仍须本次取证）。
     hits+1、审计 playbook_reused、报告头部与 JSON 侧车标注「沉淀复用」。
4. 【db】SCHEMA 增 analysis_playbooks；AUDIT_ACTIONS 增 playbook_saved/
   playbook_reused（数据变更类）。【reports】TPL 头部增沉淀复用行、JSON 侧车
   增 playbook 字段。
5. 【测试】test_v40_sla_efficiency.py 24 项：签名、沉淀门禁（normal/疑似/
   归因待定/无规则名不沉淀）、复用注入+hits+审计+报告标注、窗口到达折算
   （新鲜≈全窗/超窗=0/中途折算）、worker 不被引擎占住、并发峰值=2 且可配
   （max=1 退化为串行）、直调同步语义；test_v39 slow_process 签名适配
   worker 新调用契约（defer 参数）。

## 行为变化说明（相对 V39）
- worker 不再被引擎长分析占住：排队消息毫秒级路由落库开 run（running 态
  即可见），引擎执行最多 2 路并发（2 个 qodercli 子进程，CPU/内存约翻倍，
  用户已确认）；第 3 个起在信号量上排队（FIFO）。
- 直调 process（模拟注入/rerun/测试）与 worker 路径共用并发闸：两个 worker
  分析在跑时，手动触发的分析会等 permit（原先可与 worker 并行，现为有界）。
- 聚合窗口 2 分钟：2 分钟后才到的同报警尾巴按 V36 oid 归并挂既有 run，
  不再并入同一份报告（用户已确认取舍）。
- 同类报警（同规则+同错误码）成功分析后自动沉淀；下次命中注入历史根因
  与排查路径。引擎仍须用本次 trace/订单重新取证，不允许直接抄历史结论。

## 验证
- 39 个测试套件全绿（含新增 test_v40 24 项）。
- 生效需重启：`bash scripts/stop.sh && bash scripts/start.sh`（重启前确认
  无 in-flight run：SELECT run_id FROM runs WHERE status='running'）。

## 遗留（本次未做，另立任务）
- 引擎单次分析 7-58 分钟的绝对时长未根治：沉淀方案复用是主要提速手段，
  首次出现的报警仍可能超 10 分钟 SLA（探索式取证是质量底线，属已知取舍）。
- stale running run 看门狗、alert_oid 回填、_poll_private hits 计数失效，
  仍沿用 V39 遗留记录。
- 沉淀方案无过期/失效机制：根因修复上线后历史方案可能过期误导——引擎侧
  已要求「发现差异立即放弃沉淀路径」兜底，如需主动失效可在表上加
  last_used_at 窗口清理。
