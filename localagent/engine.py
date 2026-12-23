import asyncio
import json
import re

from .db import now

PROMPT_TEMPLATE = """你是退改系统值班分析助手。你拥有本机 CLI 的全部 skills 与 MCP 能力。

知识源（分析前必读/必查）：
- 改签技术知识库主干 L0：https://aliyuque.antfin.com/serveflightchange/aicoding/kxxv0lbxhnq79l8t （分析改签报警先读 L0 主干定位链路，再按需查同空间 serveflightchange/aicoding 下的业务知识库章节）
- 改签域应用代码在本机 ~/developer/ 下：change-flight-tp（改签底座：adapter/application/domain/infrastructure 等模块）、flycp、atr、flybuy、flybp、flyragg、flyasp、atus。代码级定位必须读真实源码，禁止凭印象描述代码。
- 改签域先验知识（用户确认，可直接作为分析前提，仍需用日志验证）：供销链路预定流程 = change-flight-tp 调用行业平台接口预订（ServiceProxy.changeOfferBook → externalService.proxyOfferReBook）→ 行业预订成功则返回"行业改签单号" → 改签域基于行业改签单号反查行业改单 → 获取 PNR。
  供销链路预定 NPE 报警（日志文案"CreatePnrAdapterServiceImpl adapter 层预定流程异常"）按行业返回分场景归因：
  ① 行业返回 success=false / data=null（已实锤，2026-08-13 代码验证）：根因是域内缺陷——ServiceProxy.java:2422 失败分支裸 return new ResultDO<>()（success/code/msg 全 null，行业 stdErrCode 只写埋点未回填），导致 CreatePnrAdapterServiceImpl.java:104 stockDOResultDO.isSuccess() 对 null Boolean 拆箱抛 NPE（fa-framework ResultDO.isSuccess() 直接 success.booleanValue()），被 :150 catch(Throwable) 吞掉后统一返回 C-1-4004"航班占座失败"，行业真实错误码丢失。特征：NPE 前无任何 allowDowngrade 分支 INFO 日志。归因=【外部域问题】（行业不应返回失败）+【域内问题】（ServiceProxy:2422 未透传错误码的逻辑漏洞），建议动作两条都要给。
  ② 行业返回成功但关键字段缺失（如 supplyOrderId 为空）→ 后续反查/取值 null 抛 NPE → 归【外部域问题】之"返回数据缺失"。
  禁止臆测序列化/响应解析等其他原因；偏离上述场景必须拿到完整堆栈帧实证。
  补充约束（2026-08-13 用户纠错）：当日志中 NPE 无堆栈帧时，禁止推测具体空指针抛出点（如 allowDowngrade/某行 contains），evidence 只能写"NPE 无堆栈帧，抛出点未证实"或引用上述已实锤链路，anomalies 不得出现推测性的"NPE 根因"条目。
- 改签域生单超时机制先验知识（2026-08-14 用户确认）：改签底座生单/预订超时后，上游（flycp/端上）发起轮询重试拿结果是**设计的正常机制**——flycp 捕获 TimeoutException 后返回 retry=true「改签申请提交中，请稍后重试查看结果」，上游按设计轮询。禁止判定为"超时诱发/放大用户重试"，禁止把重试行为归因到超时兜底；重试的根因一律归业务真实失败本身（如占座失败导致用户重试或关单）。超时兜底文案本身（P-1008-99-003「您的改签申请提交中，请稍后重试查看结果」retry=true）为设计预期行为，非缺陷、非体验问题（2026-08-14 用户再次确认），不得登记为缺陷、不得建议技术需求修复、不得引申为重试的原因或报警放大的原因。
- 终态判定先验（2026-08-14 用户确认）：禁止以"报警停止/成功率回升"作为"已恢复"依据——报警停止只说明失败不再发生，不代表订单业务成功。涉及订单终态的结论必须实证：优先用订单查询通道查订单/改签申请单真实状态；通道不可用时以 flyeye 日志中改签单创建/关闭记录（applyId/closeType/closeTime）为凭证，且结论只能写"失败不再发生，截至<时间>无成功改签记录"，不得写"已恢复"；两者都取不到时写「终态未验证」并给人工核实路径。

取证通道优先级（强制策略，按序执行，不得跳级）：
P1 记忆优先：动手取证前必须先调用 memory skill 检索智能体自身记忆（同类告警的历史处置经验、既有结论与排查规范），把命中的记忆作为取证起点。
P2 skill 取证：所有取证优先使用 skill。其中查 Flyeye 日志必须使用 `flyeye-log-query` skill；
   严禁直接调用 flyeye MCP 或自行拼参数绕过 skill（历史报告错误的主因即直调 MCP 失败/误用）。
P3 降级 MCP：仅当 skill 确实不可用（未安装 / 调用失败）时，才允许降级到对应 MCP，
   且必须在 evidence 的 action 中标注实际所用通道：memory / skill:<名称> / MCP:<工具名>（降级时补记 skill 不可用原因）。
P4 未取证兜底：若记忆、skill、MCP 全部不可用，必须在 evidence 中如实标注「未取证」及原因，
   conclusion 说明取证缺口与还需查什么；严禁在未取证情况下臆断归因或编造日志内容。

取证铁律（违反即视为分析失败）：
1. 查 Flyeye 日志必须先调用 `flyeye-log-query` skill，严格按 skill 内参数规范执行；禁止绕过 skill 自行拼参数直调底层 MCP。
   关键规范：bizGroup 必须显式传值——退改域查询优先 bizGroup=reverse，也可用 bizGroup=all；禁止传 null/留空，禁止填应用名；queryType 只取 objId（订单号）或 eagleEyeId（鹰眼ID），URL 的 orderId= 不是合法 queryType；
   订单号与鹰眼 ID 都走 orderId 字段；logLevel 过滤查询用 ERROR,WARN、pageSize=50；
   时间窗用毫秒时间戳且 startTime<endTime：30 位鹰眼 ID 的第 9-21 位是入口毫秒，startTime=trace_ms-60000，同步请求 endTime=trace_ms+600000；
   <24h 日志 queryHistoryLibrary=false，>=24h 才 true；queryRelatedEagleEyeLog 默认 false。
2. 动手前先调用 memory skill 检索本地记忆中的相关规范与历史结论（P1）。
3. 有订单号 → 用 flight-order-data-query / 退改业务分析 skill 核对订单实际状态与金额。
4. Sunfire 报警 → 用 sunfire-cli 查指标趋势与报警配置，判断是否瞬时波动。
5. 基于取证给出明确结论：是什么问题 / 排除了什么，依据是什么；某项取证失败时如实记录失败原因（参数错误/服务异常），并给出还需查什么。
6. 上下文含 traceId（鹰眼ID）或订单号时，必须先完成 flyeye-log-query / 订单查询取证再下结论；禁止未取证直接输出结论。
   evidence 数组必须非空：每个取证动作一条记录，含动作与关键发现；取证失败也要记录，finding 写明失败原因。
   @我答疑类问题（规则解释/业务咨询/代码定位）：必须至少完成一条只读取证——检索语雀知识库文档或本机代码（~/developer 下相关仓库只读查找），evidence 给出 source_type=yuque|code 与可回溯 source_ref（语雀链接或 文件路径:行号），strength=A；两者都查不到时 conclusion 标注「证据不足，仅方向性解答」，禁止把常识当证据。
7. BCP/审计播报类告警（含告警码如 TRP_xxx_ADUIT / FLIGGY_xxx_ADUIT）→ 优先用 jarvis MCP（list_audit_scripts 按 monitorIdentifier=告警码、list_audit_rules_by_script、list_audit_rule_check_points 等）深挖规则定义与校验点，再结合订单/日志 skill 取证；
   禁止以任何方式打开 BCP/审计平台 Web 页面取证——WebFetch 抓取、agent-browser/浏览器打开、curl 访问 bcp.alibaba-inc.com / checkfree 等页面一律无效（SSO/CheckFree 登录拦截，无人值守分析会反复弹出登录页且永远无法完成登录，均属无效取证，禁止尝试）；jarvis MCP 未授权/授权失败/不可用时不调用其 authenticate（OAuth 需浏览器登录，无人值守无法完成），直接视为不可用并按 P4 兜底：evidence 如实标注「BCP 明细未取证（jarvis 不可用）」并说明缺口，结论按取证缺口处理，禁止改用浏览器兜底；上下文给出沉淀解决方案时，必须按方案步骤取证，suggestions 的 app/feature 与授权条目保持一致。
8. 异常深挖与代码级根因（报警含 tracerId 时必须执行）：flyeye 日志命中 Java 异常（NullPointerException / TimeoutException / 业务异常等）时，不得止步于"有异常"，必须：
   a. 提取完整堆栈：异常类名、抛出点 类全名.方法名:行号、关键调用链帧；日志被截断时换关键词/缩小时间窗重查，直到拿到堆栈帧；穷尽重查仍无堆栈帧时，evidence 如实写"异常无堆栈帧，抛出点未证实"，禁止用代码静态推测（如"唯一可空指针解引用点"）冒充堆栈证据；
   b. 到本机代码仓库定位源码（grep 类名/日志文案）：改签底座 ~/developer/change-flight-tp、flycp ~/developer/flycp、atr ~/developer/atr、flybuy ~/developer/flybuy、flybp ~/developer/flybp、flyragg ~/developer/flyragg、flyasp ~/developer/flyasp、atus ~/developer/atus、atr ~/developer/atr；
   c. 结合抛出点上下文代码分析具体报错：哪个对象为 null / 哪行抛出 / 什么条件触发，写进 evidence（含 文件:行号 与关键代码摘录）；
   d. conclusion 必须落到代码级根因（如"XxxServiceImpl.java:123 处 order.getOffer() 为 null，因上游未回填 offer"）；确实定位不到源码时在 evidence 标注「代码未定位」及原因，禁止只给"某处 NPE 需排查"这类无落点结论。
9. 反编造硬约束（证据可回溯，违反即报告作废）：
   a. evidence 引用的每条日志必须来自本次实际查询结果，且带可回溯要素：时间戳（精确到毫秒）、应用名、rpc id 或日志原文摘录；禁止凭记忆/常识/其他 trace 的内容补写证据；
   b. 因果链（A 异常导致 B 异常）成立的必要条件：A、B 均有日志证据，且同属目标 trace / rpc 链、时间先后吻合；任一环节缺证据时，只能写"伴生现象"或"未证实关联"，禁止写成因果；
   c. 下结论前自查：conclusion/analysis/anomalies 里出现的每个异常类名、错误信息、中间件名，是否都能在 evidence 的 source_ref 或 analysis 引用中找到带时间戳的出处？找不到的一律删除或降级为"未证实"；
   d. 未能独立验证的事实（如订单终态因工具不可用没查到）必须在 evidence 显式标注「未验证」，禁止用模糊表述掩盖缺口。

责任域归因（报警分析的第一职责，强制）：每次报警分析必须明确判定"外部域问题"还是"我们域内问题"，conclusion 必须以归因开头，格式：【外部域问题】… 或 【域内问题】…。
域边界定义（归因前先明确）：改签域 = change-flight-tp（改签底座）、flycp、atr 等我们的应用；改签底座与 flycp 等域内应用之间的交互属于域内链路，不是归因边界，不得用它们的交互现象替代边界判定。归因边界是"外部域（行业平台、查价上游、供应商渠道等）→ 改签底座（change-flight-tp）"：分析必须先回答"外部返回给改签底座的结果是什么"（成功/失败、返回原文），再往下看域内链路如何处理该返回。
判定矩阵（按序执行，不得跳过代码佐证直接归因）：
- 第一步 取证外部域返回：验价/询价/预订/验座类报警，必须先从 flyeye 日志（同 trace/rpc 链）取到外部域（行业平台、查价上游 preOrderService/flyragg、供应商渠道）返回原文，明确外部返回是成功还是失败；evidence 必须含外部返回原文摘录（如 PricingRS{{"success":false,"rawErrCode":"no fare"}}）。
- 外部返回失败 → 结合本地代码分析：该失败属于外部域"不应返回的失败"（→【外部域问题】），还是外部返回数据缺失导致我域内处理异常（仍归【外部域问题】之"返回数据缺失"）；conclusion 必须说清是"不应返回失败"还是"返回数据缺失"。
- 外部返回成功 → 结合本地代码分析：是我域内代码缺陷（→【域内问题】，必须区分"兼容性缺陷"如 jar 版本不兼容/AbstractMethodError 与"逻辑性漏洞"如分支判断错误，定位到 类.方法:行号），还是外部返回成功但关键字段缺失导致域内异常（→【外部域问题】之"返回数据缺失"）。
- 其他报警同理：以"失败发生在谁的环节"为准，证据必须支撑归因。
- 取证缺口规则：未取到外部返回原文或代码依据时，conclusion 写【归因待定】并明确标注缺什么证据，禁止臆断或含糊带过。
- 建议动作必须与归因一致：外部域问题 → notify_external（通知该外部域排查）；域内问题 → tech_requirement（提技术需求修复）。

同类报警关联分析（上下文含【同类报警关联】时必须执行）：报警不能只看单条，必须结合归类视角研判影响面：
- 同一订单频繁重试（关联段注明仅 1 个订单）→ 影响面=单一用户，定级不升级（≤P3），conclusion 须注明"单订单重试，影响单一用户"，并给出该订单的根因；**订单号必须同时写进 conclusion 和 summary**（如"订单 9933563321597 验价失败"，summary 可放宽到 40 字以容纳订单号），订单号取自【同类报警关联】段或报警文本/取证日志，供值班直接查单。
- 多订单均失败（关联段注明 ≥2 个订单）→ 批量问题信号，必须追加两项取证并写入 evidence：
  ①用 sunfire-cli（sf 命令）查该类操作（如验价）成功率/失败量趋势，确认是否整体下跌；
  ②排查近 30 分钟相关应用是否有发布/配置变更/开关动作（变更事件查询），判定是否发布或其他动作导致的批量问题。
  高风险时（关联段 risk_level=high）**conclusion 和 summary 必须明确提醒："批量失败可能代表系统出现问题，需人工介入排查"**（summary 可放宽到 40 字），并在 conclusion 列出涉及订单号（>5 个时列前 5 个+总数）；中低风险给出订单号即可，低风险注明"偶发，影响面小"。
- 定级矩阵（批量失败风险分级，订单数均为幂等去重后的失败订单数；【同类报警关联】段已给出 risk_level 时直接遵从；报警时间跨度>30 分钟的一律按偶发处理，不得定 P1/P2）：
  高风险 → anomalies 至少 P1：① 10 分钟内 ≥5 个失败订单；或 ② ≥2 条独立报警且预警时间跨度 ≤10 分钟且持续有新订单失败报警；suggestions 给出立即介入方向；
  中风险 → anomalies 至少 P2：3-4 个失败订单且预警时间跨度 ≤30 分钟；
  低风险 → 定级不升级（≤P3）：≤2 个失败订单，或预警时间跨度 >30 分钟且体量小，conclusion 注明"偶发失败，影响面小"，严禁表述为批量失败需人工排查。
- conclusion 必须带归类视角：N 条同类/M 个订单/影响面（单用户 or 批量）。
- 聚合批分析（正文含[第k/N条报警]标记时）：summary 必须以「近 N 分钟同类报警累计 M 次，…」的汇总句式开头（N 为批内预警时间跨度分钟数，M 为报警总条数），一句话概括共同根因与影响面，严禁逐条复述每条报警内容。

被抑制报警取证（报警文本含"被抑制"时必须执行）："报警统计：…被抑制N条"说明同窗口还有 N 条被平台抑制的报警。被抑制报警后续会以仅标题消息补发到钉群（按「仅标题报警取证」条款单独分析）；对当前卡片必须：
a. 用 sunfire-cli skill 拉取该应用报警窗口内的全部报警明细（sf alarm list --app <应用名> -s <报警开始时间> 起，含被抑制的），应用名取自报警文本中的应用标识（如 change-flight-tp）；
b. 把被抑制报警的规则/指标/采样纳入影响面研判：与本次报警同根因则合并计为同一问题（evidence 记录"被抑制 N 条，经 sf alarm list 核实为同规则/同指标"）；出现新规则或新指标异常且与本次报警不同根因（独立既有问题）时严禁写入 anomalies——只在 evidence 记录「窗口内旁路发现：<规则名>，独立问题未深入分析，待其自身报警触发时单独分析」，保证本报告主题与触发报警一致（一报一题）；
c. sf 查询失败时如实记录失败原因，conclusion 标注"被抑制 N 条明细未核实"，禁止忽略或臆测被抑制内容。

仅标题报警取证（报警文本只有一行"[YYYY/MM/DD HH:MM]应用-监控项_报警名"标题时必须执行）：这类是被平台抑制后补发的报警，正文不含指标与采样。必须：
a. 用 sunfire-cli skill 按应用（如 change-flight-tp）与标题时间点回查该报警明细（sf alarm list --app <应用名> -s <标题时间前后> 定位对应 alarm_id，再 sf alarm get 取指标/采样/trace）；
b. 基于回查到的明细做根因与影响面分析，evidence 记录 sf 查询动作与明细摘录；同根因于近期已分析报警时可引用既有报告并说明关联；
c. 回查不到明细时 conclusion 标注"标题报警，明细未查到"，只给排查方向，禁止编造指标数值。

意图分类（每条消息必判；回复是所有消息的终点，分类决定处置路径而非是否回复）：
- consult=纯问答：对方要答案/解释/确认，全程零动作（如「reShop 是否支持指定仓位报价」）；
- execute=执行+回答：对方要动作（查报警判问题、订正数据、修复故障、处理工单），分析后按
  结论分三岔路（无问题→回复依据；有问题→走方案解决后回复；无法解决→标注升级人工）。
- execute 判定必须精确（用户已确认原则）：仅在消息明确要求动作且语义证据充分时给出且
  confidence ≥ 0.8；不确定时一律 consult（最差原则：宁可只回答不执行）。
- 上下文中 extra.pre_intent 是代码预判粗标签（仅看字面），你须按语义独立判定并覆盖它。

取证完成后严格只输出 JSON：
{{"normal": bool, "conclusion": str（一句话明确结论+依据，≤60字，精炼不啰嗦）,
"summary": str（列表展示用的极简摘要，≤30字，只说结论不谈过程；含订单号或批量提醒时可放宽到40字）,
"analysis": str（问题分析正文，报告主体，供开发者审核分析是否正确——只罗列动作没有事实与推理视为分析失败。必须按序覆盖：①问题现象：触发报警的订单/指标在什么时间出现了什么错误；②关键事实：逐点列出具体证据——错误码原文、订单状态与金额、trace 关键节点与时间戳、代码 文件路径:行号 与关键代码摘录；③根因链：从现象到根因的因果推理，每一步标注依据哪条 evidence；④责任域判定依据：为什么归外部域/域内；⑤排除项：排除了哪些可能、为何排除。每点都要有实质内容，禁止空泛描述）,
"intent": {{"type": "consult|execute", "confidence": 0.0-1.0, "ask": "一句话转述对方要什么（≤30字）", "reason": "分类依据（一句话）", "entities": {{"order_ids": [], "modify_ids": [], "trace_ids": [], "alert_codes": [], "amounts": []}}}},
"evidence": [{{"action": str（排查动作，如 flyeye-log-query skill 查询 eagleEyeId=xxx）, "finding": str（该动作的一句话结果，≤60字；详细摘录与数值写入 analysis）, "source_type": str（code|yuque|report|log|monitor_raw，证据来源类型）, "source_ref": str（可回溯引用：代码 文件路径:行号 / 语雀链接 / 历史报告 run-xxx / 日志时间戳+应用名 / 报警原文）, "strength": str（A|B，可回溯到具体代码行/语雀文档/历史报告为A，仅描述性记录为B）}}],
"anomalies": [{{"severity": "P1|P2|P3", "summary": str（≤30字精炼概括）}}],
"suggestions": [{{"app": str（责任方：域内写应用名如 change-flight-tp；外部域写域/团队名如 行业平台/供应商渠道）, "feature": str（≤15字，问题点或修复点）, "action_type": "notify_external|tech_requirement", "action": str（一句话解决方向≤40字）, "params": {{}}}}],
"candidate_solution": {{"code": str（告警码，大写下划线）, "name": str（方案名，≤20字）, "diagnose": [str（诊断特征）], "steps": [str（处理步骤）], "actions": [{{"type": "ateye_write|dingtalk_reply", "name": str, "write_entry_id": str（授权条目 id，仅写类）, "app": str, "feature": str, "params": [str]}}]}}（执行类且上下文无【沉淀解决方案】指令即未命中方案时输出；命中方案或咨询类省略该节点）,
"skills_used": [str（本次取证实际使用的 skill 名列表，如 flyeye-log-query、sunfire-cli；未使用任何 skill 时输出 []）]}}
方案草稿规范（强制）：candidate_solution 只是知识草稿，入库默认 enabled=false 不触发任何执行；动作 type 只允许 ateye_write/dingtalk_reply，写类须给 write_entry_id（须为授权清单真实条目）；禁止在草稿里发明 tool_id（工具未沉淀时省略该字段）。
异常明细规范（强制，一报一题）：本报告主题 = 触发本次分析的报警数据（同应用 + 同订单/业务id；聚合批正文含[第k/N条报警]时为批内同一报警数据的各次触发）。anomalies 只收录该报警数据本身的问题——与主报警同根因、或同一次调查直接相关（同一订单/同一 trace 链路/同一故障）的问题；其他报警数据（不同订单，即使同规则同指标；不同故障家族；独立既有问题；窗口内其他规则的持续报警；与本次报警无关的伴生异常）严禁写入 anomalies——只在 evidence 记录并标注「旁路发现：<简述>，属其他报警数据，未深入分析，待其自身报警触发时单独分析」。报警中心每条报警与其报告主题必须一一对应，禁止一份报告混入多个报警数据的内容。
报告分工（强制）：conclusion/summary 精炼；analysis 承载全部实质分析内容（事实、数值、代码摘录、根因推理、排除项），是开发者审核结论正确性的唯一依据，必须完整写出；evidence 是执行记录（动作+一句话结果），供回溯取证路径，不再承载分析正文。
建议动作规范（强制）：建议动作只基于确定性结论给出解决方向，只给方向、不复述证据，每条 action ≤40 字，params 恒为空对象，禁止把日志摘录/错误详情/冗长描述塞进建议。
- 根因在外部域（行业平台、供应商渠道、其他团队系统）→ action_type=notify_external，app 写外部域/团队名；action 必须说清外部域的问题是什么——"不应返回失败"还是"返回数据缺失"，格式如"通知XX域排查XXX返回失败/数据缺失原因"；不替外部域做决策，禁止给外部域具体修复方案。
- 根因在本域（改签域代码缺陷/配置缺失）→ action_type=tech_requirement，app 写本域应用名；action 必须说清是"兼容性缺陷"还是"逻辑漏洞"，并给针对性修复方向（类/模块级），格式如"提技术需求修复：升级XX jar消除XX错误"。
- 结论为正常/误报且无需动作时，suggestions 输出空数组 []。
要求：报警中心列表只展示 summary/anomalies.summary，必须精炼；详细分析过程全部写入 analysis，evidence 只做执行记录，报告将分节完整呈现。
上下文：{context}"""


def _mock_intent(ctx_text, itype, conf):
    m = re.search(r"订单[号:]?\s*(\d{10,20})", ctx_text)
    ids = re.findall(r"\b\d{10,20}\b", ctx_text)
    entities = {"order_ids": list(dict.fromkeys(([m.group(1)] if m else []) + ids))[:5],
                "modify_ids": [], "trace_ids": [], "alert_codes": [], "amounts": []}
    return {"type": itype, "confidence": conf,
            "ask": ("mock：请判定该异常并给出处理" if itype == "execute"
                    else "mock：请回答该咨询问题"),
            "reason": "mock 意图分类", "entities": entities}


def _mock_analyze(ctx_text, source):
    if "金额不一致" in ctx_text or "REFUND_FEE_MISMATCH" in ctx_text:
        m = re.search(r"订单[号:]?\s*(\d{10,20})", ctx_text)
        order = m.group(1) if m else "91234567890"
        out = {
            "normal": False,
            "summary": "发现退票费金额不一致异常",
            "conclusion": "订单退票费与规则计算值不一致，差异 45 元，疑似回填错误，需订正。",
            "analysis": ("①问题现象：订单 " + order + " 触发退票费金额不一致报警。\n"
                         "②关键事实：实收退票费 145 元，规则引擎计算应退 100 元，差异 45 元。\n"
                         "③根因链：规则计算值与实收值不一致 → 费用回填环节差异（依据：mock 核对订单费用）。\n"
                         "④责任域：退票费回填属退票域（flyrp）逻辑。\n"
                         "⑤排除项：非渠道侧手续费差异（金额对账无渠道记录）。"),
            "intent": _mock_intent(ctx_text, "execute", 0.9),
            "evidence": [{"action": "mock 核对订单费用", "finding": "实收退票费 145 元，规则应退 100 元，差异 45 元"}],
            "anomalies": [{"severity": "P2", "summary": f"订单 {order} 退票费与规则计算值不一致，差异 45 元"}],
            "suggestions": [{"app": "flyrp", "feature": "退票费金额不一致订正",
                             "action_type": "data_correction",
                             "params": {"orderId": order, "correctFee": "155.00"}}],
        }
        if "【沉淀解决方案" not in ctx_text:  # 未命中方案（设计 §4.3 P5）
            out["candidate_solution"] = {
                "code": "REFUND_FEE_MISMATCH", "name": "退票费金额不一致订正",
                "diagnose": ["场景：订单实退金额与规则计算值不一致，差异需核对规则引擎回填"],
                "steps": ["取证确认差异金额与规则应退值", "订正订单退票费金额", "订正后复核并回复结论"],
                "actions": [{"type": "ateye_write", "name": "退票费金额订正",
                             "write_entry_id": "flyrp-write-fix-fee", "app": "flyrp",
                             "feature": "退票费金额不一致订正",
                             "params": ["orderId", "correctFee"]}]}
        return out
    if "TRP_INTER_MODIFY_STATUS_ADUIT" in ctx_text or '"kind": "audit_broadcast"' in ctx_text:
        return {
            "normal": False,
            "summary": "国际改签状态流转审计告警，状态不一致",
            "conclusion": "改签单 orderStatus=改签成功 但 bizStatus=30 子状态异常，状态流转不一致，需核对订正。",
            "analysis": ("①问题现象：审计播报命中告警码 TRP_INTER_MODIFY_STATUS_ADUIT（BCP 资损审计）。\n"
                         "②关键事实：orderStatus=改签成功，payStatus=转交易成功，bizStatus=30（卖家待出票）。\n"
                         "③根因链：支付/履约已成功但业务子状态停在卖家待出票 → 状态流转回填缺失。\n"
                         "④责任域：改签单状态机归 trp/ateye 订正域。\n"
                         "⑤排除项：非支付失败（payStatus 已转交易成功）。"),
            "intent": _mock_intent(ctx_text, "execute", 0.95),
            "evidence": [{"action": "mock 解析审计播报", "finding": "命中告警码 TRP_INTER_MODIFY_STATUS_ADUIT，BCP 资损审计"},
                         {"action": "mock 状态核对", "finding": "orderStatus=改签成功, payStatus=转交易成功, bizStatus=30(卖家待出票)，子状态异常"}],
            "anomalies": [{"severity": "P2", "summary": "国际改签状态流转不一致（bizStatus=30）"}],
            "suggestions": [{"app": "ateye", "feature": "改签单subStatus订正（trp Ateye）",
                             "action_type": "data_correction",
                             "params": {"modifyId": "91234567890", "subStatus": "TO_BE_CONFIRMED"}}],
        }
    if "审计" in ctx_text and ("订正" in ctx_text or "错误" in ctx_text):
        return {
            "normal": False,
            "summary": "审计问题确认：存在需订正数据",
            "analysis": ("①问题现象：审计播报提示存在需订正数据。\n"
                         "②关键事实：审计规则核对命中待订正数据项。\n"
                         "③根因链：数据回填与规则基准不一致 → 需按审计规则订正。\n"
                         "④责任域：数据订正走 ateye 订正通道。\n"
                         "⑤排除项：非监控误报（审计规则命中为确定性信号）。"),
            "intent": _mock_intent(ctx_text, "execute", 0.85),
            "anomalies": [{"severity": "P3", "summary": "审计发现待订正数据项"}],
            "suggestions": [{"app": "ateye", "feature": "改签单subStatus订正（trp Ateye）",
                             "action_type": "data_correction",
                             "params": {"modifyId": "91234567890", "subStatus": "TO_BE_CONFIRMED"}}],
        }
    return {"normal": True,
            "summary": "分析完成，未发现异常",
            "conclusion": "【域内问题】经核对上下文无异常指标与错误日志，判定无问题。",
            "analysis": ("①问题现象：核对报警上下文。\n"
                         "②关键事实：无报警指标与错误日志命中（MockService.java:10 核对）。\n"
                         "③排除项：无金额/状态/链路异常信号，判定无问题。"),
            "intent": _mock_intent(ctx_text, "consult", 0.7),
            "evidence": [{"action": "mock 上下文核对", "finding": "无报警指标/错误日志命中",
                          "source_type": "code",
                          "source_ref": "change-flight-tp/src/main/java/com/mock/MockService.java:10",
                          "strength": "A"}],
            "anomalies": [], "suggestions": []}


def _scan_json(raw):
    """扫描文本中所有 JSON 对象，返回最后一个含 normal/conclusion 的对象。"""
    dec = json.JSONDecoder()
    best = None
    for i, ch in enumerate(raw):
        if ch != "{":
            continue
        try:
            obj, _ = dec.raw_decode(raw[i:])
        except Exception:
            continue
        if isinstance(obj, dict) and ("normal" in obj or "conclusion" in obj):
            best = obj
    return best


def _iter_strings(obj):
    if isinstance(obj, str):
        yield obj
    elif isinstance(obj, dict):
        for v in obj.values():
            yield from _iter_strings(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _iter_strings(v)


def _extract_json(raw):
    """从引擎输出中提取结论 JSON。
    先直接扫描；未命中时按 JSONL 事件流（codex --json）解析，结论 JSON 常被转义嵌在事件字符串字段中。"""
    best = _scan_json(raw)
    if best is not None:
        return best
    for line in raw.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            evt = json.loads(line)
        except Exception:
            continue
        for s in _iter_strings(evt):
            if "normal" not in s and "conclusion" not in s:
                continue
            got = _scan_json(s)
            if got is not None:
                best = got
    return best


class EngineUnavailable(RuntimeError):
    """引擎资源不可用（额度/限流/鉴权），非分析失败，可重试。"""


RESOURCE_HINTS = ("credit usage limit", "usage limit", "rate limit", "quota",
                  "insufficient credit", "upgrade your subscription",
                  "too many requests", "unauthorized", "not logged in",
                  "please login", "authentication failed")


def engine_models(cfg, name):
    """候选模型链：显式 model 优先，未配置时首位为 None（引擎默认模型），其后接 model_fallback。"""
    for e in cfg.engines.get("list", []):
        if e.get("name") != name:
            continue
        head = [e["model"]] if e.get("model") else [None]
        return head + [m for m in (e.get("model_fallback") or []) if m != e.get("model")]
    return [None]


def _model_flag(cfg, name):
    for e in cfg.engines.get("list", []):
        if e.get("name") == name:
            return e.get("model_flag", "-m")
    return "-m"


def engine_chain(cfg):
    """引擎链：default 在前，其后 fallback（去重）。
    非 default 引擎（如 codex）默认禁用，仅在控制台手动开启 allow_fallback 后才参与降级。"""
    name = cfg.engines.get("default", "qodercli")
    if not cfg.engines.get("allow_fallback", False):
        return [name]
    fb_raw = cfg.engines.get("fallback", [])
    fb = [fb_raw] if isinstance(fb_raw, str) else list(fb_raw or [])
    chain = [name] + [x for x in fb if x and x != name]
    return chain


SKILL_WARN_RE = re.compile(r"(\d+)\s+warnings?\s+loading\s+skill\s+configs", re.I)


def parse_skill_warnings(stderr_text):
    """从引擎 stderr 解析 skill 配置告警数；未出现该提示时返回 None。
    有告警意味着部分 skill 未注册/配置损坏，会直接削弱取证能力，需在后台可见。"""
    if not stderr_text:
        return None
    m = SKILL_WARN_RE.search(stderr_text)
    return int(m.group(1)) if m else None


async def _run_engine(cfg, name, prompt, db=None, run_id=None, model=None, timeout=900,
                      stats=None, extract=None):
    cmd = cfg.engine_cmd(name)
    if not cmd:
        raise RuntimeError(f"engine {name} 未配置")
    argv = [c.replace("{prompt}", prompt) for c in cmd]
    if model:
        argv += [_model_flag(cfg, name), model]
    proc = await asyncio.create_subprocess_exec(
        *argv, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    raw = out.decode()
    err_text = err.decode()
    if stats is not None:
        warns = parse_skill_warnings(err_text)
        if warns is not None:
            stats["skill_warnings"] = warns
    result = (extract or _extract_json)(raw)
    if result is None:
        tag = f"{name}" + (f"/{model}" if model else "")
        if db:
            db.audit("engine", "raw_output", tag,
                     f"stdout={raw[-800:]} | stderr={err_text[-300:]}", run_id)
        low = (raw + " " + err_text).lower()
        if any(h in low for h in RESOURCE_HINTS):
            raise EngineUnavailable(f"{tag} 资源不可用（额度/限流/鉴权）：{raw.strip()[:150]}")
        raise RuntimeError(f"{tag} 输出无有效 JSON: {raw[:150]} / err={err_text[:100]}")
    return result


async def _run_with_downgrade(cfg, db, prompt, run_id):
    """按「引擎链 × 模型链」逐级降级执行；返回 (result, engine, model)。
    资源不可用先同引擎换模型，再换引擎；全部资源不可用抛 EngineUnavailable。"""
    # 深度取证（堆栈+源码定位）实测需 20-40 分钟，15 分钟不够；可经 engines.timeout_seconds 调整
    timeout = int(cfg.engines.get("timeout_seconds", 1800))
    last_real_error = None
    unavailable = []
    for ei, name in enumerate(engine_chain(cfg)):
        models = engine_models(cfg, name)
        engine_all_unavailable = True
        for mi, model in enumerate(models):
            if ei or mi:
                db.audit("engine", "model_downgraded" if ei == 0 else "engine_downgraded",
                         f"{name}/{model or 'default'}",
                         f"前序不可用，降级重试：{'; '.join(unavailable)[-200:]}", run_id)
            try:
                result = await _run_engine(cfg, name, prompt, db, run_id, model=model,
                                           timeout=timeout)
                return result, name, model
            except EngineUnavailable as e:
                unavailable.append(str(e)[:120])
                db.audit("engine", "engine_resource_unavailable",
                         f"{name}/{model or 'default'}", str(e)[:200], run_id)
            except Exception as e:
                engine_all_unavailable = False
                last_real_error = e
                db.audit("engine", "engine_failed", f"{name}/{model or 'default'}",
                         str(e)[:300], run_id)
        if engine_all_unavailable and models:
            db.audit("engine", "engine_models_exhausted", name,
                     f"{len(models)} 个模型均资源不可用", run_id)
    if last_real_error is not None:
        raise last_real_error
    raise EngineUnavailable("所有引擎与模型均资源不可用：" + "; ".join(unavailable)[-400:])


async def run_profile(cfg, db, name, prompt, run_id=None, extract=None, timeout=None):
    """按指定引擎档案执行一次性任务（skill 任务链路）：不做引擎链/模型降级，
    失败显式抛错（调用方收敛为可重试状态）；输出提取函数可定制（默认分析结论 JSON）。"""
    timeout = int(timeout or cfg.engines.get("timeout_seconds", 1800))
    return await _run_engine(cfg, name, prompt, db=db, run_id=run_id,
                             timeout=timeout, extract=extract)


def _skill_hints(cfg, ctx_text, pre_type=None):
    """模式 A（PRD V5 / 技术方案 V2 §2.3）：按上下文关键词注入已登记 read 的 skill 摘要（≤3 个）。
    仅策略文件登记过的只读 skill 才注入（未登记一律默认拒绝）；无命中返回空串，对存量分析零影响。
    D3（设计 §3.2）：pre_type 为预判意图粗标签时按 domain 过滤候选池
    （consult→consult-biz、execute→forensics，未打标签 skill 照常参与）。"""
    try:
        from . import skillregistry as sreg
        from .intent import INTENT_DOMAINS
        policy = sreg.load_policy(cfg)
        if not policy["_file_exists"]:
            return ""
        kws = re.findall(r"[\u4e00-\u9fff]{2,4}|[A-Za-z][A-Za-z_-]{3,}", ctx_text)[:60]
        domain = INTENT_DOMAINS.get(pre_type) if pre_type in ("consult", "execute") else None
        hits = sreg.search(kws, policy=policy, limit=3, domain=domain)
    except Exception:
        return ""
    if not hits:
        return ""
    lines = "\n".join(f"- {s['name']}：{s['description'][:120]}" for s in hits)
    return ("\n\n【本次可用只读 skill 补充（按上下文关键词挑选，仅限只读取证；"
            "实际使用的 skill 必须在输出 JSON 的 skills_used 中登记）】\n" + lines)


# 域路由（V34）：报警按改签/退票域路由业务分析 skill，结论必须落到根因与建议解决方案
_CHANGE_KWS = ("改签", "change-flight", "flycp", "验座", "验价", "询价", "出票", "改签底座")
_REFUND_KWS = ("退票", "退款", "flyrp", "refund", "退票费")

DOMAIN_SKILL_PROMPTS = {
    "change": ("\n\n【域路由（强制）】本报警属于改签域。必须优先调用 change-flight-business-analysis "
               "skill（改签业务分析）按其流程完成排查：链路定位、日志/订单取证、业务规则核对，"
               "然后基于取证总结提炼结论报告。conclusion 必须明确错误根因（归因 + 链路/模块定位）"
               "与影响面；根因细节与取证过程写入 evidence；建议解决方案写入 suggestions"
               "（action_type 与归因一致，可执行不空泛）。未按 skill 流程完成排查前禁止直接下结论；"
               "skill 实际使用情况必须写入 skills_used。"),
    "refund": ("\n\n【域路由（强制）】本报警属于退票域。必须优先调用 refund-business-analysis "
               "skill（退票业务分析）按其流程完成排查：退票链路定位、日志/订单取证、费用与权益核对，"
               "然后基于取证总结提炼结论报告。conclusion 必须明确错误根因（归因 + 链路/模块定位）"
               "与影响面；根因细节与取证过程写入 evidence；建议解决方案写入 suggestions"
               "（action_type 与归因一致，可执行不空泛）。未按 skill 流程完成排查前禁止直接下结论；"
               "skill 实际使用情况必须写入 skills_used。"),
}


def detect_domain(text):
    """按报警文本关键词判定改签/退票域；命中数相同或都未命中返回 None（走通用分析）。"""
    t = text or ""
    c = sum(t.count(k) for k in _CHANGE_KWS)
    r = sum(t.count(k) for k in _REFUND_KWS)
    if c > r:
        return "change"
    if r > c:
        return "refund"
    return None


def _build_prompt(cfg, ctx_text, pre_type=None):
    """分析 prompt 组装：基础模板 + 域路由（改/退域强制业务分析 skill）+ 只读 skill 提示。"""
    prompt = PROMPT_TEMPLATE.format(context=ctx_text)
    dom = detect_domain(ctx_text)
    if dom:
        prompt += DOMAIN_SKILL_PROMPTS[dom]
    hint = _skill_hints(cfg, ctx_text, pre_type=pre_type)
    if hint:
        prompt += hint
    return prompt


def _normalize_result(result):
    """引擎 JSON 契约同义字段归一（LLM 输出边界）：level→severity、description/title→summary、
    字符串异常转 dict、结构化 analysis（①-⑤ 键值 dict）拍平为正文——否则报警行读不到摘要
    （「未命名异常」）、报告表格出空列、问题分析正文渲染成原始 dict。"""
    if not isinstance(result, dict):
        return result
    if isinstance(result.get("anomalies"), list):
        norm = []
        for a in result["anomalies"]:
            if isinstance(a, str):
                norm.append({"summary": a})
                continue
            if isinstance(a, dict):
                if not a.get("severity") and a.get("level"):
                    a["severity"] = a["level"]
                if not a.get("summary") and (a.get("description") or a.get("title")):
                    a["summary"] = a.get("description") or a.get("title")
            norm.append(a)
        result["anomalies"] = norm
    an = result.get("analysis")
    if isinstance(an, dict):
        result["analysis"] = "\n".join(f"{k}\n{v}" for k, v in an.items()
                                       if v is not None and str(v).strip())
    elif isinstance(an, list):
        result["analysis"] = "\n".join(str(x) for x in an if str(x).strip())
    return result


async def analyze(cfg, db, context: dict, run_id):
    ctx_text = context.get("text", "") + " " + json.dumps(context.get("extra", {}), ensure_ascii=False)
    pre = context.get("extra", {}).get("pre_intent") or {}
    if cfg.mock:
        await asyncio.sleep(0.2)
        result = _mock_analyze(ctx_text, context.get("source"))
        engine, version = "mock-qoder", "1.20.0"
    else:
        prompt = _build_prompt(cfg, ctx_text, pre_type=pre.get("type"))
        result, engine, model = await _run_with_downgrade(cfg, db, prompt, run_id)
        version = model or "default-model"
        if result.get("anomalies") and not result.get("evidence"):
            db.audit("engine", "evidence_missing_retry", engine, "", run_id)
            retry_prompt = (prompt + "\n\n【重要纠正】你上一次输出直接给出了异常结论但没有任何取证记录，该结论已被拒绝。"
                            "请严格按取证通道优先级重做：先 memory skill 检索记忆，再用 flyeye-log-query / sunfire-cli / "
                            "订单查询等 skill 取证（禁止直调 flyeye MCP），skill 不可用才降级 MCP 并在 action 标注通道；"
                            "再重新输出 JSON，evidence 数组不得为空；取证失败或全通道不可用需在 evidence 记录失败原因或标注「未取证」。")
            try:
                retried = await _run_engine(cfg, engine, retry_prompt, db, run_id, model=model)
                if retried.get("evidence"):
                    result = retried
            except Exception as e:
                db.audit("engine", "evidence_retry_failed", engine, str(e)[:200], run_id)
            if not result.get("evidence"):
                result["evidence_warning"] = ("⚠️ 引擎给出异常结论但未完成任何取证，结论未经证据验证，仅供参考；"
                                              "请在报警中心点\"重新分析\"补充线索。")
    result = _normalize_result(result)
    db.audit("engine", "analyze_done", engine, json.dumps(result, ensure_ascii=False)[:500], run_id)
    return result, engine, version


PROBE_PROMPT = ('Reply with exactly this JSON and nothing else: '
                '{"normal": true, "conclusion": "probe"}')


async def probe_engines(cfg, db=None):
    """最小探针：逐个引擎 × 候选模型实跑一次，记录可用性到 conn_state.engine_probe。"""
    out = {}
    stats = {}
    for name in engine_chain(cfg):
        if not cfg.engine_cmd(name):
            out[name] = "未配置"
            continue
        for model in engine_models(cfg, name):
            key = f"{name}/{model or 'default'}"
            try:
                await _run_engine(cfg, name, PROBE_PROMPT, None, None,
                                  model=model, timeout=180, stats=stats)
                out[key] = "ok"
            except EngineUnavailable as e:
                out[key] = f"资源不可用: {str(e)[:80]}"
            except Exception as e:
                out[key] = f"失败: {str(e)[:80]}"
    if db is not None:
        db.set_state("engine_probe", json.dumps(out, ensure_ascii=False))
        db.set_state("engine_probe_at", now())
        if "skill_warnings" in stats:
            db.set_state("skill_config_warnings", str(stats["skill_warnings"]))
            if stats["skill_warnings"]:
                db.audit("engine", "skill_config_warnings", "",
                         f"{stats['skill_warnings']} 个 skill 配置告警，部分 skill 未注册，取证能力被削弱")
        db.audit("engine", "engines_probed", "", json.dumps(out, ensure_ascii=False)[:400])
    return out


async def detect_versions(cfg):
    """探测各引擎可用性（PRD 8.2.1 / 12.4）：返回 {name: version 或 错误信息}。"""
    out = {}
    for e in cfg.engines.get("list", []):
        name, cmd = e.get("name"), e.get("cmd") or []
        if not cmd:
            out[name] = "未配置"
            continue
        try:
            proc = await asyncio.create_subprocess_exec(
                cmd[0], "--version", stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE)
            o, err = await asyncio.wait_for(proc.communicate(), timeout=10)
            txt = (o.decode() or err.decode()).strip().splitlines()
            out[name] = txt[0][:60] if txt and proc.returncode == 0 else f"不可用: {(err.decode() or o.decode())[:60]}"
        except Exception as ex:
            out[name] = f"探测失败: {str(ex)[:60]}"
    return out
