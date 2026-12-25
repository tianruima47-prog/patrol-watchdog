# patrol-watchdog

一个极简的"外部看门狗"：家里的 Mac 每完成一轮巡检会把 `heartbeat.json`（只含状态与时间戳，无业务数据）推到本仓库；
本仓库的 GitHub Actions 每 30 分钟独立检查一次，发现心跳超时（>210 分钟；夜间巡检最长 3 小时间隔 + 30 分钟余量）或卡死（running >40 分钟）时：

1. 向指定飞书群机器人发文本告警；
2. 建一个 GitHub Issue（GitHub 会邮件通知仓库所有者），恢复后自动关 Issue 并发送"恢复"消息。

告警状态保存在 `watchdog_state.json`（`alert_open` / `last_alert_at` / `issue_number`）。

- 脚本：`watchdog.py`；工作流：`.github/workflows/watchdog.yml`
- 密钥：`FEISHU_WEBHOOK`（仓库 Secrets）
- 可用 `workflow_dispatch` 手工触发：`dry_run` 只判定不发送；`simulate_stale` 演练完整告警→恢复闭环
