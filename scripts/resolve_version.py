#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
解析要构建的上游版本，并判断是否需要跳过（该版本 Release 里是否已有 .fpk）。

输出直接追加到 GITHUB_OUTPUT，供后续 step 使用：
    version=v5.6.1
    ver_num=5.6.1
    skip=false

为什么单独写成 Python 而不在 workflow 里用 shell：
- shell 里嵌 Python/heredoc 受 YAML 块缩进影响，一旦缩进变化就 IndentationError；
- `set -euo pipefail` 下一环（curl / gh / grep）失败会整体中断，日志还看不出是哪一步；
- 独立脚本可以本地单测（见 --dry-run）。

用法：
    python3 resolve_version.py --repo akiralereal/iptv --gh-repo owner/fpk \
        --force false >> "$GITHUB_OUTPUT"

    # 本地调试（不写 GITHUB_OUTPUT，直接打印）
    python3 resolve_version.py --repo akiralereal/iptv --gh-repo owner/fpk --dry-run
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request


def log(msg):
    # 写 stderr：stdout 要留给 GITHUB_OUTPUT 的 key=value
    print(msg, file=sys.stderr, flush=True)


def api_get(url, token=None, timeout=30):
    req = urllib.request.Request(url, headers={
        "User-Agent": "iptv-fpk-builder",
        "Accept": "application/vnd.github+json",
    })
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def semver_key(v):
    parts = re.split(r"[.\-]", v.lstrip("v"))
    return [int(x) if x.isdigit() else 0 for x in parts]


def pick_latest_tag(repo, token=None):
    """取上游最新 semver tag。返回 (tag, err)。"""
    url = f"https://api.github.com/repos/{repo}/tags?per_page=100"
    try:
        data = api_get(url, token)
    except urllib.error.HTTPError as e:
        if e.code == 403:
            # GitHub Actions runner 是共享 IP，未认证的 60 次/小时极易耗尽
            hint = "已带 GH_TOKEN" if token else "缺少 GH_TOKEN"
            return None, (f"GitHub API 403 速率限制（{hint}）。"
                          f"Actions 共享 IP 必须用 token 认证，额度 60→5000 次/小时")
        if e.code == 404:
            return None, f"上游仓库 {repo} 不存在（或为私有）"
        return None, f"GitHub API HTTP {e.code}"
    except Exception as e:
        return None, f"GitHub API 请求失败: {type(e).__name__}: {e}"

    if not isinstance(data, list):
        return None, f"GitHub API 返回格式异常: {str(data)[:200]}"

    tags = [t.get("name", "") for t in data if isinstance(t, dict)]
    sem = [t for t in tags if re.fullmatch(r"v?\d+(\.\d+)+", t)]
    if not sem:
        return None, f"没有任何 semver 形式的 tag（拿到 {len(tags)} 个 tag）"
    return max(sem, key=semver_key), None


def release_has_fpk(gh_repo, tag, token=None):
    """Release 是否存在**且真的带 .fpk 附件**。返回 (bool, note)。"""
    url = f"https://api.github.com/repos/{gh_repo}/releases/tags/{tag}"
    try:
        data = api_get(url, token)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return False, f"Release {tag} 不存在"
        return False, f"查询 Release 失败 HTTP {e.code}，按「需要构建」处理"
    except Exception as e:
        return False, f"查询 Release 异常 {type(e).__name__}，按「需要构建」处理"

    assets = data.get("assets") or []
    fpks = [a for a in assets if str(a.get("name", "")).lower().endswith(".fpk")]
    if fpks:
        names = ", ".join(a.get("name", "") for a in fpks)
        return True, f"Release {tag} 已带 .fpk 附件: {names}"
    return False, f"Release {tag} 存在但没有 .fpk 附件（{len(assets)} 个其他附件）"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, help="上游仓库 owner/repo")
    ap.add_argument("--gh-repo", required=True, help="本仓库 owner/repo（放 Release 的地方）")
    ap.add_argument("--input-ver", default="", help="手动指定的版本（优先于自动探测）")
    ap.add_argument("--force", default="false", help="true 则强制重建")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不输出 key=value 到 stdout")
    a = ap.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""

    # ---- 1) 决定版本 ----
    if a.input_ver.strip():
        version = a.input_ver.strip()
        log(f"使用手动指定版本: {version}")
    else:
        version, err = pick_latest_tag(a.repo, token)
        if err:
            log(f"::error::获取上游版本失败：{err}")
            return 1
        log(f"上游最新版本: {version}")

    ver_num = version.lstrip("v")

    # ---- 2) 决定是否跳过 ----
    # existed：本次构建**之前**这个版本是否已发过带 .fpk 的 Release。
    # force / push 触发时会强制重建（skip=false），但 existed 仍为 true ——
    # 通知步骤靠它判断「这是同版本重建」：版本号没变就不必再推「发布成功」（用户 2027-01-02 约定）。
    force = str(a.force).strip().lower() == "true"
    has, note = release_has_fpk(a.gh_repo, version, token)
    existed = has
    log(note)
    if force:
        skip = False
        log("force=true，强制重建")
    else:
        skip = has

    log(f"结论: version={version} skip={str(skip).lower()} existed={str(existed).lower()}")

    if a.dry_run:
        return 0

    # ---- 3) 输出给 GITHUB_OUTPUT ----
    print(f"version={version}")
    print(f"ver_num={ver_num}")
    print(f"skip={str(skip).lower()}")
    print(f"existed={str(existed).lower()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
