# -*- coding: utf-8 -*-
"""
S1 GitHub Actions 看门狗（本地 Windows 计划任务调用，2026-12-03 加）

背景：GitHub 的 schedule cron 只能「尽力而为」。本仓库实测 2026-11 起延迟越拖越长
（02:00 UTC 的排程拖到 09~18 点才创建 run），2026-12-03 当天 02:17~12:17 共 11 枪
一枪都没被调度器创建，Pages 看板和邮件速递整天没更新——workflow 里改成每小时多枪
也救不了「调度器根本不建 run」这种情况。

对策：本机计划任务（watchdog_task.xml，北京时间 11:30 / 15:30 / 19:30，错过可补跑）
调本脚本：
  1. 用与 scan.py 完全相同的口径算出「本次应覆盖的美股交易日」scan_day；
  2. 读 GitHub 上 main 分支的 state.json，若 state.scan_day == scan_day，
     说明今天已扫过（不管是谁扫的），直接退出；
  3. 否则调 API 触发 workflow_dispatch 强制补扫（dispatch 不受去重闸门影响，
     限流失败也会在下一个看门狗时点自动重试）。

自护口径（与 scan.py 的闸门一致）：
  - 北京时间 8~21 点窗口之外不动作：宁可这天不补，也不凌晨发邮件；
  - UTC 周日/周一不动作：没有新的美股收盘数据（对应 cron 的 2-6）。

凭证：直接用 git push 存在 Windows 凭证管理器里的 PAT（git credential fill），
无需额外配置。日志写在 watchdog.log。
"""

import base64
import datetime as dt
import json
import os
import subprocess
import sys
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
API = "https://api.github.com/repos/marshallzsy-dev/buy-sell-scanner"


def now_et():
    # 与 scan.py 完全相同的口径（固定 UTC-4），保证「该扫哪个交易日」两边判断一致
    return dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(hours=4)


def git_token():
    """从 Windows 凭证管理器取 GitHub PAT（git push 用的就是它）"""
    try:
        out = subprocess.run(
            ["git", "credential", "fill"],
            input="protocol=https\nhost=github.com\n\n",
            capture_output=True, text=True, timeout=20, cwd=BASE,
        ).stdout
    except Exception:
        return None
    for line in out.splitlines():
        if line.startswith("password="):
            return line.split("=", 1)[1].strip()
    return None


def gh(path, token, method="GET"):
    req = urllib.request.Request(
        API + path, method=method,
        headers={"Authorization": "token " + token,
                 "Accept": "application/vnd.github+json"})
    data = json.dumps({"ref": "main"}).encode() if method != "GET" else None
    with urllib.request.urlopen(req, timeout=30, data=data) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


def main():
    utc = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
    bj_hour = (utc.hour + 8) % 24
    if not (8 <= bj_hour < 21):
        print(f"⏰ 北京时间 {bj_hour} 点，在 8~21 点窗口外，本次不动作。")
        return 0
    if utc.weekday() not in (1, 2, 3, 4, 5):  # UTC 周二~周六
        print("📆 UTC 周日/周一，无美股新收盘数据，本次不动作。")
        return 0

    et = now_et()
    scan_day = (et.date() if et.hour >= 16 else et.date() - dt.timedelta(days=1)).isoformat()

    token = git_token()
    if not token:
        print("⚠ 取不到 GitHub 凭证（git credential fill 失败），无法检查/触发。")
        return 1

    try:
        remote = gh("/contents/state.json?ref=main", token)
        state = json.loads(base64.b64decode("".join(remote["content"].split())))
    except Exception as e:
        print(f"⚠ 读远端 state.json 失败：{e}")
        return 1

    if state.get("scan_day") == scan_day:
        print(f"✅ 交易日 {scan_day} 已扫过（远端 state.scan_day 一致），无需动作。")
        return 0

    print(f"⚠ 今天该扫 {scan_day}，但远端 state.scan_day = {state.get('scan_day')} → 触发补扫 dispatch……")
    try:
        gh("/actions/workflows/scan.yml/dispatches", token, method="POST")
    except Exception as e:
        print(f"⚠ 触发 dispatch 失败：{e}")
        return 1
    print("   dispatch 已受理（HTTP 204），约 3~5 分钟后完成扫描/部署/发邮件。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
