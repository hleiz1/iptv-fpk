#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把打好补丁的上游源码 + payload 打成一个飞牛 fnOS 原生 .fpk（双层 tar.gz）。

⚠️ 这是**备用打包路径**（纯 Python，不依赖 fnpack）。
   正式流水线用的是官方 `fnpack build`（见 .github/workflows/build-fpk.yml），
   因为只有官方 fnpack 能生成 fpk 签名（META-INF/）。本脚本产出的包**不含签名**，
   适用于本机没有 fnpack 时的手动打包/调试。

结构与约束（与 fnpack 保持一致）：
  外层 .fpk  : app.tgz + manifest + ICON*.PNG + config/ + cmd/(0755) + wizard/ + LICENSE
  内层 app.tgz: 应用运行目录（含 runtime/node、runtime/chromium、node_modules、ui/）
  manifest.checksum = md5(app.tgz)

用法：
    python3 build_fpk.py --app <已套补丁的应用目录> --payload <payload目录> --out <输出目录>
"""
import argparse
import glob
import hashlib
import io
import os
import shutil
import sys
import tarfile

APP_ID = "com.hleiz.iptv"
DISPLAY_NAME = "iPTV 直播源"
PORT = "1905"
MAINTAINER = "hleiz1"
MAINTAINER_URL = "https://github.com/akiralereal/iptv"
EXCLUDE_DIRS = {"__pycache__", ".git", ".github"}

# 内层需要排除的非运行时文件（测试/文档/CI 文件，减小体积）
EXCLUDE_FILES = {
    ".dockerignore", ".gitattributes", ".gitignore", "docker-compose.yml",
    "system-config.json.example", "epg-sources.json.example", "external-sources.json.example",
}


def md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def inner_mode(rel):
    # 内置运行时全部可执行；应用代码 0644
    if rel.startswith("runtime/"):
        return 0o755
    return 0o644


def outer_mode(rel):
    if rel.startswith("cmd/"):
        return 0o755
    return 0o644


def add_children(t, src, arcroot, mode_fn):
    for name in sorted(os.listdir(src)):
        if ".DELETE." in name:
            continue
        if arcroot == "" and name in EXCLUDE_FILES:
            continue
        full = os.path.join(src, name)
        rel = (arcroot + "/" + name) if arcroot else name
        if os.path.isdir(full):
            if name in EXCLUDE_DIRS:
                continue
            ti = tarfile.TarInfo(rel + "/")
            ti.type = tarfile.DIRTYPE
            ti.mode = 0o755
            ti.mtime = 0
            t.addfile(ti)
            add_children(t, full, rel, mode_fn)
        else:
            ti = tarfile.TarInfo(rel)
            ti.size = os.path.getsize(full)
            ti.mtime = 0
            ti.mode = mode_fn(rel)
            with open(full, "rb") as f:
                t.addfile(ti, f)


def read_upstream_version(app_dir):
    """从上游 package.json 读版本号，保证 manifest 与包内版本一致。"""
    pkg = os.path.join(app_dir, "package.json")
    with open(pkg, "r", encoding="utf-8") as f:
        import json
        return json.load(f).get("version", "0.0.0")


def write_manifest(path, version, checksum):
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
        "checksum              = " + checksum,
    ]
    with open(path, "w", newline="\n", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--app", required=True, help="已套补丁的应用目录（含 node_modules/runtime）")
    ap.add_argument("--payload", required=True, help="payload 目录（fpkroot + app_overlay）")
    ap.add_argument("--out", default="dist", help="输出目录")
    a = ap.parse_args()

    app = os.path.abspath(a.app)
    payload = os.path.abspath(a.payload)
    outdir = os.path.abspath(a.out)
    os.makedirs(outdir, exist_ok=True)

    fpkroot = os.path.join(payload, "fpkroot")
    for need in ("cmd", "config", "ICON.PNG", "ICON_256.PNG"):
        if not os.path.exists(os.path.join(fpkroot, need)):
            print(f"[FAIL] payload 缺少 {need}", file=sys.stderr)
            return 1

    # 前置校验：运行时必须存在（避免打出跑不起来的包）
    # 注意：node 现在不打包（用系统 node，见 cmd/main）；只要求浏览器在。
    # 浏览器优先 chrome-headless-shell（fetch_runtime 默认），旧布局（完整 chrome）兜底。
    has_chrome = any(glob.glob(os.path.join(app, pat)) for pat in (
        "runtime/chromium/chrome-headless-shell/linux-*/chrome-headless-shell-linux64/chrome-headless-shell",
        "runtime/chromium/chrome/linux-*/chrome-linux64/chrome",
    ))
    if not has_chrome:
        print("[FAIL] 应用目录缺少内置浏览器（chrome-headless-shell），请先运行 fetch_runtime.py", file=sys.stderr)
        return 1
    if not os.path.isdir(os.path.join(app, "node_modules")):
        print("[FAIL] 应用目录缺少 node_modules，请先 npm ci", file=sys.stderr)
        return 1

    # 把 app_overlay（ui/ 等壳专属文件）合进 app 目录
    overlay = os.path.join(payload, "app_overlay")
    if os.path.isdir(overlay):
        for item in os.listdir(overlay):
            s = os.path.join(overlay, item)
            d = os.path.join(app, item)
            if os.path.isdir(s):
                shutil.copytree(s, d, dirs_exist_ok=True)
            else:
                shutil.copy2(s, d)
        print("app_overlay merged")

    version = read_upstream_version(app)
    print(f"=== build fpk {APP_ID} v{version} ===")

    # 组装 staging：复制 fpkroot 内容 + 放入 app.tgz/manifest，
    # 不能直接在 payload/ 里生成（污染仓库），也不能漏放（会打出只有壳的 21KB 空包）。
    stage = os.path.join(outdir, "_stage")
    if os.path.isdir(stage):
        shutil.rmtree(stage)
    shutil.copytree(fpkroot, stage)

    # 1) 内层 app.tgz
    app_tgz = os.path.join(stage, "app.tgz")
    with tarfile.open(app_tgz, "w:gz", format=tarfile.GNU_FORMAT) as t:
        add_children(t, app, "", inner_mode)
    app_tgz_size = os.path.getsize(app_tgz)
    print("app.tgz:", app_tgz_size, "bytes")

    # 2) manifest（checksum = md5(app.tgz)）
    checksum = md5_file(app_tgz)
    manifest = os.path.join(stage, "manifest")
    write_manifest(manifest, version, checksum)
    print("manifest checksum:", checksum)

    # 3) 外层 fpk
    out_fpk = os.path.join(outdir, f"{APP_ID}-{version}.fpk")
    if os.path.exists(out_fpk):
        os.remove(out_fpk)
    with tarfile.open(out_fpk, "w:gz", format=tarfile.GNU_FORMAT) as t:
        add_children(t, stage, "", outer_mode)
    fpk_size = os.path.getsize(out_fpk)
    print("fpk:", out_fpk, fpk_size, "bytes")

    # 4) 产物校验（不通过就失败，绝不交付坏包）
    if md5_file(app_tgz) != checksum:
        print("[FAIL] app.tgz 在打包过程中被改动，checksum 不一致", file=sys.stderr)
        return 1
    # 体积合理性：app.tgz 已是 gzip，外层再压一次不应显著变小；
    # 若 fpk 远小于 app.tgz，说明 app.tgz 根本没被打进外层（曾经踩过：21KB 空壳包）
    if fpk_size < app_tgz_size * 0.9:
        print(f"[FAIL] fpk({fpk_size}) 远小于 app.tgz({app_tgz_size})，外层可能未包含 app.tgz", file=sys.stderr)
        return 1
    # 复核：从产物里读回 app.tgz 并比对 md5
    with tarfile.open(out_fpk, "r:gz") as t:
        names = t.getnames()
        if "app.tgz" not in names or "manifest" not in names:
            print(f"[FAIL] 外层缺少 app.tgz/manifest，实际成员: {names[:10]}", file=sys.stderr)
            return 1
        inner_bytes = t.extractfile("app.tgz").read()
    if hashlib.md5(inner_bytes).hexdigest() != checksum:
        print("[FAIL] 产物内 app.tgz 的 md5 与 manifest 不一致", file=sys.stderr)
        return 1
    print(f"DONE: {out_fpk}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
