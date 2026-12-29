# 未签到预约自动取消

仅适用于单用户自托管。使用学校「我的预约」列表，与下单渠道无关。安装定时器会覆盖启用前已存在的预约。在路上或已经到场但尚未完成扫码、刷卡，系统同步延迟，都可能导致撤销。只在一台机器启用，避免两台主机独立提交。

| 项目 | 计算方式（北京时间） | 示例 |
| --- | --- | --- |
| 本人体育场馆 | 学校给出提前限制时按该限制倒推，未给出额外限制时依据[场馆指南第 11 页](https://www.xyfw.fudan.edu.cn/_upload/article/files/ab/21/97c7b8294bda91cab67ffd7dfd9e/57e9c4a2-3945-48a3-a9c6-2471e487a227.pdf#page=11)按开始时刻倒推 2 分钟 | 14:00 开始，通常 13:58 复查。如果限制提前 15 分钟撤销，改为 13:43 |
| 本人普通阅览座位 | 按[图书馆预约系统](https://libsrs.fudan.edu.cn/h5/index.html)「预约规则」中的座位取消条款和实际开始时间计算。当前开始后 30 分钟截止，与签到的 90 分钟分开 | 14:00 开始，14:28 复查。开始时间包含秒时保留秒 |

只处理学校明确可撤销、未签到的记录。体育场馆核对创建人、整单和每个时段的签到状态，单独提交到期时段。多人团体单、强制整单取消的多时段单、缺失或冲突信息、图书馆研讨间和静音舱均跳过。订单号、时段、场地或座位、截止时间和状态在提交前重新读取。学校系统无法将读和写合并为一次操作，最后一次读取与实际提交之间仍有短暂时间差。

## 上线和停用

先在项目目录用 MCP 的普通服务用户运行一次预览。默认只读，不保存会话或发起登录，不发送取消。

```sh
.venv/bin/python -B -m fdu_mcp.auto_cancel
```

示例 systemd 单元使用 `fdu-mcp` 和 `/opt/fudan-course-mcp`。确认账号与目录正确。单元中 `--apply` 开启真实取消，`--renew` 允许失效时使用已有 MCP 正常登录一次。只允许复用现有会话时去掉 `--renew`。服务沿用已有凭据机制，不需要单独配置密码。

```sh
sudo install -m 0644 deploy/fudan-auto-cancel.service deploy/fudan-auto-cancel.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now fudan-auto-cancel.timer
systemctl list-timers fudan-auto-cancel.timer
journalctl -u fudan-auto-cancel.service -n 20
```

停用或回退前先执行以下命令。已成功取消的订单无法通过代码回退恢复。

```sh
sudo systemctl disable --now fudan-auto-cancel.timer
sudo systemctl stop fudan-auto-cancel.service
```

## 调度与结果

- 每分钟唤醒一次，图书馆常规每 5 分钟查一次。场馆在每刻钟前 3 分钟预查、前 2 分钟再查。已发现的订单按各自的目标分钟额外调度。发现稍晚时只在剩余可取消窗口内处理，到期不补发。主机离线、网络异常、临时预约、登录失效和学校规则变化均可能导致错过。
- 抢场服务活动时不启动。北京时间 06:54 至 07:07 暂停，不在保护窗口前 3 分钟内启动会话恢复。常规检查不启动 Chromium。恢复串行执行，可用内存不足 450 MiB 或浏览器忙时延后。每次失效最多恢复一次，只有上次已成功恢复并查询后又出现新失效，才会在冷却期结束后再次尝试。场馆冷却 10 分钟，图书馆冷却 30 分钟。会话被主动清除时不重登。
- `fudan_system_status(days=1)` 返回 `diagnostics.auto_cancel`。核对最近检查时间、符合条件的数量、下次计划检查时间和最近一次撤销结果。时间陈旧时请检查定时器。状态 `login_required`、`session_required`、`renewal_failed` 或持续停在 `renewing` 表示已暂停，需通过平时的 MCP 查询更新对应会话。验证码或登录失败时不会循环尝试。
- `cancelled` 表示学校确认撤销，`rejected` 表示学校拒绝，`unknown` 表示结果不确定，请到学校核对。同一座位订单或场馆明细在提交前写入独立的 `auto-cancel.sqlite3`，保留 7 天用于防重，重启后不重发。只记录摘要、检查状态和时间，不存明文订单号、姓名、手机号或会话令牌。不要在定时器运行时删除此文件。
