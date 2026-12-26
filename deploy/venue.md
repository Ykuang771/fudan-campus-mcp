# 体育场馆模块（booking.fudan.edu.cn）

## 站点结构

体育场馆预约挂在「专题 48」下，入口不在根路径：

```
https://booking.fudan.edu.cn/reservation/fe/site/special/special?id=48
```

根路径 `/` 返回 `404 page not found` 是正常的，不需要处理。

| 用途 | 请求 |
| :--- | :--- |
| 场馆列表 | `GET /reservation/api/topic/resource-list?id=48&pageSize=200` |
| 场馆日历 | `GET /reservation/site/resource/calendar?id=<group>&collective=0&date={"start_date":..,"end_date":..}` |
| 提交预约 | `POST /reservation/site/resource/launch`（multipart/form-data） |
| 预约记录 | `GET /reservation/site/appointment/appointment-list?p=1&pageSize=20&type=0` |
| 取消预约 | `POST /reservation/site/appointment/appointment-cancel`（multipart/form-data） |
| 登录态探测 | `GET /reservation/site/appointment/appointment-list?p=1&pageSize=1&type=0` |

响应统一是 `{"e":"OK","d":...}`；`e != "OK"` 时 `m` 里是给人看的原因（如「不在服务时间」「您有未结束的预约」）。

## 会话和回退

查询和定时任务优先验证已登录的轻量会话。只读预检不通过时改用浏览器。限流停止本批，写入结果不明先核对，禁止自动重放。预热只进行读取。

## 代理

本项目的浏览器默认 `--no-proxy-server` 直连。2026-12 实测：系统代理会把 `booking.fudan.edu.cn` 的响应整个换掉（返回空 400），直连才能拿到真实的 412 质询页。确实要走代理时设 `FDU_MCP_KEEP_PROXY=1`。

## 首次使用

```sh
uv run --no-sync python -m fdu_mcp login --venue
```

浏览器完成 UIS 登录后停在体育场馆预约页，输入 `venue` 验证会话（打印场馆数），`done` 退出。之后：

```sh
uv run --no-sync python -m fdu_mcp venue-check --day 2026-12-08
```

### 自动登录

预约系统有独立的 CAS service（`/reservation/api/login/cas`），和其它模块的 UIS 会话不是一个。未登录时 `venue.ready()` 会自己跳一次：

```
/reservation/... 未认证
  → https://id.fudan.edu.cn/authserver/login?service=<reservation/api/login/cas>
  → 用 DPAPI 里的凭据提交一次（未触发验证码时）
  → 跳回预约页，拿到 reservation_uid / reservation_vd
```

若页面出现验证码或二次验证，`submit_password` 返回 False，工具报 `login_required`——此时用 `login --venue` 人工过一次即可。自动登录每次只提交一次，失败会留下 `automatic-login.pending` 标记，人工登录成功后自动清除。

## 工具

| 调用 | 行为 |
| :--- | :--- |
| `fudan_venue_availability(day)` | 场馆列表与 ID |
| `fudan_venue_availability(day, venue_name="北区 羽毛球")` | 按名称关键词筛场馆 |
| `fudan_venue_availability(day, venue_id="938")` | 当天每个时段还有哪几片场地空着 |
| `fudan_venue_availability(day, venue_id, start_time, end_time)` | 该时段是否可约 |
| `fudan_venue_book(day, venue_id, start_time, end_time, phone)` | 真实提交 |
| `fudan_venue_my_bookings(size)` | 预约记录：预约号、场馆、场地、时段、状态、可否取消 |
| `fudan_venue_cancel(appointment_id)` | 取消预约 |

`fudan_venue_book` 在 缺手机号或缺时段时直接返回 `invalid_input`，一个请求都不发。手机号是学校预约表单的必填项，字段名「手机号」。

`fudan_venue_cancel` 会核对学校状态。取消前会先读一次预约记录，只把 `can_cancel` 为真的 `detail_id` 发给服务端；没有可取消时段时返回 `unavailable` 且不发请求。

## 取消接口

```
POST /reservation/site/appointment/appointment-cancel
  appointment_id        = "981155"
  appointment_detail_id = "[1184239]"      ← JSON 数组，逐个 detail_id
```

`can_cancel` 与 `cancel_verdict.allowed` 决定能不能取消；超过可取消时间后服务端会回「当前已超过可取消时间」。

预约记录有新旧两种结构：2026-10 起的 `appointment_time.groups[].dates[].periods[]`，以及更早的 `detail.<资源ID>[]`。两种都能解析。

提交结果无法确认时返回 `booking_unknown`，不会重试；`rejected` 表示站点明确拒绝（例如已有未结束的预约）；`unavailable` 表示该时段已满、不在受理时间（07:00–24:00），或预约被整体关闭。

## 已知状态：场馆被禁用时日历仍显示空位

2026-12-06 实测：北区体育馆（羽毛球 938 / 篮球 925 / 乒乓球 977 等）因**北区装修**整体关闭预约，任意日期、任意时段提交都返回

```
{"e":"ERR","m":"您预约的时段已被禁用"}
```

关键点：**此时 `/site/resource/calendar` 仍然把场地报成「有空」**（4/4、10/10 全空），只有 `/site/resource/launch` 会拒绝。所以「可约时段」不等于「订得到」，以提交结果为准，不要拿日历的空闲数当结论。

工具把这条映射成 `unavailable` 而不是 `rejected`，并在消息里点明是场馆被禁用，避免被误读成参数错误。场馆恢复后无需改代码。

## 参考实现

- [ehall](https://github.com/H4S2O8/ehall)：`fudan_spider/apis/booking.py`、`waf_browser.py`
- [fdu-cli](https://github.com/sjy0630/fdu-cli)：`src/services/venues.ts`
