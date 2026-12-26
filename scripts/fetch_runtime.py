#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
下载并解压 fpk 内置运行时：Linux Node + Chrome-for-Testing。

产物布局（build_fpk.py 依赖此布局）：
    <dest>/runtime/node/bin/node                                              （--skip-node 时无此目录）
    <dest>/runtime/chromium/chrome-headless-shell/linux-<ver>/chrome-headless-shell-linux64/chrome-headless-shell
      —— 用 chrome-headless-shell（无头抓取专用，zip 112MB vs 完整 chrome 167MB）

说明：
- 飞牛上跑的应用默认**不带 node**（--skip-node）：用系统里的 node —— 实测是用户装的
  `nodejs_v22` 应用（/usr/local/bin/node，v22.24.0），cmd/main 会做存在性与版本检查。
- 浏览器必须是 headless-shell：`utils/browserLauncher.js` 的补丁把 headless:true 转成 'shell'。

幂等：目标已存在则跳过（CI 缓存友好）。

用法：
    python3 fetch_runtime.py --dest <app目录> [--node-major 22] [--chrome-version 145.0.7632.67] [--skip-node]

环境变量：
    NODE_MAJOR      覆盖 Node 大版本（默认从上游 Dockerfile 的 FROM node:XX 推断）
    CHROME_VERSION  覆盖 Chrome-for-Testing 版本
"""
import argparse
import glob
import json
import os
import re
import shutil
import tarfile
import time
import urllib.request
import zipfile

DEFAULT_CHROME_VERSION = "145.0.7632.67"
DEFAULT_NODE_MAJOR = "22"


def dl_stream(url, path, max_retries=10):
    """流式下载到磁盘（边下边写），失败从已落盘字节处用 Range 续传。"""
    block = 1 << 20
    for attempt in range(1, max_retries + 1):
        offset = os.path.getsize(path) if os.path.exists(path) else 0
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            if offset:
                req.add_header("Range", f"bytes={offset}-")
            with urllib.request.urlopen(req, timeout=120) as r:
                if offset and r.status == 200:
                    offset = 0  # 服务端忽略 Range，从头开始
                mode = "ab" if offset else "wb"
                written = offset
                with open(path, mode) as f:
                    while True:
                        chunk = r.read(block)
                        if not chunk:
                            break
                        f.write(chunk)
                        written += len(chunk)
            print(f"  OK {os.path.basename(path)} ({written} bytes, attempt {attempt})", flush=True)
            return written
        except Exception as e:
            cur = os.path.getsize(path) if os.path.exists(path) else 0
            print(f"  attempt {attempt} failed @offset {cur}: {type(e).__name__}: {e}", flush=True)
            time.sleep(min(5 * attempt, 30))
    raise RuntimeError(f"download failed after {max_retries} retries: {url}")


def infer_node_major(upstream_dir):
    """从上游 Dockerfile 的 FROM node:XX 推断 Node 大版本，跟随上游升级。"""
    df = os.path.join(upstream_dir, "Dockerfile")
    if os.path.isfile(df):
        with open(df, "r", encoding="utf-8", errors="replace") as f:
            txt = f.read()
        m = re.search(r"FROM\s+node:(\d+)", txt)
        if m:
            return m.group(1)
    return DEFAULT_NODE_MAJOR


def fetch_node(dest, major):
    node_bin = os.path.join(dest, "runtime/node/bin/node")
    if os.path.exists(node_bin):
        print("node already present, skip", flush=True)
        return
    idx = json.loads(
        urllib.request.urlopen("https://nodejs.org/dist/index.json", timeout=60).read()
    )
    cands = [x["version"] for x in idx if x["version"].startswith(f"v{major}.")]
    if not cands:
        raise SystemExit(f"no node v{major}.x found")
    ver = cands[0]
    print(f"node version: {ver}", flush=True)

    archive = os.path.join(dest, "runtime/node.archive")
    ext = None
    for e in ("tar.gz", "tar.xz"):
        url = f"https://nodejs.org/dist/{ver}/node-{ver}-linux-x64.{e}"
        try:
            dl_stream(url, archive, max_retries=6)
            ext = e
            break
        except Exception as ex:
            print(f"  try {e} failed: {ex}", flush=True)
    if not ext:
        raise SystemExit("node download failed")

    mode = "r:gz" if ext == "tar.gz" else "r:xz"
    tmp = os.path.join(dest, "runtime/node_tmp")
    if os.path.isdir(tmp):
        shutil.rmtree(tmp)
    os.makedirs(tmp)
    with tarfile.open(archive, mode) as t:
        members = t.getmembers()
        top = members[0].name.split("/")[0]
        for m in members:
            if m.name == top:
                continue
            rel = m.name[len(top) + 1:] if m.name.startswith(top + "/") else m.name
            if not rel:
                continue
            m.name = rel
            t.extract(m, tmp, filter="data")

    node_dst = os.path.join(dest, "runtime/node")
    os.makedirs(node_dst, exist_ok=True)
    for item in os.listdir(tmp):
        s = os.path.join(tmp, item)
        d = os.path.join(node_dst, item)
        if os.path.exists(d):
            shutil.rmtree(d) if os.path.isdir(d) else os.remove(d)
        os.replace(s, d)
    shutil.rmtree(tmp, ignore_errors=True)
    if os.path.exists(archive):
        os.remove(archive)
    print("node extracted:", os.path.exists(node_bin), flush=True)
    if not os.path.exists(node_bin):
        raise SystemExit("node extraction failed")


HS_DIR = "chrome-headless-shell-linux64"  # zip 顶层目录名


def fetch_chrome(dest, chrome_ver):
    """下载 chrome-headless-shell（无头抓取专用；比完整 chrome 小 ~55MB zip）。"""
    chrome_bin = os.path.join(
        dest,
        f"runtime/chromium/chrome-headless-shell/linux-{chrome_ver}/{HS_DIR}/chrome-headless-shell",
    )
    if os.path.exists(chrome_bin):
        print("chrome-headless-shell already present, skip", flush=True)
        return
    zpath = os.path.join(dest, "runtime/chrome-headless-shell.zip")
    mirrors = [
        f"https://cdn.npmmirror.com/binaries/chrome-for-testing/{chrome_ver}/linux64/{HS_DIR}.zip",
        f"https://storage.googleapis.com/chrome-for-testing-public/{chrome_ver}/linux64/{HS_DIR}.zip",
    ]
    done = False
    for mi, murl in enumerate(mirrors, 1):
        print(f"[chrome-headless-shell mirror {mi}/{len(mirrors)}] {murl}", flush=True)
        try:
            dl_stream(murl, zpath, max_retries=12)
            if os.path.getsize(zpath) < 50_000_000:
                raise RuntimeError("headless-shell.zip too small, likely error page")
            done = True
            break
        except Exception as e:
            print(f"  mirror failed: {e}", flush=True)
            if os.path.exists(zpath):
                os.remove(zpath)  # 不同 host 偏移无意义，换源重下
    if not done:
        raise SystemExit("chrome-headless-shell download failed")

    chrome_dest = os.path.join(dest, f"runtime/chromium/chrome-headless-shell/linux-{chrome_ver}")
    os.makedirs(chrome_dest, exist_ok=True)
    with zipfile.ZipFile(zpath) as z:
        z.extractall(chrome_dest)
    os.remove(zpath)
    for b in glob.glob(os.path.join(chrome_dest, HS_DIR, "chrome-headless-shell")):
        try:
            os.chmod(b, 0o755)
        except OSError:
            pass
    print("chrome-headless-shell extracted:", os.path.exists(chrome_bin), flush=True)
    if not os.path.exists(chrome_bin):
        raise SystemExit("chrome-headless-shell extraction failed")


def _rm(p):
    """删除文件或目录（存在才删）。"""
    if os.path.isdir(p) and not os.path.islink(p):
        shutil.rmtree(p, ignore_errors=True)
    elif os.path.exists(p) or os.path.islink(p):
        try:
            os.remove(p)
        except OSError:
            pass


def prune_runtime(dest):
    """裁掉运行时里用不到的文档/头文件/多语言包，减小 fpk 体积（不改任何运行时行为）。

    实测（node 22 + chrome 145）：未压缩 617MB -> 469MB；tar.gz 263MB -> 223MB（省约 40MB）：
    - node/include、node/lib(自带 npm)、node/share、CHANGELOG/README/LICENSE
      —— 我们只跑 `node app.js`，不用 npm、不编译原生模块，头文件 npm 全用不到
    - chromium locales 仅留 en-US.pak + zh-CN.pak（其余 218 个 .pak 共约 46MB）
    - chromium WidevineCdm(DRM 18MB)、chrome_crashpad_handler(崩溃上报 1.9MB)、hyphen-data(断词 1.8MB)
    说明：locales 缺语言会回退 en-US，所以保留 en-US 是必要的；zh-CN 只是为中文环境稳妥。
    """
    probes = []
    for rel in (
        "node/include", "node/lib", "node/share",
        "node/CHANGELOG.md", "node/README.md", "node/LICENSE",
    ):
        probes.append((rel, os.path.join(dest, "runtime", rel)))

    chrome_bases = (
        glob.glob(os.path.join(dest, "runtime/chromium/chrome-headless-shell/linux-*"))
        + glob.glob(os.path.join(dest, "runtime/chromium/chrome/linux-*"))
    )
    for base in chrome_bases:
        for sub in (HS_DIR, "chrome-linux64"):
            inner = os.path.join(base, sub)
            if not os.path.isdir(inner):
                continue
            for rel in ("WidevineCdm", "chrome_crashpad_handler", "hyphen-data", "LICENSE.headless_shell"):
                probes.append((os.path.join("chromium", os.path.basename(base), sub, rel),
                               os.path.join(inner, rel)))

    removed, skipped = [], []
    for label, path in probes:
        if os.path.exists(path):
            _rm(path)
            removed.append(label)
        else:
            skipped.append(label)

    # locales：只留 en-US.pak / zh-CN.pak
    keep = {"en-US.pak", "zh-CN.pak"}
    dropped = 0
    for base in chrome_bases:
        for sub in (HS_DIR, "chrome-linux64"):
            ldir = os.path.join(base, sub, "locales")
            if not os.path.isdir(ldir):
                continue
            for name in os.listdir(ldir):
                if name in keep:
                    continue
                try:
                    os.remove(os.path.join(ldir, name))
                    dropped += 1
                except OSError:
                    pass

    print(f"  prune: 删除 {len(removed)} 项 + {dropped} 个 locales 语言包"
          f"{'（已裁过，跳过 ' + str(len(skipped)) + ' 项）' if skipped else ''}", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dest", required=True, help="应用根目录（runtime/ 会建在其下）")
    ap.add_argument("--upstream", default=None, help="上游源码目录（用于推断 Node 版本）")
    ap.add_argument("--node-major", default=None)
    ap.add_argument("--chrome-version", default=None)
    ap.add_argument("--skip-node", action="store_true",
                    help="不打包内置 node（改用系统中的 node，如飞牛 nodejs_v22 应用的 /usr/local/bin/node）")
    a = ap.parse_args()

    dest = os.path.abspath(a.dest)
    os.makedirs(os.path.join(dest, "runtime"), exist_ok=True)

    major = a.node_major or os.environ.get("NODE_MAJOR")
    if not major:
        major = infer_node_major(a.upstream or ".")
    chrome_ver = a.chrome_version or os.environ.get("CHROME_VERSION") or DEFAULT_CHROME_VERSION

    print(f"=== fetch runtime -> {dest} (node {'系统(跳过打包)' if a.skip_node else major + '.x'}, "
          f"chrome-headless-shell {chrome_ver}) ===", flush=True)
    if not a.skip_node:
        fetch_node(dest, major)
    else:
        print("skip-node：不下载内置 node（cmd/main 会用系统的 /usr/local/bin/node）", flush=True)
    fetch_chrome(dest, chrome_ver)
    prune_runtime(dest)
    print("ALL DONE", flush=True)


if __name__ == "__main__":
    main()
