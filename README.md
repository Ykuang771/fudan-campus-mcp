<div align="center">

# 复旦校园 MCP · Ykuang771 维护版

**让 ChatGPT 一次查清课表、考试和作业截止时间**

这个分支面向个人自托管。用自然语言查今天的课、未来一周的 DDL、作业要求和场馆预约，也可查询图书馆、食堂、校车、校园卡及旦挞茶楼。通过 OpenAI Secure MCP Tunnel 接入 ChatGPT，或用本地 stdio 接入 Codex、Claude 和其他 MCP 客户端。

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-stdio%20%7C%20Tunnel-10A37F)](https://modelcontextprotocol.io/)
[![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux%20%7C%20Windows-555555)]()
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[你可以这样问](#-你可以这样问你的-agent) · [功能与工具](#-功能概览与工具清单) · [快速部署](#-快速开始4-步本地部署) · [接入各大 Agent](#-接入各大-ai-agent--mcp-客户端) · [进阶配置](#-进阶配置自动重登linux-) · [FAQ](#-常见问题)

</div>

## 版本与维护

本分支由 [Ykuang771](https://github.com/Ykuang771) 基于 [Lucasuiii 的原项目](https://github.com/Lucasuiii/fudan-campus-mcp) 维护，保留 MIT 许可证和原作者署名。服务器同时承担网络出口和校园 MCP。MCP 按需查询学校服务，不需要为提速运行后台轮询，也不需要单独的数据库服务。本文档不包含私人连接参数。

### 0.2.59 · 2026-12-30

精简客户端首次列举工具时收到的返回字段定义。可空的简单字段用等价的 JSON Schema 类型数组表示，保留枚举、引用、格式、必填字段，以及所有输入和默认值。服务器继续使用完整模型校验，业务结果不变。

本版 45 项工具清单在相同的紧凑 JSON 编码下由 107,708 字节降至 90,840 字节。该数据衡量清单大小，未计网络压缩，也不能直接折算成 ChatGPT 首次响应时长。

回退点为 `v0.2.58`。

### 0.2.58 · 2026-12-30

培养方案默认返回各模块的学分要求与完成情况，省略重复表格。只看整体进度用 `view="summary"`，直接读取学校的方案整体行。模块可能嵌套，查不到唯一总计时不会累加。学分差额不能单独判定毕业资格。

`view="ongoing"` 只提取明确标为“在读”的课程，按课程代码和名称去重。培养方案与当学期课表统计范围不同。需要具体修读记录时使用 `view="detail"`，明细只保留课程相关列，剔除个人资料表、备注和原始 JSON。各视图复用原有查询。

回退点为 `v0.2.57`。

### 0.2.57 · 2026-12-30

自动取消的分钟检查先用标准库核对私有目录、会话文件时间和本地任务记录。没有到期查询时，主检查不再导入浏览器、HTTP 客户端或网页解析库。目录权限检查与 MCP 共用同一个实现。

保护窗口、学校查询频率、登录续期规则、提前两分钟撤销和最后一分钟独立兜底均保持原样。空闲启动测试使用临时目录和模拟记录，禁止发出学校请求。

回退点为 `v0.2.56`。

### 0.2.56 · 2026-12-30

成绩、排名和培养方案复用课表已有的学期目录。同一配置、同一上海日期内，目录有效且当前教学周能唯一确定时，后续查询可省一次学期页请求。只复用学期代码、名称和校历日期。仍逐次向学校取得本人身份、课程或排名结果。

沿用原有缓存上限和有效期，不增加后台任务。登录时刚验证的页面优先，切换配置、手动刷新、学期不明、缺少名称或缓存不可读时走实时查询。

回退点为 `v0.2.55`。

### 0.2.55 · 2026-12-30

查一门课的已公布成绩时，给 `fudan_jw_grades` 传 `course_keyword`，支持课名、课程代码或教学班代码，保留历次匹配。未匹配时不逐学期重试。查绩点趋势用 `view="summary"`，只返回各学期门数、课程学分、计入绩点的学分、加权绩点和可核实的通过学分。通过学分逐条统计，可能含重修，毕业学分请看培养方案。

两种查询默认跳过排名。汇总如需附上官方 GPA 与排名，可传 `include_rank=true`。完整成绩单保留原默认行为，学期名称优先取自成绩单，补齐课表下拉框未列出的历史学期。学校标为未发布的记录不参与显示或统计。

回退点为 `v0.2.54`。

### 0.2.54 · 2026-12-30

已选课直接返回任课教师、课程代码和教学班 `lesson_id`，后者可直接用于 `fudan_jw_syllabus`，省去按名称搜索和人工辨别同名教学班。默认复用课表，不增加请求。

需要学分时传 `include_credits=true`。课表缺学分时最多额外读取一次本人培养方案。课程代码和名称均精确一致、不同模块所列学分不冲突时才提供 `program_credits`。保留课表原值 `credits`，另列的方案学分不代表已获学分。无法确认时说明缺失门数。

回退点为 `v0.2.53`。

### 0.2.53 · 2026-12-30

- `fudan_jw_grades(view="rank")` 直接查累计官方 GPA、同年级院系名次与专业名次。按学期传 `semester_id`，自定义区间改用 `rank_start_semester` 和 `rank_end_semester`。两个排名人数分别读取学校返回的统计总数。学校当前 GPA 页未提供全校排名。
- `view="compare"` 不带学期参数，一次查询上学期、本学期、两学期合并和累计。每个区间由教务独立计算，合并名次不能通过两次名次求平均。比较只在排名页日期可确定本学期时使用。学期尚未结束时，成绩和参与排名人数仍可能变化。
- 两个新视图复用本人身份与排名页，跳过成绩单，不缓存个人数据。每次仅并行查询一个区间的院系和专业，缺少分项时说明原因。默认 `grades` 保留课程明细。刷新工具列表后可用新参数。回退点为 `v0.2.52`。

### 0.2.52 · 2026-12-29

本版按功能引入 [Lucasuiii](https://github.com/Lucasuiii/fudan-campus-mcp) 上游的改动，保留本分支的抢场、自动取消、会话恢复和工具权限设置。

- [#20](https://github.com/Lucasuiii/fudan-campus-mcp/pull/20) 和 [#21](https://github.com/Lucasuiii/fudan-campus-mcp/pull/21) 来自 [@9990422](https://github.com/9990422)。茶楼楼层显示洞内匿名昵称、楼号、赞数和本人点赞状态。仅在用户明确要求时用 `fudan_forum_like` 点赞或取消。使用 `floor_id`，不要传洞号或楼号。两种操作都会清掉原有点踩。结果不明时重新读楼层核对，禁止自动重发。
- [#17](https://github.com/Lucasuiii/fudan-campus-mcp/pull/17) 和 [#18](https://github.com/Lucasuiii/fudan-campus-mcp/pull/18) 补齐时段、翻页和图片会话处理。图书馆时段查询返回 `slot_id`。起止时刻不变时仍可直接预约。进行中时段的开始时间若已滚动，须带回原编号，提交前对照学校页面再次核验。茶楼翻页跳过重复游标，读取图片不再通过个人消息接口续期。
- [#19](https://github.com/Lucasuiii/fudan-campus-mcp/pull/19) 修正 `todo` 视图。教务标记已结束或到达结束时间的考试从待办移除。只有日期时保留今天与未来的考试，`agenda` 仍能回看。
- 参考 [#16](https://github.com/Lucasuiii/fudan-campus-mcp/pull/16)，自动对照实际注册的工具检查下方清单和读写属性，检查仅在测试时运行。

更新后在 ChatGPT 连接器中点击 **Refresh Tools**，再用新对话查看新增工具与参数。回退点为 [v0.2.51](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.51)。

### 0.2.51 · 2026-12-29

体育场馆和图书馆普通座位支持[最后一分钟独立兜底](deploy/auto-cancel.md)。主服务提前 2 分钟复核并撤销。主服务已成功时，兜底只查本地记录。主服务未能提交、被拒绝或回执不明时，兜底在最后一分钟重新向学校核对两次，确认仍是本人原预约、未签到且允许撤销才补救一次。已签到、查不清或预约变化时不提交。没有常驻浏览器，不增加 MCP 工具。

本版使用独立定时器，需按部署说明启用。回退前先停用兜底，可回到[上一版本](https://github.com/Ykuang771/fudan-campus-mcp/commit/1d896916ac1589f604fcb2e9c963db1ee98a8bf5)。

### 0.2.50 · 2026-12-29

图书馆普通座位和体育场馆均已用真实预约验证定时撤销。0.2.50 场馆复测中，主服务在截止前 2 分钟启动复核，19 秒后记录撤销成功。学校订单显示已取消，最后一分钟的测试兜底没有重复提交。详见[自动取消与核验](deploy/auto-cancel.md)。

场馆实测中，轻量查询正常，但预约和撤销都曾未收到有效回执，学校仍显示预约未撤销。常规定时检查继续使用轻量查询。需要撤销时，先释放轻量连接，再打开学校网页复核同一时段并提交。普通场馆预约和手动撤销也直接使用网页。抢场执行流程保持不变。提交前发生临时读取错误时，下次检查对齐整分钟。提交结果未知时保留记录，不自动重发。

### 0.2.49 · 2026-12-29

修复体育场馆未签到订单被漏判的问题。学校的整单和时段使用不同的签到标志，整单为 1、时段为 0 时仍可能处于待签到状态。核验本人、已预约和可撤销条件后才处理。整单为 2 或时段已签到时不撤销。保留 [v0.2.48](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.48) 回退点。

### 0.2.48 · 2026-12-29

修复图书馆座位在预约开始后可能漏撤的问题。学校历史列表从状态 2 转为 9 时，取消标志可能变成 0，但首页仍允许取消。定时器发现未签到记录后，会核对首页的取消按钮、订单号、座位、起止时刻和签到状态，提交前再核对一次。已签到、缺少当前订单或信息冲突时均跳过。预约成功回执也会反映学校当时返回的可撤销标志。保留 [v0.2.47](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.47) 回退点。

### 0.2.47 · 2026-12-29

新增可选的[预约自动取消](deploy/auto-cancel.md)。在 VPS 启用后，检查学校「我的预约」中本人通过各渠道预订的体育场馆和图书馆普通座位。临近最晚撤销时间前 2 分钟复查，学校仍明确显示未签到且可撤销才提交。在路上、到场但未扫码或学校同步延迟都可能被视作未签到。

- 场馆按时段单独判断，图书馆按座位预约规则计算。读不到状态、已签到、超过截止时间、整单撤销可能影响其他时段时均不提交。提交结果不确定时不重发。
- 场馆在常见时段开始前 3 分钟预查，前 2 分钟复核。会话失效时最多恢复一次，遇到验证或恢复失败就暂停。内存紧张时延后恢复，不启动常驻浏览器。
- 保留 44 个工具。可用 `fudan_system_status(days=1)` 查看最近检查和撤销结果。定时器独立于抢场，安装代码本身不会启用自动撤销。停用定时器后可回退至 [v0.2.46](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.46)，已撤销的预约不能通过回滚恢复。

### 0.2.46 · 2026-12-28

感谢 [@9990422](https://github.com/9990422) 提交 [PR #2](https://github.com/Ykuang771/fudan-campus-mcp/pull/2) 与 [PR #3](https://github.com/Ykuang771/fudan-campus-mcp/pull/3)，总工具数增至 44 项：

- **图书馆进行中时段预约修复**：进行中的时段改按结束时间匹配，容忍预约页与回执中开始时间后移若干分钟；尚未开始的时段仍严格精确匹配。学校拒绝预约时在返回消息中附带原因。
- **旦挞茶楼全列表翻页与「我发的」上限修复**：`fudan_forum_my(kind="holes")` 按后端每次最多 10 条请求，避免超限返回 HTTP 400；`fudan_forum_latest` 与 `fudan_forum_my(holes)` 新增 `before` 时间翻页，`fudan_forum_search`、`fudan_forum_messages` 与 `fudan_forum_my` 其余分类支持 `offset` 翻页，并在有下一页时提示续查参数。
- **茶楼帖子图片查看**：新增只读工具 `fudan_forum_picture(url)`，经 WebVPN 读取 `image.fduhole.com/i/...` 原图（按文件头识别 PNG/JPEG/GIF/WebP，上限 7 MiB）并以 MCP 图片块随结构化结果一并返回；本地 `danta` CLI 模式返回 `unsupported`。

更新后请在 ChatGPT 连接器中点击 **Refresh Tools**。回退点为 [v0.2.45](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.45)。

### 0.2.45 · 2026-12-28

新增旦挞茶楼直接发新帖（`fudan_forum_post`）与可见板块查询（`fudan_forum_divisions`），总工具数增至 43 项。发帖支持指定板块 `division_id`（默认 `1`）与 1–10 个标签（留空沿用 DanXi 默认自动补「默认」，自动去空格和大小写不敏感去重）；若提交了本地缓存外的新标签，自动失效标签目录缓存。沿用写入防重发保护，结果不明时提示核对「我发的洞」而不自动重发，4xx 明确拒绝时透传服务端精简原因；`--read-only` 模式下自动排除发帖工具。更新后请在 ChatGPT 连接器中点击 **Refresh Tools**。

回退点为 [v0.2.44](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.44)。

### 0.2.44 · 2026-12-28

定时抢场默认复用手机号。升级后历史任务只有一个有效号码时可直接省略 phone。没有号码或存在多个不同号码时请先指定一次。成功登记新任务或补齐旧任务缺号后保存默认值，换号不影响其他已登记任务。取消任务不清除默认号码，清除会话会清除默认号码。号码只保存在本机专用任务库，不随工具结果返回。更新后请点击 Refresh Tools，直接预约接口不变。

回退点为 [v0.2.43](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.43)。

### 0.2.43 · 2026-12-28

感谢 [@9990422](https://github.com/9990422) 提交 [PR #1](https://github.com/Ykuang771/fudan-campus-mcp/pull/1)。本版合入两个原始提交并补充以下修复。

- 抢场登记和执行器扫描在同一任务库中按顺序处理。过了登记截止或已扫描该批次，系统会明确拒绝补录。旧任务可以在截止前补填空手机号，号码不一致会返回冲突。预热、首发和重试节奏不变。
- 定时器模板和扫描记录可帮助排查漏跑。升级后首次没有扫描记录也可能是正常现象。仅保存最近一次扫描，已有定时器无需重复安装。
- 清除会话时移除茶楼令牌和结束任务。待核对的订单去除手机号，保留必要的核对信息。待执行任务保留，须重新登录场馆。
- 茶楼写入结果不明时提醒核对原帖。若已有成功回执，本地清理登录标记或保存 Cookie 失败不会把回复报成失败。Windows 找不到 Chrome 时改用 Edge，Linux 浏览器选择保持不变。

**升级提示**　`fudan_venue_grab_schedule` 的 `phone` 在该版必填，0.2.44 起可省略。更新后请在 ChatGPT 连接器中点击 **Refresh Tools**。回退点为 [v0.2.42](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.42)。

### 0.2.42 · 2026-12-28

图书馆已有会话时，预约前可用最多 2 秒做只读预查。明确无座、指定座不可用或时段未开放时直接返回，减少一次浏览器启动。同一会话刚在同一区域和时段查到有座，30 秒内省去额外预查。未先查询就直接预约且有座时，可能增加一轮只读请求。预查超时、会话失效时回到原浏览器流程，学校明确报错时停止。所有可能提交的请求都要在正式会话中重新读取时段和座位，并由页面复核，提交结果未知时不重试。

带 `days` 的系统状态在 `last_live.phases_ms` 显示最近一次座位查询或预约的预查、启动、页面加载、会话等待、UIS 操作、选座、提交和回执时间。UIS 操作包含在会话等待内，不能相加。阶段记录最多两行，仅保留耗时，无网址、座号、凭据或正文。默认状态返回和工具参数不变。

回退点为 [v0.2.41](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.41)。

### 0.2.41 · 2026-12-28

图书馆区域、时段、座位、预约回执和在馆人数的直接 HTTP 请求均记录次数与耗时，包括超时。纯区域缓存命中不计为联网。在馆人数沿用现有的进程内短连接池，每个客户端独立管理 Cookie。无定时预热或新常驻进程。

回退点为 [v0.2.40](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.40)。

### 0.2.40 · 2026-12-28

性能摘要与明细采用同一错误口径。时段或座位不可用、学校明确拒绝、功能不支持分别计入明细中的 `business_results`，保留原始状态，不冒充成功。登录失效、解析失败、超时和提交结果未知仍列入错误。旧记录按新口径读取，无需重写数据库。

回退点为 [v0.2.39](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.39)。

### 0.2.39 · 2026-12-28

公开教务通知与院系通知在连接失败冷却期间仍可使用有效的完整列表缓存。缺页、过期和强制刷新仍受限，命中不续期、不清除冷却，也不产生额外学校请求。

回退点为 [v0.2.38](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.38)。

### 0.2.38 · 2026-12-28

抢场状态查询仅查看任务库中已提交的记录，不再触发恢复、创建数据库或迁移旧文件。只读模式和普通模式行为一致。过期及中断任务的恢复仍由原执行流程处理。

回退点为 [v0.2.37](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.37)。

### 0.2.37 · 2026-12-28

先查课程动态再按标题追问作业时，复用同一会话刚读取的完整作业标题索引。只在现有内存上限内保留一门课的编号与标题，60 秒失效。筛选后只显示一项也不会把重名当成唯一匹配。作业详情、提交状态与权限仍实时读取。

回退点为 [v0.2.36](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.36)。

### 0.2.36 · 2026-12-28

教务通知首次读取只构建列表与翻页节点，复用日期单元格查找结果，减少无关导航和页脚的解析开销。保留多类名、嵌套标题和分页地址校验。

回退点为 [v0.2.35](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.35)。

### 0.2.35 · 2026-12-28

新增按需执行的只读发布校验，核对归档 SHA-256、Git 提交、部署标识与逐文件内容。既可检查上线包，也可检查回退后的代码。增加运行版本、锁文件、项目版本和 README 一致性测试。

回退点为 [v0.2.34](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.34)。

### 本轮实测

| 查询 | 优化前 | 优化后 |
|---|---:|---:|
| 已取到教务通知，换关键词查同一页 | 307 ms | 2 ms |
| 同一院系公告，从 ID 改用简称并换关键词 | 395 ms | 2 ms |
| 从近期学期表计算指定日期教学周 | 1 次联网 | 0 次联网 |
| 按课名查一周内的 DDL，学校响应体总量 | 65,658 字节 | 7,075 字节 |
| 模拟 1,000 条带长描述的作业列表，Python 峰值分配 | 8,623 KiB | 2,165 KiB |

前四项来自同一 VPS 的只读样本，包含服务端处理。ChatGPT 的工具调度、隧道和生成回答还会花时间。缓存只在有效期内复用，强刷会重新联网。模拟的峰值分配与常驻进程内存口径不同。

### 上线与回退校验

从已核对的提交用 `git archive --format=tar.gz` 打包，另存构建机给出的 SHA-256。上线目录的 `REVISION` 保存完整提交编号。使用有权读取发布目录全部源码的部署账号执行以下离线检查，无需扩大服务账号的权限。

```sh
python3 -I deploy/verify_release.py release.tgz --sha256 "$BUILD_SHA256" --root "$INSTALL_DIR"
```

校验过程只读，对照归档内提交号和所有文件内容，检查运行包中额外的源码文件。不会解压、修改服务或读取包外的配置目录。暂存目录没有部署标识时，可传 `--revision` 指定预期提交。切换后另行核对运行中版本和实际只读调用。

<details>
<summary>展开 0.2.21 至 0.2.34 改动与回退链接</summary>

### 0.2.34 · 2026-12-28

eLearning 课程和作业列表逐页提取必要字段，随即释放大段原始描述。限量公告只暂存可能进入结果的正文，同日公告保持原顺序。不限量时每 100 条处理一批。仍检查每一页来源、条目与课程归属，后续页异常不会伪装成完整列表。

回退点为 [v0.2.33](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.33)。

### 0.2.33 · 2026-12-28

课程超过 10 门时，若后续日历分组超时或格式异常，保留已经完整验证的分组。只对未核实的课程执行回退查询，已匹配的作业仍逐门核对实时提交状态。总时限和最多 4 个并发保持不变，遇到限流或登录失效仍停止派发。

回退点为 [v0.2.32](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.32)。

### 0.2.32 · 2026-12-28

详查系统状态时，last_live 中的 network_wall_ms 显示可观测 HTTP 请求实际覆盖的时长，重叠部分只计一次。network_ms 仍是各次请求耗时之和，不能直接与总耗时相减。旧的多请求记录没有实测值时不补猜。默认响应不变，记录仍限 2,000 条、1 MiB。

回退点为 [v0.2.31](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.31)。

### 0.2.31 · 2026-12-28

系统状态查询以只读方式统计任务，避免因读取计数而获得写锁、创建数据库或触发旧文件迁移。数据库被独占或损坏时返回 partial，并明确标记任务计数暂不可用，其他状态仍可查看。未修改抢场执行、调度或任何任务数据。

回退点为 [v0.2.30](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.30)。

### 0.2.30 · 2026-12-28

课程公告先核对课程和发布时间，再按原顺序选择能返回的公告生成摘要。只取 3 条时不用解析其余公告的 HTML。联合更新沿用 50 项上限，继续保留来源状态、截断标记和作业索引。没有新增工具或后台任务。

回退点为 [v0.2.29](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.29)。

### 0.2.29 · 2026-12-28

指定日期查教学周时，同一档案与线路下若已有 30 分钟内的有效学期表，按学校教学周起点在本地计算。结果沿用学期表的原始时间，不为每个日期复制缓存。指定学期、边界不可信、超龄或强制刷新仍走原查询。

回退点为 [v0.2.28](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.28)。

### 0.2.28 · 2026-12-28

开课查询在学期信息有效时省去一次重复的学期网页读取。只用于默认学期、同一档案与线路、同一北京时间日期内确认无歧义的直接请求。仍实时读取个人课表标识及开课数据，不缓存个人课表。指定学期和强刷均重新核验学期。

回退点为 [v0.2.27](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.27)。

### 0.2.27 · 2026-12-28

作业标题查找按页释放原始内容。找到第 9 个匹配就返回原有的 8 项候选和截断标志，不再下载后续页。只有 1 个匹配时仍检查到最后一页，再读取该作业的实时详情。保留分页来源、重复链接、跨课校验及 15 页上限。

回退点为 [v0.2.26](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.26)。

### 0.2.26 · 2026-12-28

院系通知按同一来源的公开网址缓存解析结果。简称、全称和 ID 共用一份，修改关键词或条数无需重复取页。多链接区域只判定一次，遇到第二个不同地址就停止扫描。强制刷新、来源隔离、跳转校验和缓存上限保持不变。

回退点为 [v0.2.25](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.25)。

### 0.2.25 · 2026-12-28

教务处通知改为按公开列表页复用。90 秒内换关键词、起始日期或条数时，只下载缺少的页。沿用 24 条、单条 32 KiB 的总缓存限制，不存搜索词和原始网页。返回最早一页的真实抓取时间。强刷会重新取页，失败不会延长旧数据寿命。

回退点为 [v0.2.24](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.24)。

### 0.2.24 · 2026-12-28

按课名查七天以内的 DDL 时，先用日历缩小范围，再实时查相关作业的提交状态。该路径有作业时可能多一次请求，但能避免下载整门课的作业正文。日历不支持时仍用完整列表。空结果区分没有匹配的课程和匹配课程在所选时间内没有到期作业。

回退点为 [v0.2.23](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.23)。

### 0.2.23 · 2026-12-28

教务直连验证后，只把本次查询需要的学期表传给读取逻辑，省去再解析相同网页。成绩与培养方案读取也共用一次学期解析。学期选择器只构建需要的 HTML 节点。学期校验、登录期限和各项个人数据的实时查询保持不变。

回退点为 [v0.2.22](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.22)。

### 0.2.22 · 2026-12-28

混合日程中若只有 eLearning 会话失效，复用这次查询已经取到的课表、考试和公开排考，只恢复作业来源。反过来，教务连接失败时保留已读到的 DDL，并分别标出失败来源。并发获取的结果只在本次调用内使用。

回退点为 [v0.2.21](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.21)。

### 0.2.21 · 2026-12-28

手动计时脚本按隧道响应码分别列出样本数、取件等待和处理回传耗时。并发时若某次请求在到达 MCP 前收到 409，可以单独识别，避免把失败耗时计入成功均值。未知状态仅标记为 unknown。隧道返回 200 仍须核对具体工具的业务状态。

回退点为 [v0.2.20](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.20)。

</details>

### 怎样减少等待

- 查 DDL 直接用 `fudan_academic_overview` 的 `view=assignments`。需要同时看课程、考试和作业时用 `view=agenda`。一次查询就能覆盖时，优先使用这个入口，减少多次连接和排队。
- 追问作业详情优先使用上一条结果中的 `course_id` 与 `assignment_id`。只知道名称时也能查，重名时按候选编号选择。
- 查看耗时用 `fudan_system_status(days=7)`。需要区分隧道等待时，在 VPS 执行 `python3 -I deploy/tunnel_timings.py --seconds 20`，窗口内从连接器查一次状态。只读请求发生冲突可串行重试一次。写操作先核对结果。

### 同机对照样本

| 条件 | 之前 | 之后 |
|---|---:|---:|
| DDL 后按课名追问动态和指定作业 | 7 次请求 | 5 次请求 |
| 茶楼同一帖 22 层 | 3 次请求 | 1 次请求 |
| 公开排考 377 页的磁盘缓存 | 1,637,641 字节 | 275,505 字节 |
| 公开排考读取及匹配中位数，9 轮 | 30.69 毫秒 | 5.68 毫秒 |
| DDL 和已选课程同时到达同一 MCP 进程 | 2,502 毫秒 | 1,674 毫秒 |

样本测于 2026-12-28。各行分别比较对应优化前后的实现，网络耗时会变化。服务端耗时不包含模型思考、客户端等待和完整连接过程。

### 版本与回退

从 [v0.2.8](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.8) 起，本轮每次发布保留独立标签。回退前记录当前提交及运行中的版本，确认没有执行中的任务。用目标标签的完整源码在独立目录验证，保留现有的私有配置、会话目录与任务数据库。切换后核对系统状态、队列及受影响的只读查询。回退代码不会撤销学校侧已发生的操作。

<details>
<summary>展开逐版改动、验证方式和回退链接</summary>

### 0.2.20 · 2026-12-28

茶楼只读 WebVPN 连接的空闲复用窗口由 20 秒延长至 55 秒。实测间隔 26 秒和 55 秒复用了同一连接，85 秒时重新连接。每池仍最多保留 2 条空闲连接，凭据按请求隔离，不发心跳。写操作和其他系统不变，学校仍可提前关闭连接。

回退点为 [v0.2.19](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.19)。

### 0.2.19 · 2026-12-28

在内存充足且已有可用的 eLearning 会话时，单查 DDL 或逾期作业可以与独立的教务查询同时执行。eLearning 仍一次只放行一项查询，混合日程按相同顺序获取锁。需要启动浏览器时仍等待独占权限，会话被更换时丢弃旧结果。内存不足时沿用串行路径。

回退点为 [v0.2.18](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.18)。

### 0.2.18 · 2026-12-28

同一工具同时收到省略默认值与显式填写默认值的只读请求时，共享一次正在进行的查询。只合并类型和值都相同的默认参数，各自的数量、过滤条件和强刷意图仍会区分。请求完成后再次查询仍实时执行。场馆调度和写操作不变。

回退点为 [v0.2.17](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.17)。

### 0.2.17 · 2026-12-28

茶楼读帖的 WebVPN 路径每次最多取 30 层，默认上限仍为 30，指定 50 层时分批读取。遇到旧接口截到 10 或 20 层时继续取下一页，明确拒绝较大页时按 10 层重试。合并时校验洞号和重复楼层，翻页提示按包含已删除楼层的原始偏移量计算。CLI 仍按原大小分页，不调整回复操作。

回退点为 [v0.2.16](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.16)。

### 0.2.16 · 2026-12-28

增加仅供部署人员手动使用的隧道计时脚本。在运行隧道的主机执行 `python3 -I deploy/tunnel_timings.py --seconds 20`，看到提示后从实际连接器调用一次系统状态。脚本只读取两次本机 127.0.0.1 上的指标，分开显示各方法从入队到取件、取件到响应的平均毫秒数和样本数。后者包含服务执行与回传。它不测 GPT 推理或完整用户等待时间。多次并发会合并统计，窗口内计数重置或阶段不匹配会报错。不安装服务，不访问学校，不记录请求内容或隧道标识。

回退点为 [v0.2.15](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.15)。

### 0.2.15 · 2026-12-28

系统状态指定 days 后，同一工具的成功实查分为间隔至少 60 秒（after_idle）与连续调用（repeat）。分别给出样本量、扣除排队的 P50/P95 和涉及登录的次数。首次观测没有前一条记录，不强行归类。缓存命中、合并等待、排队失败和无效输入不混入对比。计时范围始于服务端，不能据此直接推算 ChatGPT 首字时间。Linux 同时列出服务匿名内存与文件缓存，二者都包含在服务总内存中。默认状态不增加分组，不新增后台任务或数据库列。

回退点为 [v0.2.14](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.14)。

### 0.2.14 · 2026-12-28

六小时后首次需要补查公开排考时，使用同一文件的 ETag 向学校核对。学校返回 304 时复用已验证的索引并更新核对时间，文件变化则重新下载和提取。验证失败明确报告，过期数据不会当作最新安排。旧版索引没有 ETag，第一次到期时仍需下载一次。没有定时任务。

回退点为 [v0.2.13](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.13)。

### 0.2.13 · 2026-12-28

课表、已选课程、考试和日程在同一天、同一配置下可复用仍然有效的默认学期信息，省掉一次读取并解析课表网页。只在当前学期唯一、开学日和教学周相符、直连教务时使用。指定学期、登录刚完成、信息异常或学期结束均走原流程。个人课表和考试仍实时读取，可用学期列表的 refresh 参数刷新学期信息。

回退点为 [v0.2.12](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.12)。

### 0.2.12 · 2026-12-28

公开排考首次提取时只保存有考试字段的公开教学班记录及原页码。六小时内再次查考试或日程时读索引，仍按当前课表、个人考试和当前时间筛选。索引不含个人课程选择或个人考试结果，不常驻内存。旧缓存有效期内可继续读取，回退到旧版后会在下次需要时重新提取。缓存读写移到后台线程，避免阻塞同时进行的查询。

回退点为 [v0.2.11](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.11)。

### 0.2.11 · 2026-12-28

DDL 查询遇到日历明确提示登录失效或限流时，不再向每门课重复发送请求。逐课读取最多只建 4 个并发任务，发现登录失效或限流时停止安排新请求，已读到的内容仍可查看并明确标记不完整。只对日历缺失、字段异常等可恢复情况保留逐课查询。课程权限不足时不会为了同一项再请求完整作业列表。

回退点为 [v0.2.10](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.10)。

### 0.2.10 · 2026-12-28

按标题追问刚才列出的作业时，可以少下载一次整门课的列表。仅在刚读完完整列表、同一会话且标题匹配唯一时使用。最多保留最近一门课的 128 个编号和标题，合计最多 16,384 个字符，60 秒过期。详情、提交状态和提交权限每次实时读取。重名时仍展示候选，改名或编号失效时回到实时列表核对。不对截断的列表、日历或部分动态建立索引。

回退点为 [v0.2.9](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.9)。

### 0.2.9 · 2026-12-28

查完 DDL 后按课名追问动态或作业详情，同一个服务进程可在 90 秒内复用完整的课程目录。只保存编号、名称和课程代码，最多 128 门。明确查询课程列表仍会实时读取。重名、目录截断或会话更换时会重新核对，正常轮换 Cookie 不延长有效期。每次仍向学校查询作业、动态和提交状态。工具清单保持不变。

回退点为 [v0.2.8](https://github.com/Ykuang771/fudan-campus-mcp/tree/v0.2.8)。

### 0.2.8 · 2026-12-27

| 变化 | 对查询的影响 |
|---|---|
| 减少 DDL 下载量 | 沿用日历定位课程，再按作业编号向 [Canvas 作业接口](https://developerdocs.instructure.com/services/canvas/resources/assignments) 查询实时提交状态。每门课最多筛选 20 个编号。编号缺失、截止时间变化或不支持筛选时，回到原来的课程作业列表。登录失效和网络错误不会触发这次额外重试。 |
| 提醒未交作业 | 在现有 message 中按北京时间提示已过截止、未来 24 小时内截止、最近截止时间及状态待核对项。只统计本次筛选后的结果，不把状态未知算成未交。原有明细和 ID 保留。 |
| 减少重复访问教务 | 正常查询课表、考试或日程时，利用已读取的学期元数据填充默认学期列表和今日教学周缓存。不保存课表正文，不延长已有记录的有效期，缓存满或写入繁忙时跳过。 |
| 延长连接复用 | eLearning 空闲连接最多复用 165 秒，每池最多保留 2 条。教务保持 65 秒。学校可以提前断开连接。空闲时不发心跳或轮询，也不自动续登。 |

验证时分别比较未来七天的作业编号、截止时间及提交状态，再用系统状态的详细统计确认真实调用次数、缓存来源与耗时。工具总数仍为 41，沿用 0.2.7 的输入、输出结构和说明，无需因本次发布再次刷新工具。

### 0.2.7 · 2026-12-27

[fec6483](https://github.com/Ykuang771/fudan-campus-mcp/commit/fec6483) 合并等效请求，复用登录页和课程目录，补充耗时统计。[bdcfd92](https://github.com/Ykuang771/fudan-campus-mcp/commit/bdcfd92) 修正课程目录复用逻辑。学校在正常查询中也可能轮换 Cookie。仅当本次请求成功并由它自己保存新会话时，沿用原目录剩余的有效期。外部替换会话仍会使目录失效。

| 使用场景 | 本次修改 |
|---|---|
| 登录后查课表、学期或考试 | 只在当次查询中复用刚通过验证的课表页，少取一次相同的页面。教务空闲窗口改为 30 分钟，保留 60 分钟总上限及学校的会话过期限制。 |
| 用课名查 DDL | 同一会话最多在内存保留一份课程目录，最多 128 门，90 秒内可复用。会话变化或课程名未命中时重查。新选课可能稍后才出现在汇总里，作业和提交状态仍实时读取。 |
| GPT 选工具 | 提示直接按课程名查询。日程和 DDL 对省略默认值或显式传入同一默认值的并发请求只执行一次。 |
| 分析慢查询 | 系统状态指定 days 后可查看最近一次实际请求的排队、登录、网络耗时，以及同一工具间隔至少 60 秒后的调用情况。首次记录没有上一次时间，不纳入间隔统计。并发网络耗时不可直接与总时间相加。 |

**此前更新**

- [0.2.6 · e8aa877](https://github.com/Ykuang771/fudan-campus-mcp/commit/e8aa877) 复用茶楼、教务和 eLearning 连接，跳过无需补查的排考附件。
- [0.2.5 · 4f99f66](https://github.com/Ykuang771/fudan-campus-mcp/commit/4f99f66) 支持按名称查作业详情，合并学期与教学周查询，缩小工具定义。
- [2885fca](https://github.com/Ykuang771/fudan-campus-mcp/commit/2885fca) 支持保留隧道连接的空闲发布，增加工具刷新说明。
- [0.2.4 · 83fab15](https://github.com/Ykuang771/fudan-campus-mcp/commit/83fab15) 统一教务配置识别并验证隧道轮询。

每次发布在这里记录变更、影响范围和验证方式。[完整提交记录](https://github.com/Ykuang771/fudan-campus-mcp/commits/main/) 可查看逐文件差异。部署后先查系统状态确认版本，再验证受影响的只读工具。工具说明、参数或清单变化时，在 ChatGPT 连接设置中执行 Refresh Tools 并用新对话验证。

</details>

> **免责声明与网络前提**
> - 本项目为社区开源的自托管工具，运行在你自己的设备或服务器上，**与复旦大学官方服务的账号权限各自独立**。
> - 每位使用者在本地或自有主机完成 UIS 登录并保存独立会话；部分校内服务（如内网「在线课表」空教室查询）需在校园网或学校官方 WebVPN 下访问。

---

## 💬 你可以这样问你的 Agent

接入后，无论是在 **ChatGPT / Dot** 中通过 `@Fudan-campus` 随时随地调用（部署在常驻服务器时电脑关机也可用），还是在 **Claude / Codex / Cursor** 等本地客户端里，都可以直接用自然语言提问：

- **日程与 DDL**：*「帮我看看这周还有哪些课、待交作业和考试，按北京时间排一下。」*
- **eLearning 课件与动态**：*「查一下这学期数值线性代数最近一周的课程公告、新课件和作业要求。」*
- **教务开课与通知**：*「搜一下教务处最近的选课通知，顺便查一下数学分析这门课的大纲和考核方式。」*
- **自习室与图书馆**：*「今天下午 14:00 到 17:00 邯郸三教有哪些空教室？文科馆现在还有哪些区域有空座？」*
- **食堂与饭卡**：*「现在邯郸校区哪个食堂人最少？」* / *「查一下我最近两周校园卡的消费和充值流水。」*
- **旦挞茶楼（DanXi）**：*「帮我看看茶楼最新的帖子，或者搜一下大家对这门选修课的评价。」*

### 📱 实测效果（ChatGPT / Dot + OpenAI Secure MCP Tunnel）

<table>
  <tr>
    <td align="center" width="33%">
      <img src="docs/assets/demo-library-classroom.png" alt="图书馆空座与空教室查询" width="240" /><br />
      <sub><b>图书馆空座 + 空教室</b></sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/assets/demo-canteen.png" alt="食堂实时人流查询" width="240" /><br />
      <sub><b>食堂实时人流 + 上下文推荐</b></sub>
    </td>
    <td align="center" width="33%">
      <img src="docs/assets/demo-elearning-ddl.png" alt="eLearning 作业 DDL 查询" width="240" /><br />
      <sub><b>eLearning 作业 DDL 与状态</b></sub>
    </td>
  </tr>
</table>

---

## ✨ 功能概览与工具清单

服务端共提供 **45 项工具**，包括 1 项通用状态工具，其余分为 `academic`、`campus`、`ecard`、`forum` 四个模块，支持按需加载和只读隔离。

| 模块 | 工具数 | 核心能力 | 登录 / 前提 | 默认读写属性 |
| :--- | :---: | :--- | :--- | :--- |
| **`academic`** | 18 | 日程与待办汇总、周课表、个人考试与公开排考、个人成绩与 GPA、培养方案完成情况、教务处与全校 42 个部门/院系官网通知、开课与教学大纲、eLearning 课程/动态/作业/公告/课件 | 复旦 UIS（教务处及全校 42 个部门/院系通知均无需登录） | 全部只读 |
| **`campus`** | 14 | 在线课表空教室、图书馆实时在馆人数/空座/预约、体育场馆可约查询/预约/取消、食堂实时人数、宿舍剩余电量与用电/充值记录、校区间校车时刻表、定时预约 | 图书馆在馆人数免登录；空教室需校园网或 WebVPN；其余需 UIS 会话 | 9 只读 + 5 写入（预约与取消均需明确授权） |
| **`ecard`** | 1 | 复旦校园一卡通实时余额、消费/充值/退款流水查询与消费趋势汇总 | 复旦 UIS（需显式加 `--ecard` 或 `--module ecard`） | 全部只读 |
| **`forum`** | 11 | 旦挞茶楼板块列表/最新帖/搜正文/搜标签/读洞/看帖子图片、个人未读回复消息、收藏/关注/本人发帖与回复、旦挞课评检索与评价读取、指定洞号回复、带标签发新帖、点赞与取消点赞 | 复旦 WebVPN + 旦挞茶楼账号（需设 `FDU_FORUM_CONNECTION=webvpn`）或本地 `danta` CLI | 8 只读 + 3 写入 |

<details>
<summary><strong>点击展开全部 45 项工具明细（含参数与数据源说明）</strong></summary>

### 1. 教务与日程（`academic` 模块 · 13 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_academic_overview` | `window` (`today`/`tomorrow`/`next_week`/`week`/`next_7_days`/`overdue`), `view` (`agenda`/`assignments`/`todo`), `course_keyword` | 只读 | 聚合课表、个人考试、公开排考与 eLearning 作业截止；`todo` 区分待交与待核对状态，并过滤已结束考试 |
| `fudan_weekly_timetable` | `week`, `semester_id`（可选） | 只读 | 本科个人课表（按教学周与实际北京时间日期返回节次、教室） |
| `fudan_course_exams` | `include_finished`（默认 `false`） | 只读 | 教务「我的考试」为主，并补充已核实学期的教务公开排考 PDF 条目 |
| `fudan_jw_semesters` | 可选 `refresh` | 只读 | 学期列表和当前学期 ID，附北京时间今天的教学周和起止日期，超出已知范围时不返回周次 |
| `fudan_jw_teaching_week` | `day`（默认今天）, `semester_id`, `refresh`（可选） | 只读 | 按北京时间定位指定日期所属教学周及周一至周日范围 |
| `fudan_jw_selected_courses` | `semester_id`, `include_credits`（可选） | 只读 | 已排课课程、教师、课程代码和可查大纲的教学班 ID，可选培养方案参考学分 |
| `fudan_jw_lessons` | `keyword`, `semester_id`, `page`, `size`, `refresh`（可选） | 只读 | 本科全校开课查询（教学班 ID、教师、学分、限选/已选人数、考核方式、授课语言等） |
| `fudan_jw_syllabus` | `lesson_id`, `refresh`（可选） | 只读 | 读取指定教学班的教学大纲与考核方式 |
| `fudan_jw_grades` | `view`（grades/summary/rank/compare）, `course_keyword`, `semester_id`, `include_rank`, `rank_start_semester`, `rank_end_semester` | 只读 | 本科各学期课程成绩、学分、绩点、加权 GPA，以及官方实时 GPA、院系排名、专业排名与学期区间排名 |
| `fudan_jw_curriculum` | `view`（modules/summary/ongoing/detail） | 只读 | 模块进度、整体学分、在读课程或修读明细 |
| `fudan_jw_notices` | `keyword`, `since`, `limit`, `pages`（最多 5 页）, `refresh`（可选） | 只读 | 教务处公开通知列表（**无需登录**），返回标题、日期与原文链接 |
| `fudan_school_notices` | `source`（可选）, `keyword`, `limit`, `refresh`（可选） | 只读 | 免登录查全校 42 个部门与院系官网通知（含未来信息创新学院、研究生院、总务处等）；留空返回全部支持来源 |
| `fudan_school_notice_detail` | `url` | 只读 | 读取教务处及全校 42 个部门/院系官网通知正文、发布日期与附件链接（部分教务处正文必要时复用 UIS） |

### 2. eLearning / Canvas（`academic` 模块 · 5 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_elearning_courses` | `keyword`（可选） | 只读 | 列出当前账号在 eLearning 的课程与 `course_id` |
| `fudan_elearning_course_updates` | `course_id` 或 `course_name`，`kind`、`since`、`limit` | 只读 | 查课程近期动态（默认近 7 天公告与更新作业）、全部作业或课程公告 |
| `fudan_elearning_assignment_detail` | `course_id` 或 `course_name`，搭配 `assignment_id` 或 `assignment_title` | 只读 | 用名称或 ID 一次查询作业说明、提交方式、时间与附件。关键词匹配多项时最多返回 8 个候选，不自动选择 |
| `fudan_elearning_course_files` | `course_id`, `keyword`, `page`, `size` | 只读 | 按更新时间倒序列出课件元数据与 Canvas 预览链接 |
| `fudan_elearning_read_file` | `course_id`、`file_id`，可选 `first_page`、`page_count` | 只读 | 读取课内 PDF 的分页文本（最多 3 页、5 MiB，需服务端安装 Poppler 的 `pdftotext`；不支持 OCR） |

### 3. 校园空间与生活（`campus` 模块 · 11 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_classroom_availability` | `day`, `building`, `room`, `start_period`/`end_period` 或 `start_time`/`end_time` | 只读 | 复旦内网「在线课表」，列出无排课、已排课及状态未知教室 |
| `fudan_library_occupancy` | `keyword`（可选） | 只读 | 复旦各图书馆当前实时在馆人数、剩余可进人数与开放时间（**无需登录**） |
| `fudan_library_seats` | `day`, `area_id`, `library_name`, `start_time`, `end_time`, `limit`, `slot_id`（可选） | 只读 | 图书馆空间预约系统，支持分步查馆区、时段与空座 |
| `fudan_library_book_seat` | `day`, `area_id`, `start_time`, `end_time`, `seat` 或 `any_seat`（设为 `true`）, `slot_id`（可选） | **写入** | 明确授权后预约指定座号或指定区域与时段内任意一个实时空座 |
| `fudan_canteen_crowd` | `campus`（`邯郸`/`枫林`/`江湾`/`张江`） | 只读 | 复旦「食堂情况」实时就餐人数、容量与占用比例 |
| `fudan_dorm_electricity` | `records_limit`（默认 10）, `recharge_limit`（默认 10） | 只读 | 复旦宿舍当前剩余电量（度）、已用与总电量，及近期每日用电与电费充值历史 |
| `fudan_bus_schedule` | `from_campus`, `to_campus`, `holiday`, `after_time` | 只读 | 复旦校区间校车时刻表（`zlapp.fudan.edu.cn`，默认按今天是否周末自动选择） |
| `fudan_venue_availability` | `day`, `venue_id`, `venue_name`, `start_time`, `end_time` | 只读 | 体育场馆预约系统（专题 48），分步查场馆、各时段空余场地与可约状态 |
| `fudan_venue_book` | `day`, `venue_id`, `start_time`, `end_time`, `phone` | **写入** | 提交体育场馆预约；手机号为学校表单必填 |
| `fudan_venue_my_bookings` | `size` | 只读 | 本人体育场馆预约记录：预约号、场馆、场地、时段、状态与是否可取消 |
| `fudan_venue_cancel` | `appointment_id` | **写入** | 取消一条体育场馆预约；只取消当前仍可取消的时段 |

### 4. 校园一卡通（`ecard` 模块 · 1 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_ecard` | `action` (`balance`/`transactions`/`summary`), `start_day`, `end_day`, `page`, `pages`, `group_by`, `top_merchants` | 只读 | 查实时余额与卡状态（`balance`）、消费/充值/退款流水（`transactions`，默认近 30 天）或按月/日消费趋势与常消费商户汇总（`summary`，默认近 90 天） |

### 5. 旦挞茶楼与课评（`forum` 模块 · 11 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_forum_latest` | `division_id`（默认 1）, `limit`（默认 5，上限 10）, `tag`（可选）, `before`（可选） | 只读 | 旦挞茶楼按最近回复活动排序读取最新帖子，支持按精确标签筛选并展示帖子标签；`before` 填上一页结果给出的时间，接着读更早的 |
| `fudan_forum_search` | `keyword`, `limit`（默认 5，上限 20）, `scope` (`content`/`tags`), `offset` | 只读 | 旦挞茶楼搜正文（可用 `offset` 翻页）或搜标签（`scope=tags` 按关键词检索标签名与热度） |
| `fudan_forum_divisions` | `keyword`（可选） | 只读 | 读取旦挞茶楼当前可见板块列表（`division_id`、板块名称与说明），支持按关键词筛选 |
| `fudan_forum_thread` | `hole_id`, `limit`（默认 30，上限 50）, `offset` | 只读 | 返回匿名昵称 `anonyname`、楼号 `ranking`（主楼为 0）、操作 ID `floor_id`、赞数 `likes` 和本人点赞状态 `liked`（自动合并后端分页；首楼上限 20000 字，其余楼层节选上限 2000 字） |
| `fudan_forum_messages` | `unread_only`（默认 `true`）, `limit`（默认 20，上限 50）, `offset` | 只读 | 读取旦挞茶楼个人通知消息（默认未读），返回关联洞号、楼层摘要和回复人匿名昵称 |
| `fudan_forum_my` | `kind` (`favorites`/`subscriptions`/`holes`/`floors`), `limit`（默认 10，上限 50，`holes` 上限 10）, `offset`, `before`（仅 `holes`） | 只读 | 查看个人茶楼收藏（`favorites`）、关注订阅（`subscriptions`）、我发的洞（`holes`，用 `before` 翻页）与我发的回复（`floors`） |
| `fudan_forum_course_reviews` | `keyword` / `group_id` / `course_id`, `limit`（默认 10，上限 20） | 只读 | 查询旦挞课评（`danke.fduhole.com`），支持关键词检索课程（带 6 小时精简缓存）与查看往届评分和评价正文 |
| `fudan_forum_picture` | `url` | 只读 | 看帖子正文 `![](…)` 里的一张图片，经 WebVPN 读取原图并以图片形式返回；支持 PNG、JPEG、GIF、WebP，单张上限 7 MiB |
| `fudan_forum_reply` | `hole_id`, `content` | **写入** | 向指定茶楼洞号发送纯文本回复 |
| `fudan_forum_post` | `content`, `tags`（可选，1–10 个）, `division_id`（默认 1） | **写入** | 在旦挞茶楼指定板块发布新帖；支持带标签（留空自动补「默认」），不确定结果时不自动重发 |
| `fudan_forum_like` | `floor_id`, `liked`（默认 `true`） | **写入** | 经 WebVPN 点赞，`false` 取消点赞。原有点踩也会被清除。结果未知时不自动重发 |

### 6. 场馆任务与运行状态

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_venue_grab_schedule` | `day`、`venue_name`、`times`、`phone`（可选） | **写入** | 按使用日期、场馆和候选时段登记任务，默认复用已保存的手机号。需另行启用[定时抢场](deploy/venue.md#定时抢场)，每天北京时间 06:56:30 启动执行端，07:00 放号时提交。进入启动窗口后不再接受该批登记 |
| `fudan_venue_grab_status` | `task_id`（可选） | 只读 | 查看最近十条或指定任务。中断任务不自动重发，读取本人预约时按唯一匹配记录核对 |
| `fudan_venue_grab_cancel` | `task_id` | **写入** | 仅撤销尚未开始的本地任务。学校订单请用 `fudan_venue_cancel` |
| `fudan_system_status` | `probe`、`days`（均可选） | 只读 | 默认查看本地运行状态。指定 `probe` 可单独检查一个系统，`days` 可选 1、7、30 天 |

- 发布工具清单时，教务、茶楼、eLearning 只描述对应操作可能返回的字段，服务端仍校验完整模型。查 DDL 用 `fudan_academic_overview` 的 assignments 视图，指定作业的要求直接用详情工具。已知 ID 优先传 ID，按名称查询优先复用短期课程目录。学期列表缓存 6 小时、教学周 30 分钟、开课目录 5 分钟、教学大纲 1 小时，按北京时间日期及专用配置隔离，传 `refresh=true` 可刷新。图书馆人数继续缓存 10 秒。以上列表和公开通知在 Linux 进程间共用同一个有界 SQLite 缓存，有效命中直接读取，未命中才按键加锁并复查。强刷失败时本次报告错误，旧记录仅在原有效期内可读；成功后原子替换，空结果或超限结果清除旧值。默认 cached 与详细 shared_entries 统一统计当前配置下有效的共享条目。无定时刷新，不保存成绩、个人课表或作业正文。成绩、排名和培养方案可复用已校验的学期目录。
- Linux 的专用目录内用权限 0600 的 `jwgl-direct.json` 复用教务域登录态，空闲窗口约 30 分钟。仅在教务实际读取成功、可延长至少 1 分钟或 Cookie 发生变化时更新。单次登录最多复用 60 分钟，同时服从学校会话实际有效期和 Cookie 到期时间。命中缓存不会延期，到期后下次访问清理。清除会话会一并移除。eLearning 已有会话可独立读取课程、课程动态和作业详情，失效后回到独占认证流程。课程动态的 `limit` 可选 1–50 条，截断时返回 `truncated=true`。
- VPS 可用内存低于 240 MiB 时新进入的普通请求串行处理，低于 160 MiB 时暂停为普通请求新开浏览器。单个服务进程中同一只读工具在滚动 60 秒内连续三次返回 request_failed 后暂停 20 秒。场馆工具及抢场执行流程不参与上述限流。普通只读查询各阶段合计最多排队 15 秒，总执行预算（含排队）45 秒，日程汇总和文件阅读为 75 秒。取消后的清理可能另耗少量时间。状态探针、场馆、写入调用保留原有时限，不重放写入。
- 可在同一工具传 `days=1`、`7` 或 `30` 看分工具统计。全服务最多留最近 2,000 次记录，低频清理过期行。统计从 0.2.1 起单独记录，忽略早期夹杂测试的旧表。没有定时采集，记录不含参数、正文、账号和错误原文。磁盘忙时允许丢弃记录。
- `ms` 统计服务端处理时间，含排队，不含 GPT 传输和日志写入。P50/P95 为扣除排队的现场调用耗时，排除缓存、合并等待及排队超时。浏览器统计仅含本进程发起的启动。网络累计仅覆盖 HTTP 会话适配器与通知请求，认证累计只覆盖教务 CAS 和 eLearning 对应登录步骤，并发时不能直接相加。服务内存含 cgroup 文件缓存，与进程 RSS 口径不同。
- 校级及教务公开通知的列表跨连接复用 90 秒，可传 `refresh=true` 重新获取。最多 24 个键，单项上限 32 KiB。Linux 同一状态目录的公开通知列表最多同时发起两路查询。私人查询结果不进入该缓存。
- `fudan_elearning_course_updates` 可选 `course_name` 替代 `course_id`，按名称查询会多读一次课程列表。重名时最多返回 8 个候选。DDL 继续使用现有作业和日程工具。
- 本地时延库保留最近 2000 条调用统计，不存入参和正文。SQLite 时延库和列表缓存主文件分别限制为 1 MiB 和 1.5 MiB（既有超限文件不强制缩小，临时事务日志另计）。写入失败不阻断主查询。不对抢场任务库做容量裁剪。公用通知缓存 90 秒，图书馆人数缓存 10 秒。取数时间以 fetched_at 为准。
- 旧任务首次使用时导入 grab/tasks.sqlite3，原 tasks.json 仅作备份，运行 `clear-session` 时删除。升级后若有新任务，回滚旧程序前须核对两份记录，避免重复提交。

</details>

## 🚀 快速开始（4 步本地部署）

### 第 1 步：准备运行环境

| 依赖项 | 最低要求 | macOS 安装示例 | Ubuntu / Debian 安装示例 |
| :--- | :--- | :--- | :--- |
| **Python** | 3.11 及以上 | `brew install python@3.12` | `sudo apt install python3 python3-venv` |
| **uv** | 最新版包管理器 | `brew install uv` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| **浏览器** | Google Chrome 或 Chromium；Windows 没装 Chrome 时自动用系统自带的 Edge | 安装桌面版 [Google Chrome](https://www.google.com/chrome/) | 安装 Google Chrome 或 `sudo apt install chromium` |
| **Poppler**（可选） | 提供 `pdftotext`（用于公开排考 PDF 补充） | `brew install poppler` | `sudo apt install poppler-utils` |

> **说明**：若未安装 `pdftotext`，个人课表与教务「我的考试」等核心功能仍可正常使用，仅跳过公开排考 PDF 补充解析。

---

### 第 2 步：克隆项目并同步依赖

```sh
git clone https://github.com/Ykuang771/fudan-campus-mcp.git
cd fudan-campus-mcp
uv sync --locked
```

可选：运行单元测试验证环境是否就绪：

```sh
uv run --no-sync python -m unittest discover -s tests
```

---

使用 Secure MCP Tunnel 默认回环监控地址时，发布后可手动执行 `python3 -I deploy/wait-tunnel-ready.py`。它仅在本机检查当前隧道的就绪状态和近期成功轮询，最多等待 75 秒，不启动第二个客户端。就绪后仍需从实际连接器做一次只读调用和一次重复调用。状态检查不替代端到端验证。

### 第 3 步：首次登录与会话初始化

项目使用独立的专用浏览器 Profile 保存学校会话，不会读取你日常浏览器的 Cookie 或密码。请在项目根目录执行：

```sh
# macOS（推荐：自动为会话目录设置 Time Machine 备份排除）
./deploy/login-mac

# Linux 或通用方式
uv run --no-sync python -m fdu_mcp login
```

在弹出的专用浏览器及终端中，按你要使用的模块完成登记：

1. **教务 & eLearning**：在浏览器完成复旦 UIS 登录，待页面显示**本科个人课表**后，回到原终端输入 `jwgl` 并回车（看到 `已确认入口` 即成功）。
2. **校外使用 WebVPN 访问内网空教室**（可选）：改用 `login --webvpn` 启动登录，**保持专用浏览器窗口不要关闭**，通过 MCP 成功查询一次空教室以保存网关会话。
3. **图书馆座位查询 / 预约**（可选）：改用 `login --library` 启动，在浏览器进入图书馆空间预约首页后，回到终端输入 `library` 并回车保存会话。
4. **食堂与校园一卡通**（可选）：若需单独恢复食堂或饭卡会话，可分别使用 `login --canteen`（看到「食堂情况」后输入 `canteen`）或 `login --ecard`（看到一卡通「消费查询」页面即可直接查询）。
5. **体育场馆预约**（可选）：改用 `login --venue` 启动，在浏览器完成 UIS 登录并停在体育场馆预约页后，回到终端输入 `venue` 并回车验证，随后可用 `venue-check --day YYYY-MM-DD` 校验。
6. **旦挞茶楼（DanXi）**（可选）：若走学校 WebVPN 访问茶楼，先设置环境变量 `FDU_FORUM_CONNECTION=webvpn`；首次登录可在 `login --webvpn` 看到 WebVPN 首页后在终端输入 `forum` 完成登录，或直接使用 `uv run --no-sync python -m fdu_mcp forum-login`。
7. **完成退出**：在终端输入 `done` 并回车关闭登录浏览器。

> **关于登录保持**：关闭浏览器后，只要学校会话仍有效即可直接查询；若遇到会话过期，且未配置自动重登或触发了验证码 / 二次验证，再次运行 `login` 即可。
>
> **Windows 上用 Edge**：没装 Chrome 时自动使用。Edge 会自动用 Windows 的微软账号登录这个窗口，但项目启动它时已关闭同步。以后装了 Chrome 会改用 Chrome，可能要重新登录一次；浏览器打不开时先运行 `clear-session`。

---

### 第 4 步：选择启动方式与权限模式

运行 `python -m fdu_mcp serve --ecard` 开放全部 45 项。追加 `--read-only` 后只注册 37 项只读工具。省略 --ecard 则少一项。deploy/stdio 及 stdio.cmd 默认只读。只有在用户明确要求写入时才调用相应工具，参数齐备后直接执行。旧客户端需刷新工具列表。

## 🔌 接入各大 AI Agent / MCP 客户端

支持通过 **OpenAI Secure MCP Tunnel** 接入 ChatGPT / Dot，或通过标准 `stdio` 接入各类本地与远端 Agent 客户端。本地配置请将 `/绝对路径/to/fudan-campus-mcp` 替换为实际仓库路径，并建议将工具调用超时设为 **90 秒及以上**。

### 1. ChatGPT / Dot（通过 OpenAI Secure MCP Tunnel）

如果你希望在 **ChatGPT（网页端 / 移动端）** 或 **Dot** 中随时调用，可通过 **OpenAI Secure MCP Tunnel** 打通整条链路：

```text
ChatGPT / Dot  ──▶  OpenAI Secure MCP Tunnel  ──▶  自托管主机上的 Fudan Campus MCP
```

- **无需开放公网端口**：由运行 MCP 的主机主动向 OpenAI 发起出站 HTTPS 连接；若部署在常驻 Linux 主机或云服务器上，个人电脑关机后依然可以正常调用。
- **独立实例部署**：每位用户需在自己的机器上运行 `./deploy/stdio`（或 `serve`）与 `tunnel-client`，创建自己的 Tunnel，并使用自己的复旦 UIS 会话。

#### 第 1 步：创建 Tunnel 并启动 `tunnel-client`

1. 前往 [OpenAI Platform Tunnels 设置](https://platform.openai.com/settings/organization/tunnels) 创建一条 Tunnel，并准备仅具备 Tunnels 使用权限的运行密钥。
2. 在已完成本项目部署与 UIS 登录的主机上，参考官方 [Secure MCP Tunnel 文档](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) 启动 `tunnel-client`，将其对接至本项目的 `./deploy/stdio`（按需追加 `--module` 参数，或直接使用读写模式 `serve`）。

**后续发布**。只改 Python 实现时，已连接的工具会使用重新加载后的实现。工具增删、参数、说明或返回结构变化时，还要在 ChatGPT 网页版进入该插件的 Settings → Refresh tools，核对工具列表。旧对话可能仍引用先前的定义，建议在新对话验证。插件版本号和 Python 包版本独立。

对于由 systemd 托管、独占本机 8080 监控端口的单通道 Linux 部署，可在维护窗口执行 `python3 -I deploy/wait-tunnel-ready.py --reload-idle-stdio`，保留隧道，只替换空闲的 Python 子进程。适用于 `fudan-mcp-tunnel.service` 直接托管项目根目录下的 `.venv/bin/python -m fdu_mcp serve`，并且已在隔离环境确认客户端采用 `--mcp.stdio-failure-policy=restart`。默认不带参数只检查就绪状态。

- 先备份并验证待发布版本。避开预约窗口，在无新请求进入时操作。脚本检查队列、工作线程、命令计数、子进程和预约服务；检查与发送信号之间仍有极短的竞态。没有独占维护窗口时不要执行。
- 新子进程存活只说明进程已更换。通过连接器完成一次只读调用后再验收。失败时检查日志，必要时恢复备份、完整重启服务再运行默认检查。不要自动重放写入。调整隧道配置、环境变量或启动参数时仍需完整重启。

#### 第 2 步：在 ChatGPT 网页版添加为自定义插件

1. 使用浏览器打开 [ChatGPT Plugins 入口](https://chatgpt.com/plugins)（官方添加入口目前仅在网页版提供；如果在手机 App 中找不到入口，可用 Safari 或手机浏览器打开网页版操作）。
2. 点击 **＋ → Add custom MCP server**：
   - **名称**：填写 `Fudan-campus`（可自定义）
   - **Connection**：选择 **Tunnel**，并选中你刚才建好的隧道（若列表里看不到，请检查当前 ChatGPT 工作区是否已关联该 Tunnel，以及当前账号是否具备使用权限）
3. 点击 **Create as a plugin** 完成安装，并在插件详情中检查工具列表；之后如果 MCP 新增了工具，可在同一页面刷新同步。

#### 第 3 步：在 ChatGPT / Dot 中调用与首次联调

1. 新开一个对话，输入 `@` 并选择 **`Fudan-campus`**，即可直接提问：
   - *「查一条最新的复旦教务通知。」*（**推荐首次测试先问这一句**：该工具无需 UIS 登录，适合快速确认整条 Tunnel 链路已通）
   - *「用 Fudan-campus 查我下周的课表和已经发布的考试安排。」*
2. 如果查询课表时返回「需要重新登录」，回到运行 MCP 的主机，通过专用浏览器重新完成一次复旦 UIS 登录恢复会话即可。

> 参考文档：[OpenAI Custom MCP Server 接入说明](https://developers.openai.com/api/docs/guides/custom-mcp-server) · [Secure MCP Tunnel 文档](https://developers.openai.com/api/docs/guides/secure-mcp-tunnels) · [ChatGPT 移动端接入说明](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt)

---

### 2. Claude Code（CLI）

直接使用命令行注册（推荐先从只读 `academic` 模块或完整只读入口开始）：

```sh
# 默认入口（含教务、校园空间与茶楼，44 个工具，加 --read-only 为 36 个）
claude mcp add fudan-campus -- /绝对路径/to/fudan-campus-mcp/deploy/stdio

# 若只需教务与 eLearning（18 个工具）
claude mcp add fudan-campus -- /绝对路径/to/fudan-campus-mcp/deploy/stdio --module academic

# 全功能读写模式（含图书馆/体育馆预约、茶楼回帖与点赞、校园卡，45 个工具）
claude mcp add fudan-campus -- /绝对路径/to/fudan-campus-mcp/.venv/bin/python -m fdu_mcp serve --ecard
```

或者在项目根目录创建 `.mcp.json`（与团队或跨工具共享时注意不要提交个人路径）：

```json
{
  "mcpServers": {
    "fudan-campus": {
      "command": "/绝对路径/to/fudan-campus-mcp/deploy/stdio",
      "args": ["--module", "academic", "--module", "campus"]
    }
  }
}
```

---

### 3. Claude Desktop

打开 Claude Desktop 配置文件：
- **macOS**：`~/Library/Application Support/Claude/claude_desktop_config.json`
- **Linux**：`~/.config/Claude/claude_desktop_config.json`

添加如下配置并重启 Claude Desktop：

```json
{
  "mcpServers": {
    "fudan-campus": {
      "command": "/绝对路径/to/fudan-campus-mcp/deploy/stdio",
      "args": ["--module", "academic", "--module", "campus"]
    }
  }
}
```

---

### 4. OpenAI Codex（CLI / Desktop App）

编辑 `~/.codex/config.toml`（仓库内同时提供模板 [deploy/codex.toml.example](deploy/codex.toml.example)）：

```toml
[mcp_servers.fudan_campus]
command = "/绝对路径/to/fudan-campus-mcp/deploy/stdio"
args = ["--module", "academic"]
startup_timeout_sec = 20
tool_timeout_sec = 90
```

> 若需开放全部默认只读工具（教务 + 校园空间），删除 `args` 一行即可；若需开放图书馆预约工具，参考上文[权限对照表](#第-4-步选择启动方式与权限模式)修改 `command` 与 `args`。

---

### 5. Cursor

编辑全局配置 `~/.cursor/mcp.json`（或当前工作区 `.cursor/mcp.json`），在 Cursor Settings → **MCP** 中刷新启用：

```json
{
  "mcpServers": {
    "fudan-campus": {
      "command": "/绝对路径/to/fudan-campus-mcp/deploy/stdio",
      "args": ["--module", "academic", "--module", "campus"]
    }
  }
}
```

---

### 6. VS Code（GitHub Copilot Agent Mode）

在工作区创建 `.vscode/mcp.json`（或通过 Command Palette 运行 `MCP: Open User Configuration`）：

```json
{
  "servers": {
    "fudan-campus": {
      "type": "stdio",
      "command": "/绝对路径/to/fudan-campus-mcp/deploy/stdio",
      "args": ["--module", "academic", "--module", "campus"]
    }
  }
}
```

---

### 7. Windsurf / Antigravity / Cline / Cherry Studio 等其他客户端

所有支持标准 `stdio` 的客户端均可采用以下通用 JSON 配置：

```json
{
  "mcpServers": {
    "fudan-campus": {
      "command": "/绝对路径/to/fudan-campus-mcp/deploy/stdio",
      "args": ["--module", "academic", "--module", "campus"]
    }
  }
}
```

若使用图形化设置界面（如 **Cherry Studio**），按以下字段填写即可：
- **类型（Type）**：`STDIO`
- **命令（Command）**：`/绝对路径/to/fudan-campus-mcp/deploy/stdio`
- **参数（Arguments）**：每行一个，例如 `--module`、换行 `academic`

---

### 8. 进阶：接入远端 Linux 服务器（SSH stdio）

如果你的环境部署在一台远端 Linux 主机（例如校园网内主机或固定 VPS）上，无需暴露公网 HTTP 端口，可直接通过 SSH 通道拉起远端 stdio：

<details>
<summary><strong>点击查看 SSH stdio 配置示例（以 Codex / 通用 JSON 为例）</strong></summary>

1. 确保在远端主机已完成依赖安装、首次桌面登录（可通过 SSH 转发 X11 / 临时 VNC 完成）及密钥免密登录（`BatchMode=yes`）。
2. 在本机客户端配置中用 `ssh` 作为启动命令：

**OpenAI Codex（`~/.codex/config.toml`）：**

```toml
[mcp_servers.fudan_campus]
command = "/usr/bin/ssh"
args = [
  "-T",
  "-o", "BatchMode=yes",
  "your-ssh-host-alias",
  "/opt/fudan-course-mcp/deploy/stdio"
]
startup_timeout_sec = 20
tool_timeout_sec = 90
```

**Claude Desktop / Cursor / 通用 JSON：**

```json
{
  "mcpServers": {
    "fudan-campus": {
      "command": "/usr/bin/ssh",
      "args": [
        "-T",
        "-o", "BatchMode=yes",
        "your-ssh-host-alias",
        "/opt/fudan-course-mcp/deploy/stdio"
      ]
    }
  }
}
```

</details>

---

## 🔐 进阶配置（自动重登、Linux ）

<details>
<summary><strong>macOS：配置系统钥匙串（Keychain）实现 UIS 自动重登</strong></summary>

当学校会话过期并跳转回官方 UIS 登录页时，允许工具自动读取本机钥匙串并提交一次登录（若页面出现验证码或二次确认，仍需运行 `./deploy/login-mac` 人工完成）：

```sh
# 1. 编译本机钥匙串助手
./deploy/build-keychain-mac

# 2. 在无回显的终端提示中存入复旦学号与密码
uv run --no-sync python -m fdu_mcp store-login

# 如需移除钥匙串中的凭据
uv run --no-sync python -m fdu_mcp forget-login
```

> 自动重登仅在未触发验证码且未存在失败冷却标记时执行一次；手动登录并输入 `jwgl` 后会自动重置冷却标记。

</details>

<details>
<summary><strong>Windows：配置 DPAPI 托管 UIS 凭据和食堂动态口令</strong></summary>

在项目目录通过交互终端运行 `uv run --no-sync python -m fdu_mcp store-login` 保存 UIS 凭据。已在 UIS 绑定动态口令的账号，可以另用 `store-otp` 保存食堂自动重登所需种子。用 `forget-otp` 移除种子，或用 `forget-login` 一并移除账号凭据和种子。

状态目录为 `%LOCALAPPDATA%\fudan-course-mcp`。DPAPI 快照只保留学校明确设定有效期且仍有效的复旦 Cookie。只在当前浏览器会话内有效的 Cookie 会随会话结束。浏览器沿用系统代理设置。

</details>

<details>
<summary><strong>Linux：使用 systemd-creds 托管加密凭据与 sudoers 隔离</strong></summary>

仓库 [deploy/](deploy/) 目录提供了适用于 Linux 服务账户的凭据托管脚手架（默认按专用用户 `fdu-mcp` 与安装目录 `/opt/fudan-course-mcp` 编写）：

- [deploy/rn-credentials-admin.py](deploy/rn-credentials-admin.py)：使用 `systemd-creds --with-key=host` 将凭据加密写入 `/var/lib/fudan-mcp-secrets/`（权限 `0700` / `0600`）。
- [deploy/read-rn-credential](deploy/read-rn-credential)：仅供服务账户只读解密调用。
- [deploy/rn-credentials.sudoers](deploy/rn-credentials.sudoers)：限制普通服务账户仅可执行固定读取脚本（配置后请用 `visudo -cf` 校验语法）。

> ⚠️ **启用 sudoers 前先收回写权限**：这条规则让 `fdu-mcp` 免密以 root 身份运行读取脚本。只要服务账户能改写这些脚本，或能在安装目录和 `deploy/` 里替换文件，就等于拿到了 root。脚本和这两级目录必须归 root 所有，且服务账户不可写。

```sh
cd /opt/fudan-course-mcp
sudo chown root:root . deploy deploy/read-rn-credential deploy/read-rn-forum-credential deploy/rn-credentials-admin.py
sudo chmod 755 . deploy deploy/read-rn-credential deploy/read-rn-forum-credential deploy/rn-credentials-admin.py
sudo visudo -cf deploy/rn-credentials.sudoers
sudo install -o root -g root -m 0440 deploy/rn-credentials.sudoers /etc/sudoers.d/fdu-mcp-credentials
sudo visudo -c
```

此后更新代码也要由管理员执行，更新后重新运行上面的 `chown` 和 `chmod`。

- **写入 UIS / 茶楼凭据示例（由管理员执行，通过 stdin 传入单行 JSON，避免进入 shell 历史）：**

```sh
sudo /opt/fudan-course-mcp/deploy/rn-credentials-admin.py store
# 在标准输入提供 {"username": "学号", "password": "密码"} 后按 Ctrl+D

# 若需托管旦挞茶楼凭据：
sudo /opt/fudan-course-mcp/deploy/rn-credentials-admin.py store-forum

# 移除凭据
sudo /opt/fudan-course-mcp/deploy/rn-credentials-admin.py remove
```

</details>

<details>
<summary><strong>旦挞茶楼（DanXi / forum 模块）接入说明</strong></summary>

1. **WebVPN 直连模式（推荐）**：启动 MCP 时设置环境变量 `FDU_FORUM_CONNECTION=webvpn`，茶楼接口通过复旦 WebVPN 固定路由访问（网关 Cookie 保存在状态目录 `forum/gateway-session.json`，茶楼令牌保存在 `forum/webvpn-token.json`，权限均限制为 `0600`）。
2. **查看网关会话状态**：运行 `uv run --no-sync python -m fdu_mcp forum-session-status` 可查看网关 Cookie 更新与到期时间（不输出 Cookie 值或凭据）。
3. **本地 CLI 模式（可选）**：若已在本地安装 `danta` CLI，可将其绝对路径设为 `FDU_FORUM_CLI` 环境变量并初始化 CLI 会话。
4. 使用前请确认遵守 [旦挞社区服务使用协议](https://danxi.fduhole.com/doc/community-user-agreement)，帖子正文仅作只读数据展示（首楼上限 20000 字，其余楼层及搜索节选上限 2000 字）。

</details>

<details>
</details>

## 🏟️ 体育场馆模块（booking.fudan.edu.cn）

入口在专题页，不在根路径：

```
https://booking.fudan.edu.cn/reservation/fe/site/special/special?id=48
```

优先使用有效的学校会话，遇到需页面验证时在写入前回退浏览器。提交结果不明时核对订单。

接口表、取消接口与已知状态见 [deploy/venue.md](deploy/venue.md)。

### 首次使用

```sh
# 打开专用浏览器完成 UIS 登录，停在体育场馆预约页；输入 venue 验证会话，再 done 退出
uv run --no-sync python -m fdu_mcp login --venue

# 用真实调用校验
uv run --no-sync python -m fdu_mcp venue-check --day 2026-12-08
```

### 工具用法

```
fudan_venue_availability(day="2026-12-08")                              → 场馆列表与 ID
fudan_venue_availability(day="2026-12-08", venue_name="北区 羽毛球")     → 按名称筛场馆
fudan_venue_availability(day="2026-12-08", venue_id="938")               → 各时段还有哪几片场地空着
fudan_venue_availability(day="2026-12-08", venue_id="938",
                         start_time="19:00", end_time="20:00")           → 该时段是否可约
fudan_venue_book(day=..., venue_id=..., start_time=..., end_time=...,
                 phone="13800138000")                      → 真实提交
fudan_venue_my_bookings(size=10)                                         → 我的预约与可否取消
fudan_venue_cancel(appointment_id="981155")                → 取消预约
```


---
## 🧭 返回状态与缓存机制

所有工具均返回结构化状态码与北京时间抓取时间（`fetched_at`），便于 Agent 准确判断是否需要重试或提示用户：

| 状态码 | 含义与建议处理 |
| :--- | :--- |
| `ok` | 查询成功并获取到结果 |
| `empty` | 请求成功，但当前查询范围内无记录 |
| `login_required` | 学校会话已过期或需要人工验证，请运行 `login` 重新登录 |
| `unsupported` | 对应模块或凭据尚未配置 |
| `request_failed` | 网络超时、HTTP 异常或专用浏览器正被另一进程占用 |
| `structure_changed` | 已拿到页面或接口响应，但学校页面结构变化导致解析失败 |
| `invalid_input` | 参数格式有误 |
| `partial` | 仅部分数据源成功 |

**本地缓存与会话复用策略**：
- 个人课表、作业、公告、食堂、校园卡流水、茶楼均为**实时读取**，不做陈旧数据兜底。
- 教务和 eLearning 的 HTTP 连接空闲复用期分别为 65 秒和 165 秒，WebVPN 为 20 秒，每个连接池最多保留 2 个空闲连接。各请求分开管理 Cookie，不发定时保活请求。茶楼通过 WebVPN 只读查询时，若已保存的网关会话失效且当前没有可用的浏览器上下文，可使用原有 UIS 登录流程续期一次，保留人工登录保护。写入超时不自动重试。公开排考在没有待补查教学班时跳过 PDF 下载与解析。
- 在同一 MCP 进程内会优先复用已认证的教务、校园服务（`my.fudan.edu.cn` / `zlapp.fudan.edu.cn`）与 WebVPN HTTP 会话，避免每次查询重复拉起 Chromium 进程。
- 仅**空教室楼栋目录**与**教务处公开排考 PDF 解析文本**会在本地状态目录缓存 **6 小时**，以减少重复下载耗时；所有结果均附带真实 `fetched_at`。

---

## 🔒 隐私与安全

- **独立会话沙箱**：浏览器数据存放在专用状态目录（macOS：`~/Library/Application Support/fudan-course-mcp`；Linux：`~/.local/state/fudan-course-mcp`），权限强制 `0700`，已禁用自动填充、密码管理器与云同步，macOS 通过 `./deploy/login-mac` 自动排除 Time Machine 备份。
- **最小权限原则**：[deploy/stdio](deploy/stdio) 默认启用 `--read-only`，且支持通过 `--module` 隔离不使用的能力。
- **清除本地会话** 会删除专用浏览器、各模块的登录会话（含茶楼令牌）和已结束的抢场任务。未确认的预约保留核对信息并移除手机号。待执行任务保留联系人手机号，请在抢场前重新登录场馆，不需要的任务先用 `fudan_venue_grab_cancel` 撤销。已保存的账号密码和动态口令种子不会清除，须按上文「进阶配置」另行移除。

  ```sh
  # 需先关闭登录中的专用浏览器
  uv run --no-sync python -m fdu_mcp clear-session --yes
  ```

---

## ❓ 常见问题

<details>
<summary><strong>1. 为什么在客户端里第一次调用工具经常超时？</strong></summary>

- 首次冷启动 Chromium 或同时聚合教务 + eLearning（如 `fudan_academic_overview`）时，学校站点跳转可能需要 15–35 秒。
- 请务必将客户端的工具超时（如 Codex 的 `tool_timeout_sec`）设为 **90 秒或更高**。

</details>

<details>
<summary><strong>2. 提示 login_required 或遇到验证码怎么办？</strong></summary>

- 在运行 MCP 的机器上重新执行 `./deploy/login-mac`（或 `uv run --no-sync python -m fdu_mcp login`），在弹出的浏览器中人工完成验证码、扫码或二次验证。
- 看到个人课表后输入 `jwgl`，再输入 `done` 退出即可继续使用。

</details>

<details>
<summary><strong>3. 校外查空教室提示无法连接怎么办？</strong></summary>

- 复旦「在线课表」仅限校内网或学校 WebVPN 访问。校外使用时，请用 `uv run --no-sync python -m fdu_mcp login --webvpn` 登录学校 WebVPN，并在保持该浏览器开启时先让 Agent 查一次空教室以建立网关会话。

</details>

<details>
<summary><strong>4. 为什么没有返回公开排考补充信息？</strong></summary>

- 公开排考 PDF 解析依赖 Poppler 的 `pdftotext` 命令。请确认本机已安装 `poppler`（macOS）或 `poppler-utils`（Linux）。缺少该工具不会影响个人教务考试查询。

</details>

---

## 📄 许可证与致谢

- 本项目基于 [MIT License](LICENSE) 开源。
- 校园服务接口调研与工具设计参考了以下优秀开源项目：
  - [DanXi](https://github.com/DanXi-Dev/DanXi) · [danta-cli](https://github.com/DanXi-Dev/danta-cli)
  - [fdu-cli](https://github.com/sjy0630/fdu-cli)
  - [iCourseNotes](https://github.com/Lucasuiii/iCourseNotes)
