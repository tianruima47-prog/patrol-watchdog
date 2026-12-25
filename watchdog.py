#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""跨机看门狗（GitHub Actions）：独立于巡检机器运行，读仓库内 heartbeat.json 判断巡检是否失联/卡死。

- 失联：距上次成功巡检 > MAX_GAP_MIN 分钟（默认 210；夜间最长 3 小时节点 + 30 分钟余量）
- 卡死：心跳 status=running 且 updated_at 超过 STUCK_MIN 分钟（默认 40）
- 异常：飞书群机器人文本告警 + 建 GitHub Issue（GitHub 会给仓库所有者发邮件）；恢复：发恢复消息 + 关 Issue
- 状态存 watchdog_state.json：alert_open / opened_at / last_alert_at / issue_number

环境变量：
  GITHUB_TOKEN       Actions 注入的 token（contents / issues 写权限）
  GITHUB_REPOSITORY  owner/repo
  FEISHU_WEBHOOK     飞书群机器人 webhook（缺省则只建 Issue）
  MAX_GAP_MIN / STUCK_MIN / REMIND_MIN（默认 210 / 40 / 240）
  DRY_RUN=1          只打印判定与消息，不发送、不改 Issue、不写状态
  SIMULATE_STALE=1   演练：强制判定失联（消息带【演练】）
"""
import base64
import json
import os
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

GH = "https://api.github.com"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
FEISHU = os.environ.get("FEISHU_WEBHOOK", "")
DRY = os.environ.get("DRY_RUN", "") in ("1", "true", "True")
SIM = os.environ.get("SIMULATE_STALE", "") in ("1", "true", "True")
MAX_GAP = float(os.environ.get("MAX_GAP_MIN", "210"))
STUCK = float(os.environ.get("STUCK_MIN", "40"))
REMIND = float(os.environ.get("REMIND_MIN", "240"))
HB_PATH = "heartbeat.json"
STATE_PATH = "watchdog_state.json"
BJ = timezone(timedelta(hours=8))


def api(method, path, body=None, raw=False):
    url = GH + path
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={
        "Authorization": f"Bearer {TOKEN}",
        "Accept": "application/vnd.github.raw+json" if raw else "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "patrol-watchdog",
        "Content-Type": "application/json",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
            return r.status, (data if raw else (json.loads(data) if data else None))
    except urllib.error.HTTPError as e:
        return e.code, None


def get_json(path):
    st, data = api("GET", f"/repos/{REPO}/contents/{path}")
    if st != 200 or not isinstance(data, dict):
        return None, None
    try:
        content = base64.b64decode(data.get("content", "") or "").decode("utf-8")
        return json.loads(content), data.get("sha")
    except Exception:
        return None, data.get("sha")


def put_json(path, obj, sha, msg):
    body = {"message": msg, "content": base64.b64encode(
        json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")).decode("ascii")}
    if sha:
        body["sha"] = sha
    st, _ = api("PUT", f"/repos/{REPO}/contents/{path}", body)
    return st in (200, 201)


def save_state(state):
    for _ in range(2):
        _, sha = get_json(STATE_PATH)
        if put_json(STATE_PATH, state, sha, "watchdog state"):
            return True
    return False


def feishu_send(text):
    if not FEISHU:
        print("[watchdog] 未配置 FEISHU_WEBHOOK，跳过飞书消息")
        return False
    payload = json.dumps({"msg_type": "text", "content": {"text": text}}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(FEISHU, data=payload, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = r.read().decode("utf-8", "ignore")
        flat = body.replace(" ", "")
        ok = '"code":0' in flat or '"StatusCode":0' in flat
        print("[watchdog] 飞书消息" + ("成功" if ok else f"返回异常：{body[:200]}"))
        return ok
    except Exception as e:
        print(f"[watchdog] 飞书消息失败：{e}")
        return False


def parse_ts(s):
    try:
        dt = datetime.fromisoformat(str(s))
    except Exception:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=BJ)
    return dt


def bj(now):
    return now.astimezone(BJ).strftime("%m-%d %H:%M")


def judge(hb, now):
    """返回 (kind, summary_lines)：kind ∈ ok / stale / stuck / noheartbeat；summary_lines 供消息与 Issue 用"""
    if not isinstance(hb, dict):
        return "noheartbeat", ["没有读到 heartbeat.json（巡检机从未同步成功，或仓库文件被删）"]
    status = str(hb.get("status", ""))
    mode = "定时" if hb.get("mode") == "scheduled" else "手动"
    last_ok = parse_ts(hb.get("last_scheduled_completed_at") or hb.get("last_completed_at"))
    updated = parse_ts(hb.get("updated_at"))
    age = None if last_ok is None else (now - last_ok).total_seconds() / 60
    run_min = None if updated is None else (now - updated).total_seconds() / 60
    brief = [
        f"上次成功巡检：{last_ok.astimezone(BJ).strftime('%m-%d %H:%M')}（{mode}）" if last_ok else "上次成功巡检：无记录",
        f"最新心跳：status={status or '?'}" + (f" · 更新于 {updated.astimezone(BJ).strftime('%m-%d %H:%M')}" if updated else "")
        + (f" · 备注 {hb.get('note')}" if hb.get("note") else "") + (f" · rc={hb.get('exit_code')}" if hb.get("exit_code") not in (None, 0) else ""),
    ]
    if SIM:
        return "stale", [f"演练：强制判定为失联（真实数据：上次成功距今 {int(age) if age is not None else '?'} 分钟，阈值 {int(MAX_GAP)} 分钟）"] + brief
    if age is None or age > MAX_GAP:
        head = (f"失联：已 {int(age)} 分钟没有成功完成的巡检（阈值 {int(MAX_GAP)} 分钟）" if age is not None
                else "失联：心跳里没有成功巡检时间")
        return "stale", [head] + brief
    if status == "running" and run_min is not None and run_min > STUCK:
        return "stuck", [f"卡住：status=running 已 {int(run_min)} 分钟未更新（阈值 {int(STUCK)} 分钟，开始于 {hb.get('started_at', '?')}）"] + brief
    return "ok", [f"正常：距上次成功巡检 {int(age)} 分钟（阈值 {int(MAX_GAP)} 分钟）"] + brief


def main():
    now = datetime.now(timezone.utc)
    ts = bj(now)
    prefix = "【演练】" if SIM else ""
    hb, _ = get_json(HB_PATH)
    state, _ = get_json(STATE_PATH)
    state = state if isinstance(state, dict) else {}
    open_before = bool(state.get("alert_open"))
    kind, lines = judge(hb, now)
    print(f"[watchdog {ts}] kind={kind} alert_open={open_before}")
    for ln in lines:
        print("  " + ln)

    problem = kind in ("stale", "stuck", "noheartbeat")
    if not problem:
        if not open_before:
            print("[watchdog] 一切正常，无需动作")
            return 0
        # 恢复
        opened = state.get("opened_at", "")
        txt = "\n".join([
            f"【巡检看门狗·恢复】{ts}（北京时间）{prefix}",
            "巡检心跳已恢复正常。",
            f"此前告警开始于 {opened[5:16].replace('T', ' ') if opened else '?'}，已解除。",
            lines[0],
            "（巡检机自行恢复或被处理后，本条为自动恢复通知）" if not SIM else "（这是一条看门狗链路演练消息，无需处理）",
        ])
        if DRY:
            print("[dry-run] 将发送恢复消息：\n" + txt)
            return 0
        feishu_send(txt)
        ino = state.get("issue_number")
        if ino:
            api("POST", f"/repos/{REPO}/issues/{ino}/comments", {"body": txt})
            api("PATCH", f"/repos/{REPO}/issues/{ino}", {"state": "closed"})
        state.update({"alert_open": False, "closed_at": now.isoformat(timespec="seconds"), "last_check_at": now.isoformat(timespec="seconds"), "last_status": kind})
        save_state(state)
        print("[watchdog] 已发恢复通知并关闭 Issue")
        return 0

    # 有问题：失联/卡死/无心跳
    kind_cn = {"stale": "失联", "stuck": "卡住", "noheartbeat": "无心跳"}[kind]
    alert_txt = "\n".join([
        f"【巡检看门狗·告警】{ts}（北京时间）{prefix}",
        f"判定：{kind_cn} — {lines[0].split('：', 1)[-1]}",
        *lines[1:],
        "排查：① Mac 是否开机/联网/未休眠 ② 巡检日志 ~/Library/Logs/TorrasPatrol ③ 本机自检是否也告警",
        "（跨机看门狗每 30 分钟独立检查一次；如已处理请忽略，恢复后会自动通知）" if not SIM else "（这是一条看门狗链路演练消息，无需处理）",
    ])
    last_at = parse_ts(state.get("last_alert_at"))
    remind_due = last_at is None or (now - last_at).total_seconds() / 60 >= REMIND
    if open_before and not remind_due and not SIM:
        print(f"[watchdog] 告警已发出且未到提醒间隔（{int(REMIND)} 分钟），本轮不重复发送")
        state["last_check_at"] = now.isoformat(timespec="seconds")
        if not DRY:
            save_state(state)
        return 0

    if DRY:
        print("[dry-run] 将发送告警：\n" + alert_txt)
        return 0

    ok = feishu_send(alert_txt)
    transition = not open_before
    issue_no = state.get("issue_number")
    if transition or not issue_no:
        title = f"[看门狗]{prefix}{kind_cn}：巡检心跳异常（{ts}）"
        body = alert_txt + "\n\n---\nheartbeat.json:\n```json\n" + json.dumps(hb, ensure_ascii=False, indent=1) + "\n```"
        st, data = api("POST", f"/repos/{REPO}/issues", {"title": title, "body": body})
        if st in (200, 201) and isinstance(data, dict):
            issue_no = data.get("number")
            print(f"[watchdog] 已建 Issue #{issue_no}")
            # 同时 @ 仓库所有者的邮件由 GitHub 负责通知
        else:
            print(f"[watchdog] 建 Issue 失败：HTTP {st}")
    else:
        api("POST", f"/repos/{REPO}/issues/{issue_no}/comments", {"body": alert_txt + f"\n\n（仍未恢复，第 {ts} 次提醒）"})
    state.update({
        "alert_open": True,
        "opened_at": state.get("opened_at") if open_before else now.isoformat(timespec="seconds"),
        "last_alert_at": now.isoformat(timespec="seconds"),
        "issue_number": issue_no,
        "last_check_at": now.isoformat(timespec="seconds"),
        "last_status": kind,
    })
    save_state(state)
    if not ok:
        print("[watchdog][警告] 飞书告警未送达（Issue 已记录）")
    return 1 if transition and not SIM else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception:
        import traceback
        traceback.print_exc()
        sys.exit(2)
