#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""保活：维护仓库内的同步状态文件，产生真实的 repository activity。

背景：GitHub 对公开仓库，若 60 天无任何 repository activity 会自动停用
schedule workflow；而 workflow 自身的定时运行不计入 activity。因此需要一个
会被 git commit + push 的文件来"打卡"。

本脚本在以下情况更新状态文件（并置 changed=true 让 workflow 去 commit）：
  1. 本次同步新建/补齐了 Release（NEW_RELEASES > 0）；或
  2. 距上次活动已超过 HEARTBEAT_DAYS 天（默认 7 天）——周期性打卡，确保
     即使上游长期不发版，60 天窗口内也一定有多次 commit。
其余情况不改动文件，避免每小时产生一次无意义 commit 污染历史。

用法（workflow 中）：
  NEW_RELEASES=2 python scripts/keepalive.py
输出写入 GITHUB_OUTPUT（若存在）：changed=true|false
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

STATE_FILE = Path(os.getenv("STATE_FILE", ".sync-state.json"))
HEARTBEAT_DAYS = int(os.getenv("HEARTBEAT_DAYS", "7"))
NEW_RELEASES = int(os.getenv("NEW_RELEASES", "0"))

# 由 sync.py 透传的本次同步信息（可为空）
LATEST_BUILD = os.getenv("LATEST_BUILD", "")
LATEST_VERSION = os.getenv("LATEST_VERSION", "")
LATEST_COMMIT = os.getenv("LATEST_COMMIT", "")


def set_output(key: str, value: str) -> None:
    p = os.environ.get("GITHUB_OUTPUT")
    if p:
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"{key}={value}\n")


def parse_ts(value: str) -> datetime | None:
    if not value:
        return None
    try:
        # 兼容 ISO 8601 的 Z 后缀与 Python 3.10 的 fromisoformat 限制
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def load_state() -> dict:
    if STATE_FILE.exists():
        try:
            return json.loads(STATE_FILE.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def needs_commit(state: dict, now: datetime) -> bool:
    # 有新发布/补齐 → 总是打卡（顺带更新版本信息）
    if NEW_RELEASES > 0:
        return True
    last = parse_ts(state.get("last_activity", ""))
    if last is None:
        return True
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return (now - last).days >= HEARTBEAT_DAYS


def main() -> int:
    now = datetime.now(timezone.utc)
    state = load_state()

    if not needs_commit(state, now):
        print(f"[保活] 距上次活动 {(now - parse_ts(state['last_activity'])).days} 天，"
              f"未达 {HEARTBEAT_DAYS} 天阈值，跳过（无新版本）。", flush=True)
        set_output("changed", "false")
        return 0

    state["last_activity"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    state["syncs_recorded"] = int(state.get("syncs_recorded", 0)) + 1
    if NEW_RELEASES > 0:
        state["last_new_releases"] = NEW_RELEASES
        if LATEST_BUILD:
            state["latest_build"] = LATEST_BUILD
        if LATEST_VERSION:
            state["latest_version"] = LATEST_VERSION
        if LATEST_COMMIT:
            state["latest_commit"] = LATEST_COMMIT
    state["_note"] = ("此文件由保活脚本自动维护，仅为产生 repository activity、"
                      "防止 schedule workflow 因 60 天无活动被停用。安装包信息以 Releases 为准。")

    STATE_FILE.write_text(
        json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[保活] 已更新 {STATE_FILE}（新发布={NEW_RELEASES}）。", flush=True)
    set_output("changed", "true")
    return 0


if __name__ == "__main__":
    sys.exit(main())
