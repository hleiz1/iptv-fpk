#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
校验产出的 .fpk 是否符合 fnOS 1.2.x 原生 fpk 规范，并确认 fnOS 补丁真的进了包。

fail-closed：任何一项不通过即 exit 1，不允许把坏包发出去。

用法：
    python3 verify_fpk.py <fpk文件>
"""
import io
import glob
import hashlib
import os
import sys
import tarfile

APP_ID = "com.hleiz.iptv"

# 9 个 fnOS 1.2.x 必需生命周期脚本（少一个就装不上）
CMD_REQUIRED = [
    "main", "install_init", "install_callback", "upgrade_init",
    "upgrade_callback", "uninstall_init", "uninstall_callback",
    "config_init", "config_callback",
]
# 我们额外加的一键自更新脚本
CMD_EXTRA = ["apply-update.sh"]

# 补丁必须真的在包里（防止「打包了没打补丁的源码」）
PATCH_ANCHORS = {
    "app.js": [
        "function fnosBasePrefix",
        "stripFnosPrefix(url)",
        "function isFnosDeploy",
        "function fnosCmdDirs",
        "async function applyFnosUpdate",
        "'/api/apply-update'",
        "deployType: isFnosPkg",
        "routePath === '/' || routePath === `/${adminPath}`",
        "async function serverChanSend",
        "'/api/update-notify'",
    ],
    "web/admin.html": [
        "p.endsWith('/index.cgi')",
        "async function applyUpdate",
        "一键更新",
        "replace(/\\/+$/, '');\n        }",
        "function loadUpdateNotify",
        "id=\"scSendKey\"",
        "upstreamVersionText",
    ],
    "utils/systemConfigAPI.js": [
        "FNPOS_BASE",
    ],
    "utils/browserLauncher.js": [
        "headless === true ? 'shell' : headless",
    ],
}


def md5_bytes(b):
    return hashlib.md5(b).hexdigest()


def main():
    args = [x for x in sys.argv[1:] if not x.startswith("--")]
    expect_sign = None
    for i, x in enumerate(sys.argv):
        if x == "--expect-sign" and i + 1 < len(sys.argv):
            expect_sign = sys.argv[i + 1].strip().lower()
    if not args:
        print("用法: python3 verify_fpk.py <fpk文件> [--expect-sign true|false]", file=sys.stderr)
        return 2
    fpk = args[0]
    if not os.path.isfile(fpk):
        print(f"[FAIL] 文件不存在: {fpk}", file=sys.stderr)
        return 1

    ok = True
    print(f"=== 校验 {fpk} ===")
    if expect_sign:
        print(f"  （期望签名: {expect_sign}）")

    with tarfile.open(fpk, "r:gz") as t:
        outer = {m.name: m for m in t.getmembers()}

        # 1) 必需顶层条目
        print("--- 1) 外层结构 ---")
        for req in ["app.tgz", "manifest", "ICON.PNG", "ICON_256.PNG",
                    "config", "cmd", "wizard", "LICENSE"]:
            present = (req in outer) or ((req + "/") in outer)
            print(f"  {'OK  ' if present else 'MISS'} {req}")
            ok = ok and present

        # 1b) 签名块（fnpack 签名产物）
        print("--- 1b) 签名 (META-INF) ---")
        sig_files = ["META-INF/checksums.json", "META-INF/signature.json", "META-INF/developer.crt"]
        present_sig = [n for n in sig_files if n in outer]
        signed = len(present_sig) == 3
        for n in sig_files:
            print(f"  {'OK  ' if n in outer else 'MISS'} {n}")
        if signed:
            print("  包已签名 ✅")
            # 校验 signature.json 结构
            try:
                import json as _json
                sj = _json.loads(t.extractfile("META-INF/signature.json").read().decode("utf-8"))
                for k in ("version", "algorithm", "certificate_sha256", "signature"):
                    has = k in sj
                    print(f"    {'OK  ' if has else 'MISS'} signature.json.{k}")
                    ok = ok and has
                alg_ok = str(sj.get("algorithm", "")).upper().startswith("RSA")
                print(f"    {'OK  ' if alg_ok else 'FAIL'} algorithm={sj.get('algorithm')}")
                ok = ok and alg_ok
            except Exception as e:
                print(f"    [FAIL] signature.json 解析失败: {e}")
                ok = False
        else:
            print("  包未签名（未签名包手动安装会提示签名风险）")
        if expect_sign == "true" and not signed:
            print("  [FAIL] 期望已签名，但缺少 META-INF 签名块")
            ok = False
        if expect_sign == "false" and signed:
            print("  [WARN] 期望未签名，实际已签名（不视为失败）")

        # 2) cmd 脚本齐全 + 可执行
        print("--- 2) cmd 脚本与权限 ---")
        missing = [n for n in CMD_REQUIRED if f"cmd/{n}" not in outer]
        print(f"  生命周期脚本: {len(CMD_REQUIRED) - len(missing)}/{len(CMD_REQUIRED)}")
        if missing:
            print(f"  MISS {missing}")
            ok = False
        for n in CMD_REQUIRED + CMD_EXTRA:
            m = outer.get(f"cmd/{n}")
            if not m:
                print(f"  MISS cmd/{n}")
                ok = False
                continue
            execok = bool(m.mode & 0o111)
            print(f"  {'OK  ' if execok else 'NO-X'} cmd/{n} mode={oct(m.mode & 0o777)}")
            ok = ok and execok

        # 3) checksum
        print("--- 3) manifest.checksum == md5(app.tgz) ---")
        manifest_text = t.extractfile("manifest").read().decode("utf-8", "replace")
        app_tgz_bytes = t.extractfile("app.tgz").read()
        cs_lines = [l for l in manifest_text.splitlines() if l.strip().startswith("checksum")]
        if not cs_lines:
            print("  [FAIL] manifest 缺少 checksum")
            return 1
        cs = cs_lines[0].split("=", 1)[1].strip()
        real = md5_bytes(app_tgz_bytes)
        print(f"  manifest : {cs}")
        print(f"  md5      : {real}")
        print(f"  match    : {cs == real}")
        ok = ok and (cs == real)

        # manifest 关键字段
        print("--- 4) manifest 字段 ---")
        for key in ("appname", "version", "platform", "service_port",
                    "desktop_applaunchname", "icon"):
            line = [l for l in manifest_text.splitlines() if l.strip().startswith(key)]
            print(f"  {line[0].strip() if line else 'MISSING ' + key}")
            ok = ok and bool(line)

        # privilege 必须是 root（appcenter-cli 需要）
        priv = t.extractfile("config/privilege").read().decode("utf-8", "replace")
        priv_root = '"run-as"' in priv and "root" in priv
        print(f"  {'OK  ' if priv_root else 'FAIL'} config/privilege = {priv.strip()}")
        ok = ok and priv_root

        # 脚本必须 LF（CRLF 在 Linux 上会破坏 #!/bin/bash）
        crlf_bad = []
        for n in CMD_REQUIRED + CMD_EXTRA:
            m = outer.get(f"cmd/{n}")
            if m and b"\r\n" in t.extractfile(f"cmd/{n}").read():
                crlf_bad.append(n)
        print(f"  {'OK  ' if not crlf_bad else 'FAIL'} cmd 脚本行尾 (LF) {crlf_bad if crlf_bad else ''}")
        ok = ok and not crlf_bad

    # 5) 内层：运行时 + 补丁锚点
    print("--- 5) 内层运行时与补丁 ---")
    with tarfile.open(fileobj=io.BytesIO(app_tgz_bytes), mode="r:gz") as t:
        members = {m.name: m for m in t.getmembers()}

        # node：现在不打包（用系统 node，cmd/main 会查找并校验版本）——这里只报告，
        # 有内置 node 也行（向后兼容），没有不算失败。
        node_m = members.get("runtime/node/bin/node")
        print(f"  {'OK  ' if node_m else '--  '} runtime/node/bin/node (可选，默认用系统 node)")

        # 浏览器：必须存在；优先 chrome-headless-shell（headless 抓取专用）
        hs = [n for n in members
              if n.startswith("runtime/chromium/chrome-headless-shell/")
              and n.endswith("chrome-headless-shell-linux64/chrome-headless-shell")]
        if hs:
            cm = members[hs[0]]
            print(f"  OK   {hs[0]} mode={oct(cm.mode & 0o777)}")
            ok = ok and bool(cm.mode & 0o111)
        else:
            chromes = [n for n in members
                       if n.startswith("runtime/chromium/chrome/") and n.endswith("chrome-linux64/chrome")]
            if chromes:
                cm = members[chromes[0]]
                print(f"  OK   {chromes[0]} mode={oct(cm.mode & 0o777)}")
                ok = ok and bool(cm.mode & 0o111)
            else:
                print("  MISS runtime/chromium/.../chrome-headless-shell（或 chrome）")
                ok = False

        print(f"  {'OK  ' if 'app.js' in members else 'MISS'} app.js")

        for rel, anchors in PATCH_ANCHORS.items():
            if rel not in members:
                print(f"  MISS {rel}")
                ok = False
                continue
            content = t.extractfile(rel).read().decode("utf-8", "replace")
            for a in anchors:
                hit = a in content
                print(f"  {'OK  ' if hit else 'MISS'} 补丁锚点 {rel}: {a[:56]}")
                ok = ok and hit

    print("\n=== 结论 ===")
    print("PASS ✅" if ok else "FAIL ❌")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
