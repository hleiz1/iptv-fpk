#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
用 GitHub REST API 创建/更新 Release 并上传 .fpk，逐步打印 HTTP 状态码。

为什么不用 gh CLI：
`gh release create` 曾出现「退出码 0 + 打印了 release URL，但 API 查不到任何 Release」
的情况（Releases 页面为空、/releases 返回 []）。gh 把真实失败吞掉了。
本脚本对每一步都打印状态码与响应体片段，失败即非零退出（fail-closed）。

用法：
    python3 publish_release.py \
        --repo owner/repo --tag v5.6.1 --file dist/xxx.fpk \
        --title "..." --notes-file notes.md
"""
import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request

API = "https://api.github.com"
UPLOAD_HOST = "uploads.github.com"


def log(msg):
    print(msg, file=sys.stderr, flush=True)


def api(method, path, token, body=None, timeout=60):
    """返回 (status, parsed_json_or_text)。不抛异常，让调用方看状态码。"""
    url = path if path.startswith("http") else API + path
    data = None
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "iptv-fpk-publisher",
    }
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
            try:
                return r.status, json.loads(raw)
            except Exception:
                return r.status, raw
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, raw
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}"


def upload_asset(upload_url, token, path, timeout=1800):
    """流式上传（不把 250MB+ 读进内存）。upload_url 形如
    https://uploads.github.com/repos/o/r/releases/1/assets{?name,label}"""
    name = os.path.basename(path)
    size = os.path.getsize(path)
    base = upload_url.split("{")[0]
    assert base.startswith("https://"), f"异常 upload_url: {upload_url}"
    host_path = base[len("https://"):]
    host, _, uri = host_path.partition("/")
    uri = f"/{uri}?name={urllib.parse.quote(name)}"

    log(f"  上传 {name} ({size} bytes) -> {host}{uri}")
    conn = http.client.HTTPSConnection(host, timeout=timeout)
    try:
        conn.putrequest("POST", uri)
        conn.putheader("Authorization", f"Bearer {token}")
        conn.putheader("Accept", "application/vnd.github+json")
        conn.putheader("Content-Type", "application/octet-stream")
        conn.putheader("Content-Length", str(size))
        conn.putheader("User-Agent", "iptv-fpk-publisher")
        conn.endheaders()
        sent = 0
        with open(path, "rb") as f:
            while True:
                chunk = f.read(1 << 20)
                if not chunk:
                    break
                conn.send(chunk)
                sent += len(chunk)
                if sent % (32 << 20) < (1 << 20):
                    log(f"    ... {sent // (1 << 20)}MB / {size // (1 << 20)}MB")
        resp = conn.getresponse()
        body = resp.read().decode("utf-8", "replace")
        return resp.status, body
    finally:
        conn.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--repo", required=True, help="owner/repo")
    ap.add_argument("--tag", required=True)
    ap.add_argument("--file", required=True)
    ap.add_argument("--title", default=None)
    ap.add_argument("--notes-file", default=None)
    a = ap.parse_args()

    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or ""
    if not token:
        log("::error::缺少 GH_TOKEN / GITHUB_TOKEN")
        return 1
    if not os.path.isfile(a.file):
        log(f"::error::安装包不存在: {a.file}")
        return 1

    title = a.title or f"iPTV 飞牛 fpk {a.tag}"
    body = ""
    if a.notes_file and os.path.isfile(a.notes_file):
        with open(a.notes_file, "r", encoding="utf-8") as f:
            body = f.read()

    # ---- 0) 先确认 token 与仓库权限 ----
    log("=== 0) 校验 token 身份与仓库 ===")
    st, who = api("GET", "/user", token)
    log(f"  GET /user -> {st}" + (f" ({who.get('login')})" if isinstance(who, dict) else ""))
    st, repo_info = api("GET", f"/repos/{a.repo}", token)
    log(f"  GET /repos/{a.repo} -> {st}")
    if st != 200 or not isinstance(repo_info, dict):
        log(f"::error::无法访问仓库 {a.repo}（HTTP {st}）：{str(repo_info)[:300]}")
        return 1
    perms = repo_info.get("permissions") or {}
    log(f"  仓库权限: {json.dumps(perms)}  private={repo_info.get('private')}")
    if not perms.get("push"):
        log("::error::token 对该仓库没有 push 权限，无法创建 Release。"
            "请检查 Settings → Actions → General → Workflow permissions 是否为 Read and write")

    # ---- 1) 查现有 Release ----
    log("=== 1) 查询现有 Release ===")
    st, rel = api("GET", f"/repos/{a.repo}/releases/tags/{a.tag}", token)
    log(f"  GET /releases/tags/{a.tag} -> {st}")
    release = rel if (st == 200 and isinstance(rel, dict)) else None
    if release:
        log(f"  已存在: id={release.get('id')} draft={release.get('draft')}")
    else:
        log("  不存在，将创建")

    # ---- 2) 创建或更新 ----
    payload = {
        "tag_name": a.tag,
        "name": title,
        "body": body,
        "draft": False,
        "prerelease": False,
    }
    if release:
        log("=== 2) 更新现有 Release（确保 draft=false）===")
        st, rel2 = api("PATCH", f"/repos/{a.repo}/releases/{release['id']}", token, payload)
        log(f"  PATCH /releases/{release['id']} -> {st}")
        if st != 200:
            log(f"::error::更新失败: {str(rel2)[:400]}")
            return 1
        release = rel2
    else:
        log("=== 2) 创建 Release ===")
        st, rel2 = api("POST", f"/repos/{a.repo}/releases", token, payload)
        log(f"  POST /releases -> {st}")
        if st not in (200, 201):
            log(f"::error::创建 Release 失败 HTTP {st}: {str(rel2)[:400]}")
            return 1
        release = rel2
        log(f"  已创建: id={release.get('id')} html_url={release.get('html_url')}")

    upload_url = release.get("upload_url")
    if not upload_url:
        log("::error::响应里没有 upload_url")
        return 1

    # ---- 3) 上传 asset（同名先删，避免 422） ----
    log("=== 3) 上传 .fpk 附件 ===")
    name = os.path.basename(a.file)
    st, assets = api("GET", f"/repos/{a.repo}/releases/{release['id']}/assets", token)
    if st == 200 and isinstance(assets, list):
        for asset in assets:
            if asset.get("name") == name:
                log(f"  已存在同名附件 id={asset.get('id')}，先删除")
                std, _ = api("DELETE", f"/repos/{a.repo}/releases/assets/{asset['id']}", token)
                log(f"  DELETE asset -> {std}")
    st, up = upload_asset(upload_url, token, a.file)
    log(f"  POST upload -> {st}")
    if st not in (200, 201):
        log(f"::error::上传附件失败 HTTP {st}: {str(up)[:400]}")
        return 1

    # ---- 4) 最终验证（不信任何中间结果，重新查一遍） ----
    log("=== 4) 最终验证 ===")
    st, final = api("GET", f"/repos/{a.repo}/releases/tags/{a.tag}", token)
    log(f"  GET /releases/tags/{a.tag} -> {st}")
    if st != 200 or not isinstance(final, dict):
        log("::error::发布后仍查不到 Release")
        return 1
    draft = final.get("draft")
    fpks = [x.get("name") for x in (final.get("assets") or [])
            if str(x.get("name", "")).lower().endswith(".fpk")]
    log(f"  draft={draft}  .fpk 附件={fpks}")
    if draft:
        log("::error::Release 仍是 draft（不会显示在 Releases 页面）")
        return 1
    if not fpks:
        log("::error::Release 里没有 .fpk 附件")
        return 1

    print(f"✅ 发布成功: {final.get('html_url')}")
    print(f"   附件: {', '.join(fpks)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
