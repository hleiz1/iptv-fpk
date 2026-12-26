#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 payload + 已打补丁的上游源码，组装成 fnpack 要求的项目目录结构。

为什么需要这一步：
官方 fnpack 是唯一能给 fpk 签名的工具（签名产物为 META-INF/{checksums.json,signature.json,developer.crt}），
而 fnpack 要求固定的项目结构（app/ + cmd/ + config/ + wizard/ + manifest + ICON*），
与我们的 payload 分离布局不同，所以要先组装。

产物结构：
    <out>/
      app/            ← 上游源码（含 node_modules / runtime / ui）
      cmd/            ← 生命周期脚本 + 守护 + apply-update.sh
      config/         ← privilege / resource
      wizard/         ← 空
      manifest        ← 生成（checksum 交给 fnpack 重算）
      ICON.PNG
      ICON_256.PNG
      LICENSE

权限（关键）：fnpack 会忠实复制源文件的权限位。若 cmd/* 与 runtime/** 丢了可执行位，
fnOS 上 `cmd/main` 无法执行、node/chrome 也无法执行 —— 应用直接起不来。所以这里统一 chmod。

用法：
    python3 assemble_project.py --app <已打补丁的上游目录> --payload <payload目录> --out <项目目录>
"""
import argparse
import glob
import json
import os
import shutil
import stat
import sys

APP_ID = "com.hleiz.iptv"
DISPLAY_NAME = "iPTV 直播源"
PORT = "1905"
MAINTAINER = "hleiz1"
MAINTAINER_URL = "https://github.com/akiralereal/iptv"

# 需要保证可执行位的路径前缀
EXEC_PREFIXES = ("cmd/", "runtime/")


def read_version(app_dir):
    with open(os.path.join(app_dir, "package.json"), "r", encoding="utf-8") as f:
        return json.load(f).get("version", "0.0.0")


def write_manifest(path, version):
    desc = ("自托管 IPTV 直播源聚合与分发：咪咕/B站直播抓取、m3u/txt 订阅、EPG 节目单、"
            "用户令牌、可视化管理后台。原生 fpk，内置 Node/Chromium 运行时，支持应用内一键更新。")
    lines = [
        "appname               = " + APP_ID,
        "version               = " + version,
        "display_name          = " + DISPLAY_NAME,
        "desc                  = " + desc,
        "platform              = x86",
        "source                = thirdparty",
        "maintainer            = " + MAINTAINER,
        "maintainer_url        = " + MAINTAINER_URL,
        "distributor           = " + MAINTAINER,
        "distributor_url       = " + MAINTAINER_URL,
        "service_port          = " + PORT,
        "checkport             = true",
        "desktop_uidir         = ui",
        "desktop_applaunchname = " + APP_ID + ".Application",
        "ctl_stop              = true",
        "icon                  = ICON.PNG",
        # fnpack 会重算并覆盖这一行，此处占位以满足「必需字段」检查
        "checksum              = 00000000000000000000000000000000",
    ]
    with open(path, "w", newline="\n", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def fix_perms(root):
    """统一权限：cmd/ 与 runtime/ 下全部 0755，其余 0644；目录 0755。"""
    n_exec = 0
    for dirpath, dirnames, filenames in os.walk(root):
        rel_dir = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if rel_dir == ".":
            rel_dir = ""
        for d in dirnames:
            rel = f"{rel_dir}/{d}" if rel_dir else d
            try:
                os.chmod(os.path.join(dirpath, d), 0o755)
            except OSError:
                pass
        for fn in filenames:
            rel = f"{rel_dir}/{fn}" if rel_dir else fn
            p = os.path.join(dirpath, fn)
            is_exec = any(rel.startswith(pref) for pref in EXEC_PREFIXES)
            mode = 0o755 if is_exec else 0o644
            try:
                # 保留已有可执行位的文件（如 upstream 自带的脚本）
                st = os.stat(p)
                if (st.st_mode & stat.S_IXUSR) and not is_exec:
                    mode = 0o755
                os.chmod(p, mode)
                if mode == 0o755 and is_exec:
                    n_exec += 1
            except OSError:
                pass
    return n_exec


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", required=True, help="已打补丁的上游源码目录")
    ap.add_argument("--payload", required=True, help="payload 目录")
    ap.add_argument("--out", required=True, help="输出的 fnpack 项目目录")
    a = ap.parse_args()

    app = os.path.abspath(a.app)
    payload = os.path.abspath(a.payload)
    out = os.path.abspath(a.out)

    # 前置校验：运行时与依赖必须在，否则打出来的包装上也跑不起来
    # 注意：**不再要求内置 node**（fetch_runtime --skip-node）——运行时用系统 node
    #（飞牛上为 nodejs_v22 应用的 /usr/local/bin/node），由 cmd/main 启动时查找并检查版本。
    # 浏览器优先 chrome-headless-shell（新布局），旧布局（完整 chrome）兜底。
    chrome = None
    for pat in (
        "runtime/chromium/chrome-headless-shell/linux-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "runtime/chromium/chrome/linux-*/chrome-linux64/chrome",
    ):
        hits = glob.glob(os.path.join(app, pat))
        if hits:
            chrome = hits[0]
            break
    if not chrome:
        print("[FAIL] 缺少内置浏览器（chrome-headless-shell），请先运行 fetch_runtime.py", file=sys.stderr)
        return 1
    if not os.path.isdir(os.path.join(app, "node_modules")):
        print("[FAIL] 缺少 node_modules，请先 npm ci", file=sys.stderr)
        return 1

    fpkroot = os.path.join(payload, "fpkroot")
    for need in ("cmd", "config", "ICON.PNG", "ICON_256.PNG"):
        if not os.path.exists(os.path.join(fpkroot, need)):
            print(f"[FAIL] payload 缺少 {need}", file=sys.stderr)
            return 1

    # 重建输出目录
    if os.path.isdir(out):
        shutil.rmtree(out)
    os.makedirs(out)

    version = read_version(app)
    print(f"=== 组装 fnpack 项目 {APP_ID} v{version} -> {out} ===")

    # app/：整体搬移（用 copytree，避免改动源目录的权限）
    print("  app/ ...")
    shutil.copytree(app, os.path.join(out, "app"), symlinks=True)
    # 把壳专属的 ui/ 合进 app/
    overlay = os.path.join(payload, "app_overlay")
    if os.path.isdir(overlay):
        for item in os.listdir(overlay):
            s = os.path.join(overlay, item)
            d = os.path.join(out, "app", item)
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True, symlinks=True)
            else:
                shutil.copy2(s, d)
        print("  app_overlay 已合并")

    for item in ("cmd", "config", "wizard"):
        print(f"  {item}/ ...")
        shutil.copytree(os.path.join(fpkroot, item), os.path.join(out, item))
    for item in ("ICON.PNG", "ICON_256.PNG"):
        shutil.copy2(os.path.join(fpkroot, item), os.path.join(out, item))
    lic = os.path.join(fpkroot, "LICENSE")
    if os.path.exists(lic):
        shutil.copy2(lic, os.path.join(out, "LICENSE"))

    write_manifest(os.path.join(out, "manifest"), version)
    print("  manifest 已生成（checksum 由 fnpack 重算）")

    n = fix_perms(out)
    print(f"  权限已归一：{n} 个可执行文件（cmd/ 与 runtime/）")

    # 自检：关键项必须在且可执行
    # 注意：Windows 没有 Unix 权限位语义，os.access(X_OK) 对无 .exe 后缀的文件会返回 False，
    # 且 chmod 不真正生效。所以可执行位检查只在 POSIX 平台上做（CI 跑在 Linux）。
    problems = []
    check_exec = (os.name != "nt")
    chrome_rel = "app/" + os.path.relpath(chrome, app).replace(os.sep, "/")
    for rel in ("cmd/main", "cmd/apply-update.sh", chrome_rel):
        p = os.path.join(out, rel)
        if not os.path.exists(p):
            problems.append(f"缺失 {rel}")
        elif check_exec and not os.access(p, os.X_OK):
            problems.append(f"不可执行 {rel}")
    if not check_exec:
        print("  [提示] 当前为 Windows，可执行位检查已跳过（由 Linux CI 的 verify 把关）")
    if problems:
        print("[FAIL] 组装自检失败：", file=sys.stderr)
        for x in problems:
            print("   -", x, file=sys.stderr)
        return 1

    print("=== 组装完成 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
