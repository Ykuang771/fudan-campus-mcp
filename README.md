<div align="center">

# Fudan Campus MCP · 复旦校园 MCP

**为复旦大学学生打造的个人自托管校园服务 MCP Server**

支持 **ChatGPT / Dot（OpenAI Secure MCP Tunnel）**，以及 **Claude Code、Claude Desktop、Codex、Cursor、VS Code** 等主流 MCP 客户端，一句话查询课表、作业 DDL、教学大纲、空教室、图书馆座位、食堂人流、校园卡消费流水、旦挞茶楼。

[![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-stdio%20%7C%20Tunnel-10A37F)](https://modelcontextprotocol.io/)
[![Platform](https://img.shields.io/badge/Platform-macOS%20%7C%20Linux%20%7C%20Windows-555555)]()
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

[你可以这样问](#-你可以这样问你的-agent) · [功能与工具](#-功能概览与工具清单) · [快速部署](#-快速开始4-步本地部署) · [接入各大 Agent](#-接入各大-ai-agent--mcp-客户端) · [进阶配置](#-进阶配置自动重登linux-) · [FAQ](#-常见问题)

</div>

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

服务端共提供 **41 项工具**，划分为 `academic`、`campus`、`ecard`、`forum` 四个模块，支持按需加载和只读隔离。

| 模块 | 工具数 | 核心能力 | 登录 / 前提 | 默认读写属性 |
| :--- | :---: | :--- | :--- | :--- |
| **`academic`** | 18 | 日程与待办汇总、周课表、个人考试与公开排考、个人成绩与 GPA、培养方案完成情况、教务处与全校 42 个部门/院系官网通知、开课与教学大纲、eLearning 课程/动态/作业/公告/课件 | 复旦 UIS（教务处及全校 42 个部门/院系通知均无需登录） | 全部只读 |
| **`campus`** | 14 | 在线课表空教室、图书馆实时在馆人数/空座/预约、体育场馆可约查询/预约/取消、食堂实时人数、宿舍剩余电量与用电/充值记录、校区间校车时刻表、定时预约 | 图书馆在馆人数免登录；空教室需校园网或 WebVPN；其余需 UIS 会话 | 9 只读 + 5 写入（预约与取消均需明确授权） |
| **`ecard`** | 1 | 复旦校园一卡通实时余额、消费/充值/退款流水查询与消费趋势汇总 | 复旦 UIS（需显式加 `--ecard` 或 `--module ecard`） | 全部只读 |
| **`forum`** | 7 | 旦挞茶楼最新帖/搜正文/搜标签/读洞、个人未读回复消息、收藏/关注/本人发帖与回复、旦挞课评检索与评价读取、指定洞号回复 | 复旦 WebVPN + 旦挞茶楼账号（需设 `FDU_FORUM_CONNECTION=webvpn`）或本地 `danta` CLI | 6 只读 + 1 写入 |

<details>
<summary><strong>点击展开全部 41 项工具明细（含参数与数据源说明）</strong></summary>

### 1. 教务与日程（`academic` 模块 · 13 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_academic_overview` | `window` (`today`/`tomorrow`/`next_week`/`week`/`next_7_days`/`overdue`), `view` (`agenda`/`assignments`/`todo`), `course_keyword` | 只读 | 聚合课表、个人考试、公开排考与 eLearning 作业截止；`todo` 区分待交与待核对状态 |
| `fudan_weekly_timetable` | `week`, `semester_id`（可选） | 只读 | 本科个人课表（按教学周与实际北京时间日期返回节次、教室） |
| `fudan_course_exams` | `include_finished`（默认 `false`） | 只读 | 教务「我的考试」为主，并补充已核实学期的教务公开排考 PDF 条目 |
| `fudan_jw_semesters` | 无 | 只读 | 本科教务学期列表、学期 ID、首个教学周周一与当前学期 |
| `fudan_jw_teaching_week` | `day`（默认今天）, `semester_id` | 只读 | 按北京时间定位指定日期所属教学周及周一至周日范围 |
| `fudan_jw_selected_courses` | `semester_id`（可选） | 只读 | 当前或指定学期已排课课程与教学班代码 |
| `fudan_jw_lessons` | `keyword`, `semester_id`, `page`, `size` | 只读 | 本科全校开课查询（教学班 ID、教师、学分、限选/已选人数、考核方式、授课语言等） |
| `fudan_jw_syllabus` | `lesson_id` | 只读 | 读取指定教学班的教学大纲与考核方式 |
| `fudan_jw_grades` | `semester_id`（可选）, `include_rank`（默认 `true`）, `rank_start_semester`, `rank_end_semester` | 只读 | 本科各学期课程成绩、学分、绩点、加权 GPA，以及官方实时 GPA、院系排名、专业排名与学期区间排名 |
| `fudan_jw_curriculum` | 无 | 只读 | 个人本科培养方案完成情况（各模块应修/已修/尚需学分及修读明细） |
| `fudan_jw_notices` | `keyword`, `since`, `limit`, `pages`（最多 5 页） | 只读 | 教务处公开通知列表（**无需登录**），返回标题、日期与原文链接 |
| `fudan_school_notices` | `source`（可选）, `keyword`, `limit` | 只读 | 免登录查全校 42 个部门与院系官网通知（含未来信息创新学院、研究生院、总务处等）；留空返回全部支持来源 |
| `fudan_school_notice_detail` | `url` | 只读 | 读取教务处及全校 42 个部门/院系官网通知正文、发布日期与附件链接（部分教务处正文必要时复用 UIS） |

### 2. eLearning / Canvas（`academic` 模块 · 5 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_elearning_courses` | `keyword`（可选） | 只读 | 列出当前账号在 eLearning 的课程与 `course_id` |
| `fudan_elearning_course_updates` | `course_id`, `kind` (`all`/`assignments`/`announcements`), `since`（可选） | 只读 | 查课程近期动态（默认近 7 天公告与更新作业）、全部作业或课程公告 |
| `fudan_elearning_assignment_detail` | `course_id`, `assignment_id` | 只读 | 作业详细说明、提交方式、开放/关闭时间、可提交状态与附件 |
| `fudan_elearning_course_files` | `course_id`, `keyword`, `page`, `size` | 只读 | 按更新时间倒序列出课件元数据与 Canvas 预览链接 |
| `fudan_elearning_read_file` | `course_id`、`file_id`，可选 `first_page`、`page_count` | 读取课内 PDF 的分页文本（最多 3 页、5 MiB，需服务端安装 Poppler 的 `pdftotext`；不支持 OCR） |

### 3. 校园空间与生活（`campus` 模块 · 11 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_classroom_availability` | `day`, `building`, `room`, `start_period`/`end_period` 或 `start_time`/`end_time` | 只读 | 复旦内网「在线课表」，列出无排课、已排课及状态未知教室 |
| `fudan_library_occupancy` | `keyword`（可选） | 只读 | 复旦各图书馆当前实时在馆人数、剩余可进人数与开放时间（**无需登录**） |
| `fudan_library_seats` | `day`, `area_id`, `library_name`, `start_time`, `end_time`, `limit` | 只读 | 图书馆空间预约系统，支持分步查馆区、时段与空座 |
| `fudan_library_book_seat` | `day`, `area_id`, `start_time`, `end_time`, `seat` 或 `any_seat=true` | **写入** | 明确授权后预约指定座号或指定区域与时段内任意一个实时空座 |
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

### 5. 旦挞茶楼与课评（`forum` 模块 · 7 项）

| 工具名 | 核心参数 | 属性 | 数据源与说明 |
| :--- | :--- | :---: | :--- |
| `fudan_forum_latest` | `division_id`（默认 1）, `limit`（默认 5，上限 10）, `tag`（可选） | 只读 | 旦挞茶楼按最近回复活动排序读取最新帖子，支持按精确标签筛选并展示帖子标签 |
| `fudan_forum_search` | `keyword`, `limit`（默认 5，上限 20）, `scope` (`content`/`tags`) | 只读 | 旦挞茶楼搜正文或搜标签（`scope=tags` 按关键词检索标签名与热度） |
| `fudan_forum_thread` | `hole_id`, `limit`（默认 30，上限 50）, `offset` | 只读 | 旦挞茶楼单洞楼层分页读取（自动合并后端分页；首楼上限 20000 字，其余楼层节选上限 2000 字） |
| `fudan_forum_messages` | `unread_only`（默认 `true`）, `limit`（默认 20，上限 50） | 只读 | 读取旦挞茶楼个人通知消息（默认未读），返回关联洞号与楼层摘要 |
| `fudan_forum_my` | `kind` (`favorites`/`subscriptions`/`holes`/`floors`), `limit`（默认 10，上限 50）, `offset` | 只读 | 查看个人茶楼收藏（`favorites`）、关注订阅（`subscriptions`）、我发的洞（`holes`）与我发的回复（`floors`） |
| `fudan_forum_course_reviews` | `keyword` / `group_id` / `course_id`, `limit`（默认 10，上限 20） | 只读 | 查询旦挞课评（`danke.fduhole.com`），支持关键词检索课程（带 6 小时精简缓存）与查看往届评分和评价正文 |
| `fudan_forum_reply` | `hole_id`, `content` | **写入** | 向指定茶楼洞号发送纯文本回复 |

### 6. 场馆任务与运行状态

- `fudan_venue_grab_schedule` 按场地使用日期、场馆与候选时段登记。北京时间 06:56:30 启动，07:00 放号。进入启动窗口后不再接受该批登记。
- `fudan_venue_grab_status` 查看最近十条或指定任务。中断任务不自动重发，读取本人预约时按唯一匹配记录核对。
- `fudan_venue_grab_cancel` 仅撤销尚未开始的本地任务。学校订单请用 `fudan_venue_cancel`。
- `fudan_system_status` 默认读取本地状态。可用 probe 指定 academic、library、venue、forum、ecard、elearning 或 canteen 之一进行只读实测。
- 可在同一工具传 `days=1`、`7` 或 `30` 看分工具统计。全服务最多留最近 2,000 次记录，低频清理过期行。统计从 0.2.1 起单独记录，忽略早期夹杂测试的旧表。没有定时采集，记录不含参数、正文、账号和错误原文。磁盘忙时允许丢弃记录。
- `ms` 统计服务端处理时间，含排队，不含 GPT 传输和日志写入。P50/P95 为扣除排队的现场调用耗时，排除缓存、合并等待及排队超时。浏览器统计仅含本进程发起的启动。网络累计仅覆盖 HTTP 会话适配器与通知请求，认证累计只覆盖教务 CAS 和 eLearning 对应登录步骤，并发时不能直接相加。服务内存含 cgroup 文件缓存，与进程 RSS 口径不同。
- 校级及教务公开通知的列表跨连接复用 90 秒，可传 `refresh=true` 重新获取。最多 24 个键，单项上限 32 KiB。Linux 同一状态目录的公开通知列表最多同时发起两路查询。私人查询结果不进入该缓存。
- `fudan_elearning_course_updates` 可选 `course_name` 替代 `course_id`，按名称查询会多读一次课程列表。重名时最多返回 8 个候选。DDL 继续使用现有作业和日程工具。
- 本地时延库保留最近 2000 条调用统计，不存入参和正文。公用通知缓存 90 秒，图书馆人数缓存 10 秒。取数时间以 fetched_at 为准。
- 旧任务首次使用时导入 grab/tasks.sqlite3，原 tasks.json 仅作备份。升级后若有新任务，回滚旧程序前须核对两份记录，避免重复提交。

</details>

## 🚀 快速开始（4 步本地部署）

### 第 1 步：准备运行环境

| 依赖项 | 最低要求 | macOS 安装示例 | Ubuntu / Debian 安装示例 |
| :--- | :--- | :--- | :--- |
| **Python** | 3.11 及以上 | `brew install python@3.12` | `sudo apt install python3 python3-venv` |
| **uv** | 最新版包管理器 | `brew install uv` | `curl -LsSf https://astral.sh/uv/install.sh \| sh` |
| **浏览器** | Google Chrome 或 Chromium | 安装桌面版 [Google Chrome](https://www.google.com/chrome/) | 安装 Google Chrome 或 `sudo apt install chromium` |
| **Poppler**（可选） | 提供 `pdftotext`（用于公开排考 PDF 补充） | `brew install poppler` | `sudo apt install poppler-utils` |

> **说明**：若未安装 `pdftotext`，个人课表与教务「我的考试」等核心功能仍可正常使用，仅跳过公开排考 PDF 补充解析。

---

### 第 2 步：克隆项目并同步依赖

```sh
git clone https://github.com/Lucasuiii/fudan-campus-mcp.git
cd fudan-campus-mcp
uv sync --locked
```

可选：运行单元测试验证环境是否就绪：

```sh
uv run --no-sync python -m unittest discover -s tests
```

---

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

---

### 第 4 步：选择启动方式与权限模式

运行 `python -m fdu_mcp serve --ecard` 开放全部 41 项。追加 `--read-only` 后只注册 35 项只读工具。省略 --ecard 则少一项。deploy/stdio 及 stdio.cmd 默认只读。只有在用户明确要求写入时才调用相应工具，参数齐备后直接执行。旧客户端需刷新工具列表。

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
# 默认入口（含教务、校园空间与茶楼，40 个工具；加 --read-only 为 34 个）
claude mcp add fudan-campus -- /绝对路径/to/fudan-campus-mcp/deploy/stdio

# 若只需教务与 eLearning（18 个工具）
claude mcp add fudan-campus -- /绝对路径/to/fudan-campus-mcp/deploy/stdio --module academic

# 全功能读写模式（含图书馆/体育馆预约、茶楼回帖、校园卡，41 个工具）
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
- 在同一 MCP 进程内会优先复用已认证的教务、校园服务（`my.fudan.edu.cn` / `zlapp.fudan.edu.cn`）与 WebVPN HTTP 会话，避免每次查询重复拉起 Chromium 进程。
- 仅**空教室楼栋目录**与**教务处公开排考 PDF 解析文本**会在本地状态目录缓存 **6 小时**，以减少重复下载耗时；所有结果均附带真实 `fetched_at`。

---

## 🔒 隐私与安全

- **独立会话沙箱**：浏览器数据存放在专用状态目录（macOS：`~/Library/Application Support/fudan-course-mcp`；Linux：`~/.local/state/fudan-course-mcp`），权限强制 `0700`，已禁用自动填充、密码管理器与云同步，macOS 通过 `./deploy/login-mac` 自动排除 Time Machine 备份。
- **最小权限原则**：[deploy/stdio](deploy/stdio) 默认启用 `--read-only`，且支持通过 `--module` 隔离不使用的能力。
- **一键清除本地会话**：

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
