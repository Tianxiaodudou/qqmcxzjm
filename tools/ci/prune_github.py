"""把 GitHub 仓库里「旧的多余记录」清掉：Releases / Tags / Actions 运行记录都只保留最新一份。

只在打 tag 的构建里跑（GITHUB_REF_NAME = vX.Y.Z），用 Actions 自带的 GITHUB_TOKEN，
需要仓库权限：contents: write（删 Release / Tag）与 actions: write（删运行记录）。

设计原则：
- 只删「不是当前版本」的记录；当前 tag、当前 Release、当前这次运行永远保留；
- 任何一步失败都只打印告警，不影响打包与发布本身；
- 删除 Release 时连同其资产一起删除；删除 Tag 走 git refs 接口。
"""

from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request

API = "https://api.github.com"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
KEEP_TAG = os.environ.get("GITHUB_REF_NAME", "")
CURRENT_RUN = os.environ.get("GITHUB_RUN_ID", "")


def call(method: str, path: str):
    """调用 GitHub API，返回 (status, data)；网络/权限错误不抛异常。"""
    request = urllib.request.Request(
        API + path,
        method=method,
        headers={
            "Authorization": "Bearer " + TOKEN,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            raw = response.read()
            return response.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except Exception as exc:  # noqa: BLE001
        print(f"  请求失败 {method} {path}: {exc}")
        return 0, None


def paged(path: str):
    """按 100 条/页翻页取出列表。"""
    page = 1
    while page <= 20:
        status, data = call("GET", f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}")
        if status != 200 or not isinstance(data, list) or not data:
            return
        yield from data
        if len(data) < 100:
            return
        page += 1


def prune_releases() -> None:
    releases = list(paged(f"/repos/{REPO}/releases"))
    if len(releases) <= 1:
        print(f"Releases：共 {len(releases)} 个，无需清理")
        return
    keep = next((r for r in releases if str(r.get("tag_name")) == KEEP_TAG), releases[0])
    removed = 0
    for release in releases:
        if release.get("id") == keep.get("id"):
            continue
        status, _ = call("DELETE", f"/repos/{REPO}/releases/{release['id']}")
        if status in (200, 204):
            removed += 1
            print(f"  删除 Release {release.get('tag_name')}")
        else:
            print(f"  删除 Release {release.get('tag_name')} 失败：HTTP {status}")
    print(f"Releases：保留 {keep.get('tag_name')}，删除 {removed} 个")


def prune_tags() -> None:
    refs = list(paged(f"/repos/{REPO}/git/matching-refs/tags/"))
    tags = [ref for ref in refs if str(ref.get("ref", "")).startswith("refs/tags/")]
    if len(tags) <= 1:
        print(f"Tags：共 {len(tags)} 个，无需清理")
        return
    removed = 0
    for ref in tags:
        tag_name = str(ref.get("ref", "")).split("refs/tags/", 1)[-1]
        if tag_name == KEEP_TAG:
            continue
        status, _ = call("DELETE", f"/repos/{REPO}/git/refs/tags/{tag_name}")
        if status in (200, 204):
            removed += 1
            print(f"  删除 Tag {tag_name}")
        else:
            print(f"  删除 Tag {tag_name} 失败：HTTP {status}")
    print(f"Tags：保留 {KEEP_TAG}，删除 {removed} 个")


def prune_runs() -> None:
    runs = []
    page = 1
    while page <= 20:
        status, data = call(
            "GET", f"/repos/{REPO}/actions/runs?per_page=100&page={page}"
        )
        if status != 200 or not isinstance(data, dict):
            break
        batch = data.get("workflow_runs") or []
        runs.extend(batch)
        total = int(data.get("total_count") or 0)
        if len(runs) >= total or len(batch) < 100:
            break
        page += 1
    if len(runs) <= 1:
        print(f"Actions 运行记录：共 {len(runs)} 条，无需清理")
        return
    removed = 0
    for run in runs:
        if str(run.get("id")) == CURRENT_RUN:
            continue
        status, _ = call("DELETE", f"/repos/{REPO}/actions/runs/{run['id']}")
        if status in (200, 204):
            removed += 1
        else:
            print(f"  删除运行记录 {run.get('id')} 失败：HTTP {status}")
    print(f"Actions 运行记录：保留当前运行，删除 {removed} 条")


def main() -> int:
    if not TOKEN or not REPO or not KEEP_TAG:
        print("缺少 GITHUB_TOKEN / GITHUB_REPOSITORY / GITHUB_REF_NAME，跳过清理")
        return 0
    print(f"清理 {REPO}，保留 tag {KEEP_TAG}、当前运行 {CURRENT_RUN}")
    for task in (prune_releases, prune_tags, prune_runs):
        try:
            task()
        except Exception as exc:  # noqa: BLE001
            print(f"{task.__name__} 失败（忽略）：{exc}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
