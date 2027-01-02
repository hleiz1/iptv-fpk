#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 fnOS（飞牛）适配补丁应用到上游 iptv 源码。

设计原则（fail-closed，宁红不坏包）：
- 每个补丁用「唯一锚点」精确匹配；锚点在源码里出现次数 != 1 即判定失败并 exit 1。
- 已经打过补丁（检测到标记串）→ 判定为「重复应用」也 exit 1，不静默跳过。
- 任一补丁失败立即终止，不产出半成品包。

用法：
    python3 fnos_patch.py <上游源码目录> [--check]

    --check  只检查所有锚点是否可命中，不写文件（CI 里可用于探测上游是否大改）
"""
import sys
import os
import io

# ============================================================
# 补丁定义
# 每项: (名称, 文件相对路径, 锚点原文, 替换后内容)
# 锚点必须在上游源码里唯一出现，否则失败。
# ============================================================

PATCHES = []


def patch(name, file, old, new):
    PATCHES.append((name, file, old, new))


# ---------- app.js: 1. 补 import ----------
patch(
    "app.js: import spawn/stream 用于 restart 与一键更新",
    "app.js",
    'import http from "node:http"\n'
    "import { localRequestHandlerFor, registerRefResolver, resolverFor, shutdownModules } from './extractors/registry.js'",
    'import http from "node:http"\n'
    'import { spawn } from "node:child_process"\n'
    'import { Readable, Transform } from "node:stream"\n'
    'import { pipeline } from "node:stream/promises"\n'
    'import { createWriteStream, writeFileSync, chmodSync } from "node:fs"\n'
    "import { localRequestHandlerFor, registerRefResolver, resolverFor, shutdownModules } from './extractors/registry.js'",
)

# ---------- app.js: 1b. 额外引入 compareVersions（fnOS 下自行比较 Release 版本） ----------
patch(
    "app.js: 引入 compareVersions 供 fnOS 版本比较",
    "app.js",
    'import { checkForUpdate } from "./utils/updateCheck.js";',
    'import { checkForUpdate, compareVersions } from "./utils/updateCheck.js";',
)

# ---------- app.js: 2. fnOS 工具函数 + 子路径剥离 ----------
UPDATE_NOTIFY_HELPERS = r'''// ===== fnOS 补丁：上游版本查询 + Server酱 新版本通知 =====
const UPSTREAM_VERSION_REPO = (process.env.FNPOS_UPSTREAM_REPO || 'akiralereal/iptv').trim()

function updateNotifyFilePath() {
  return dataPath('update-notify.json')
}

function readUpdateNotifyConf() {
  const conf = { enabled: false, sendKey: '', lastCheckAt: 0, lastUpstream: '', lastRelease: '', notifiedUpstream: '', notifiedRelease: '', lastSend: null }
  try {
    const raw = JSON.parse(readFileSync(updateNotifyFilePath(), 'utf8'))
    if (raw && typeof raw === 'object') Object.assign(conf, raw)
  } catch (e) { /* 首次运行：文件还不存在 */ }
  return conf
}

function writeUpdateNotifyConf(conf) {
  const file = updateNotifyFilePath()
  writeFileSync(file, JSON.stringify(conf, null, 2))
  try { chmodSync(file, 0o600) } catch (e) { /* 个别平台不支持就跳过 */ }
}

function maskServerChanKey(key) {
  const s = String(key || '')
  if (!s) return ''
  return `${s.slice(0, 3)}…${s.slice(-4)}`
}

// 上游 akiralereal/iptv 最新的 tag（上游发版只打 tag，不一定建 Release，所以查 tags 而不是 releases/latest）
async function fetchUpstreamLatestVersion() {
  const apiUrl = `https://api.github.com/repos/${UPSTREAM_VERSION_REPO}/tags?per_page=100`
  const mirrors = [
    u => u,
    u => u.replace('https://api.github.com/', 'https://ghfast.top/https://api.github.com/'),
    u => u.replace('https://api.github.com/', 'https://gh-proxy.com/https://api.github.com/'),
  ]
  const toNums = v => String(v).replace(/^v/i, '').split('.').map(n => parseInt(n, 10) || 0)
  const cmp = (a, b) => {
    const A = toNums(a), B = toNums(b)
    for (let i = 0; i < Math.max(A.length, B.length); i++) {
      const d = (A[i] || 0) - (B[i] || 0)
      if (d) return d
    }
    return 0
  }
  let lastErr = '所有镜像均失败'
  for (const transform of mirrors) {
    const url = transform(apiUrl)
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 10000)
    try {
      const resp = await fetch(url, {
        headers: { 'User-Agent': 'iptv-fpk-update-checker', 'Accept': 'application/vnd.github+json' },
        signal: controller.signal
      })
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      const list = await resp.json()
      const tags = (Array.isArray(list) ? list : []).map(t => String((t && t.name) || '').trim()).filter(t => /^v?\d+(\.\d+)+$/i.test(t))
      if (!tags.length) throw new Error('上游 tags 里没有 semver 版本')
      tags.sort(cmp)
      return { ok: true, version: tags[tags.length - 1].replace(/^v/i, '') }
    } catch (e) {
      lastErr = e.message
      printYellow(`上游 tags API ${(() => { try { return new URL(url).host } catch { return url } })()} 失败: ${e.message}`)
    } finally {
      clearTimeout(timer)
    }
  }
  return { ok: false, error: lastErr }
}

// Server酱 全版本按 SendKey 前缀自动分流（与官方 serverchan-sdk v1.2 同一套规则）：
//   scx-<uid>-<24位base62>   Server酱 Max      POST https://<uid>.max.ft07.com/v1/send（Bearer 鉴权，Key 不进 URL）
//   sctp<uid>t…              原 Server酱³(SC3) POST https://<uid>.push.ft07.com/send/<key>.send（官方公告 2027 Q1 下线）
//   SCT…                     Server酱 Turbo    POST https://sctapi.ftqq.com/<key>.send
//   其它（旧 sckey，SCU…T…）  旧版 Server酱     POST https://sc.ftqq.com/<key>.send（官方已升级为新版，多半要换新 Key）
async function serverChanSend(sendKey, title, desp) {
  const key = String(sendKey || '').trim()
  if (!key) return { ok: false, message: '还没有填 Server酱 SendKey' }
  const cleanTitle = (String(title || '').replace(/[\r\n]+/g, ' ').trim().slice(0, 32)) || 'iPTV 通知'
  const cleanDesp = String(desp || '').slice(0, 30000)
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), 15000)
  const formOptions = (url) => ({
    method: 'POST',
    headers: { 'Content-Type': 'application/x-www-form-urlencoded;charset=UTF-8' },
    body: new URLSearchParams({ title: cleanTitle, desp: cleanDesp }).toString(),
    signal: controller.signal
  })
  try {
    const maxMatch = /^scx-(\d+)-/i.exec(key)
    const sc3Match = /^sctp(\d+)t/i.exec(key)
    let version = '旧版 Server酱'
    let url = `https://sc.ftqq.com/${encodeURIComponent(key)}.send`
    let options = formOptions(url)
    if (maxMatch) {
      version = 'Server酱 Max'
      url = `https://${maxMatch[1]}.max.ft07.com/v1/send`
      options = {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${key}` },
        body: JSON.stringify({ title: cleanTitle, desp: cleanDesp }),
        signal: controller.signal
      }
    } else if (sc3Match) {
      version = 'Server酱³'
      url = `https://${sc3Match[1]}.push.ft07.com/send/${encodeURIComponent(key)}.send`
      options = formOptions(url)
    } else if (/^sct/i.test(key)) {
      version = 'Server酱 Turbo'
      url = `https://sctapi.ftqq.com/${encodeURIComponent(key)}.send`
      options = formOptions(url)
    }
    const resp = await fetch(url, options)
    const text = await resp.text()
    let data = null
    try { data = JSON.parse(text) } catch (e) { /* 非 JSON 响应 */ }
    if (maxMatch) {
      // /v1/send：HTTP 200 且带 pushid / message_id 即受理成功；失败是 {"error":"invalid_key"} 这类
      if (resp.ok && data && (data.pushid || data.message_id)) return { ok: true, message: `已发送（${version}）` }
      const errText = data ? (data.error || data.code || data.message) : text.slice(0, 140)
      return { ok: false, message: `${version} 返回异常（HTTP ${resp.status}）: ${typeof errText === 'string' ? errText : JSON.stringify(errText).slice(0, 140)}` }
    }
    const code = data ? Number(data.code ?? data.errno) : NaN
    if (resp.ok && code === 0) return { ok: true, message: `已发送（${version}）` }
    const detail = data ? (data.message || data.errmsg || JSON.stringify(data).slice(0, 140)) : text.slice(0, 140)
    return { ok: false, message: `${version} 返回异常（HTTP ${resp.status}）: ${detail}` }
  } catch (e) {
    return { ok: false, message: `请求 Server酱失败: ${e.message}` }
  } finally {
    clearTimeout(timer)
  }
}

function updateNotifyStatePayload(conf) {
  return {
    success: true,
    enabled: !!conf.enabled,
    hasKey: !!conf.sendKey,
    keyHint: maskServerChanKey(conf.sendKey),
    upstreamVersion: conf.lastUpstream || '',
    releaseVersion: conf.lastRelease || '',
    lastCheckAt: conf.lastCheckAt || 0,
    lastSend: conf.lastSend || null,
    upstreamRepo: UPSTREAM_VERSION_REPO
  }
}

let versionNotifyRunning = false
// 查一次「上游最新版本 / 本仓库最新 fpk」，与上次通知过的版本比对：
//   ① 新 fpk 已发布、且比当前运行的高 → 推「可一键更新」；
//   ② 上游有新版、而本仓库的包没跟上 → 推「多半是 GitHub Actions 构建失败」
//      （v5.32~v5.34 就曾因上游改代码导致锚点不匹配、构建全红而应用端毫无感知）。
// 同一版本只推一次（notifiedUpstream / notifiedRelease 落盘去重）；推送失败不记账，下一轮再试。
async function checkVersionNotify(push = true) {
  if (versionNotifyRunning) return { ok: false, message: '上一轮版本检查还没结束' }
  versionNotifyRunning = true
  try {
    const requireVN = createRequire(import.meta.url)
    const pkgVN = requireVN('./package.json')
    const currentVersion = String(pkgVN.version || '')
    const conf = readUpdateNotifyConf()
    const releaseRepo = (process.env.FNPOS_UPDATE_REPO || 'hleiz1/iptv-fpk').trim()
    const [up, own] = await Promise.all([fetchUpstreamLatestVersion(), fetchOwnLatestVersion(releaseRepo)])
    conf.lastCheckAt = Date.now()
    if (up.ok && up.version) conf.lastUpstream = up.version
    if (own.ok && own.version) conf.lastRelease = own.version

    // 推送规则（用户 2027-01-02 约定）：**「关于我们」里版本号不一致才推送，一致就不推**。
    // 一致 = 上游最新版本 与 当前运行版本 相同、且本仓库没有更新的 fpk
    // （刚升到 v5.35.0 且上游也是 v5.35.0 时，就不再推任何版本消息）。
    const upv = up.ok ? up.version : ''
    const ownv = own.ok ? own.version : ''
    const sameAsRunning = v => !!v && compareVersions(v, currentVersion) === 0
    const upstreamDiffers = !!upv && !sameAsRunning(upv)
    const releaseNewer = !!ownv && compareVersions(ownv, currentVersion) > 0
    const notices = []
    if (push && (upstreamDiffers || releaseNewer)) {
      // ① 本仓库有新 fpk、比当前运行的高 → 可一键更新
      if (ownv && releaseNewer && compareVersions(ownv, conf.notifiedRelease || '0') > 0) {
        notices.push({
          kind: 'release',
          version: ownv,
          title: `新版本 v${ownv} 已发布`,
          text: `当前运行 v${currentVersion}，本仓库已发布 v${ownv}。到后台「关于我们」点「检查更新 → 一键更新」即可升级。\n\nRelease: https://github.com/${releaseRepo}/releases/tag/v${ownv}`
        })
      }
      // ② 上游版本与当前运行不一致、且比我们最新的 fpk 还新 → 包没跟上（多半 GitHub Actions 构建失败）
      const ourLatest = ownv || conf.lastRelease || ''
      if (upv && upstreamDiffers && compareVersions(upv, ourLatest || currentVersion) > 0 && compareVersions(upv, conf.notifiedUpstream || '0') > 0) {
        notices.push({
          kind: 'upstream',
          version: upv,
          title: `上游已发布 v${upv}，我们的包还没跟上`,
          text: `上游 ${UPSTREAM_VERSION_REPO} 最新 v${upv}，而本仓库最新 fpk 是 ${ourLatest ? 'v' + ourLatest : '（未知）'}。多半是 GitHub Actions 构建失败（上游改了代码、补丁锚点不匹配），请到仓库 Actions 看日志。\n\n上游: https://github.com/${UPSTREAM_VERSION_REPO}\n构建: https://github.com/${releaseRepo}/actions`
        })
      }
    }
    let sendResult = null
    if (notices.length && conf.enabled && conf.sendKey) {
      const title = notices.length === 1 ? `【iPTV】${notices[0].title}` : `【iPTV】${notices.length} 条版本通知`
      const desp = notices.map(n => `**${n.title}**\n\n${n.text}`).join('\n\n---\n\n')
      sendResult = await serverChanSend(conf.sendKey, title, desp)
      conf.lastSend = { at: Date.now(), ok: !!sendResult.ok, message: sendResult.message, title }
      if (sendResult.ok) {
        for (const n of notices) {
          if (n.kind === 'release') conf.notifiedRelease = n.version
          else conf.notifiedUpstream = n.version
        }
        printGreen(`[版本通知] 已通过 Server酱 推送：${title}`)
      } else {
        printYellow(`[版本通知] Server酱 推送失败：${sendResult.message}`)
      }
    } else if (notices.length) {
      printBlue(`[版本通知] 发现新版本但未开启推送或没填 SendKey：${notices.map(n => n.title).join('；')}`)
    }
    writeUpdateNotifyConf(conf)
    return { ...updateNotifyStatePayload(conf), ok: true, notices: notices.length, message: sendResult ? sendResult.message : '' }
  } catch (e) {
    printRed(`[版本通知] 检查失败: ${e.message}`)
    return { ok: false, message: e.message }
  } finally {
    versionNotifyRunning = false
  }
}

'''

FNOS_HELPERS = '''/**
 * fnOS 子路径兼容：第三方应用被托管在 /cgi/ThirdParty/<app>/index.cgi/ 下。
 * 这里把该前缀从请求路径剥掉，让后续所有路由/鉴权都基于「干净路径」工作。
 * - 优先用环境变量 FNPOS_BASE（由 cmd/main 注入，形如 /cgi/ThirdParty/com.hleiz.iptv/index.cgi）
 * - 未设置时自动探测以 /cgi/ThirdParty/ 开头、含 /index.cgi 的请求
 * 直连（不带前缀）访问时原样返回，不影响裸跑/反代部署。
 */
function fnosBasePrefix() {
  const base = process.env.FNPOS_BASE || ''
  // 注意：返回的前缀不带末尾斜杠，否则下方 u.slice(p.length) 会把干净路径的首个
  // 斜杠也切掉（如 /admin -> admin），导致路由全部落到 channel() 而 500。
  return base ? base.replace(/\\/+$/, '') : ''
}
function stripFnosPrefix(u) {
  const p = fnosBasePrefix()
  if (p && u.startsWith(p)) return u.slice(p.length) || '/'
  if (/^\\/cgi\\/ThirdParty\\/[^/]+\\/index\\.cgi/.test(u)) {
    const rest = u.slice(u.indexOf('/index.cgi') + '/index.cgi'.length)
    return rest || '/'
  }
  return u
}

/**
 * fnOS cmd/ 目录定位：fnOS 里 cmd/ 在 outer（/var/apps/<id>/cmd），而 app.js 的 cwd
 * 是 inner（@appcenter），二者不同，必须多候选探测。优先 FNPOS_CMD_DIR（cmd/main 注入）。
 */
function fnosCmdDirs() {
  const dirs = []
  if (process.env.FNPOS_CMD_DIR) dirs.push(process.env.FNPOS_CMD_DIR)
  const m = (process.env.FNPOS_BASE || '').match(/^\\/cgi\\/ThirdParty\\/([^/]+)\\/index\\.cgi/)
  const appId = m ? m[1] : 'com.hleiz.iptv'
  dirs.push(`/var/apps/${appId}/cmd`)
  dirs.push(`/vol1/@appcenter/${appId}/cmd`)
  dirs.push(`${process.cwd()}/cmd`)
  return dirs
}
function fnosCmdPath(name) {
  const dirs = fnosCmdDirs()
  for (const d of dirs) {
    const p = `${d.replace(/\\/+$/, '')}/${name}`
    if (existsSync(p)) return p
  }
  return `${dirs[0].replace(/\\/+$/, '')}/${name}`
}
/** 是否运行在飞牛 fpk 环境（供 check-update / apply-update 统一判据） */
function isFnosDeploy() {
  return !!(process.env.FNPOS_CMD_DIR || process.env.FNPOS_BASE) || existsSync(fnosCmdPath('main'))
}

/**
 * 查**本仓库**最新 Release 的版本号。
 *
 * 为什么 fnOS 下要查自己的 Release 而不是上游 package.json：
 * - 飞牛上能「一键更新」的对象是我们打的 fpk，上游源码是拿不到的；
 * - 上游 checkForUpdate 读 raw.githubusercontent.com，每镜像 5s 超时，国内常不可达，
 *   全部超时后直接抛 "The operation was aborted."，后台就显示「检查失败」。
 * 不抛异常，返回 { ok, version, error } 由调用方决定是否回退。
 */
async function fetchOwnLatestVersion(repo) {
  const apiUrl = `https://api.github.com/repos/${repo}/releases/latest`
  const mirrors = [
    u => u,
    u => u.replace('https://api.github.com/', 'https://ghfast.top/https://api.github.com/'),
    u => u.replace('https://api.github.com/', 'https://gh-proxy.com/https://api.github.com/'),
  ]
  let lastErr = '所有镜像均失败'
  for (const transform of mirrors) {
    const url = transform(apiUrl)
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 10000) // 10s，比上游 5s 宽松
    try {
      const resp = await fetch(url, {
        headers: { 'User-Agent': 'iptv-fpk-update-checker', 'Accept': 'application/vnd.github+json' },
        signal: controller.signal
      })
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      const data = await resp.json()
      const tag = String(data?.tag_name || '').trim()
      if (!tag) throw new Error('Release 响应缺少 tag_name')
      return { ok: true, version: tag.replace(/^v/i, '') }
    } catch (e) {
      lastErr = e.message
      printYellow(`Release API ${(() => { try { return new URL(url).host } catch { return url } })()} 失败: ${e.message}`)
    } finally {
      clearTimeout(timer)
    }
  }
  return { ok: false, error: lastErr }
}

/**
 * fnOS 一键自更新：从 GitHub Release 找到新版 .fpk 并下载，随后交给 cmd/apply-update.sh
 * 在后台完成 appcenter-cli 重装（重装会杀掉本进程，故必须 detached）。
 */
async function applyFnosUpdate(targetVersion) {
  const repo = (process.env.FNPOS_UPDATE_REPO || 'hleiz1/iptv-fpk').trim()
  if (!/^[\\w.-]+\\/[\\w.-]+$/.test(repo)) throw new Error(`更新仓库配置非法: ${repo}`)
  const apiUrl = `https://api.github.com/repos/${repo}/releases/latest`

  // GitHub API 国内时通时不通，按镜像回退
  const apiMirrors = [
    u => u,
    u => u.replace('https://api.github.com/', 'https://ghfast.top/https://api.github.com/'),
    u => u.replace('https://api.github.com/', 'https://gh-proxy.com/https://api.github.com/'),
  ]
  let release = null
  let lastErr = null
  for (const transform of apiMirrors) {
    const url = transform(apiUrl)
    const controller = new AbortController()
    const timer = setTimeout(() => controller.abort(), 8000)
    try {
      const resp = await fetch(url, {
        headers: { 'User-Agent': 'iptv-fpk-updater', 'Accept': 'application/vnd.github+json' },
        signal: controller.signal
      })
      if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
      release = await resp.json()
      break
    } catch (e) {
      lastErr = e
      printYellow(`Release API ${url} 失败: ${e.message}`)
    } finally {
      clearTimeout(timer)
    }
  }
  if (!release) {
    const status = lastErr?.message || ''
    if (/404/.test(status)) {
      throw new Error(`更新仓库 ${repo} 还没有任何 Release。请先在该仓库创建 Release 并上传打包好的 .fpk 安装包，再点一键更新`)
    }
    throw new Error(`无法访问 GitHub Release: ${status || '网络不可用'}`)
  }

  // 选 asset：优先精确匹配目标版本的 .fpk，否则取第一个 .fpk
  const assets = Array.isArray(release.assets) ? release.assets : []
  const fpks = assets.filter(a => /\\.fpk$/i.test(a.name || ''))
  if (fpks.length === 0) throw new Error(`Release ${release.tag_name || ''} 中没有 .fpk 安装包，请在该 Release 上传打包好的 .fpk 后重试`)
  let asset = fpks[0]
  if (targetVersion) {
    const exact = fpks.find(a => (a.name || '').includes(targetVersion))
    if (exact) asset = exact
  }

  // 下载 .fpk 到数据目录。
  // 国内直连 github.com/releases 基本拿不到，必须走镜像；镜像域名本身也会 DNS 抖动，所以：
  // 1) 镜像池要够多（单个域名挂掉不至于全盘失败）
  // 2) 每个镜像重试 2 次（EAI_AGAIN / 超时属临时故障）
  // 3) 单次超时 10 分钟 + 传输停滞 60 秒判死 + 整体 25 分钟截止（250MB+ 可能很慢）
  // 4) 下完校验字节数，避免把半截文件当成成功去重装
  // 5) 环境变量 FNPOS_UPDATE_MIRRORS（逗号分隔前缀）可追加自定义镜像，优先尝试
  // 6) 数据目录里已有同名等大文件就直接用，省得重复下
  const updateDir = dataPath('_update')
  mkdirSync(updateDir, { recursive: true })
  const dest = `${updateDir}/${asset.name}`
  const rawUrl = asset.browser_download_url

  // 关键修正：本文件用的 fetch 是 node-fetch v3，resp.body 本身就是 Node 流（PassThrough），
  // pipeline 直接吃；只有 web ReadableStream（原生 fetch/undici，带 getReader）才要 Readable.fromWeb。
  // 此前一律 Readable.fromWeb(resp.body) ⇒ 能连上的镜像也当场失败：
  //   The "readableStream" argument must be an instance of ReadableStream. Received an instance of PassThrough
  const toNodeStream = (body) => (body && typeof body.getReader === 'function') ? Readable.fromWeb(body) : body

  const mirrorHosts = [
    ['ghproxy.net', 'https://ghproxy.net/'],
    ['ghproxy.cn', 'https://ghproxy.cn/'],
    ['ghfast.top', 'https://ghfast.top/'],
    ['gh-proxy.com', 'https://gh-proxy.com/'],
    ['moeyy', 'https://github.moeyy.xyz/'],
    ['gh-proxy.top', 'https://gh-proxy.top/'],
    ['ghproxy.cc', 'https://ghproxy.cc/'],
    ['ghps.cc', 'https://ghps.cc/'],
    ['hub.gitmirror', 'https://hub.gitmirror.com/'],
    ['gh.llkk.cc', 'https://gh.llkk.cc/'],
    ['ghproxy.cfd', 'https://ghproxy.cfd/'],
  ]
  for (const rawPrefix of String(process.env.FNPOS_UPDATE_MIRRORS || '').split(',')) {
    const prefix = rawPrefix.trim()
    if (!/^https?:\\/\\//.test(prefix)) continue
    let label = prefix
    try { label = new URL(prefix).host } catch {}
    mirrorHosts.unshift([label, prefix.endsWith('/') ? prefix : prefix + '/'])
  }
  const dlMirrors = [['直连', rawUrl]]
  for (const [label, prefix] of mirrorHosts) {
    dlMirrors.push([label, rawUrl.replace('https://github.com/', prefix + 'https://github.com/')])
  }

  const deadline = Date.now() + 25 * 60 * 1000
  let downloaded = false
  const dlErrors = []

  // 复用判据：大小相同 **且** 与上次下载时记录的 asset.id 一致。
  // 只看大小会被「同版本重建」坑：同名 Release 资产被重新上传后大小可能一样（或镜像给了缓存的旧元数据），
  // 就会复用上一版 fpk 装回旧代码（2027-01-01 v5.34.0 重建时就踩到了）。asset.id 每次上传都不同。
  const assetMetaPath = `${dest}.meta.json`
  let cachedAssetId = ''
  try { cachedAssetId = String(JSON.parse(readFileSync(assetMetaPath, 'utf8')).assetId || '') } catch (e) { /* 旧缓存没有 meta */ }
  const cachedSameAsset = !!asset.id && cachedAssetId === String(asset.id)
  if (existsSync(dest) && asset.size && statSync(dest).size === Number(asset.size) && cachedSameAsset) {
    printBlue(`发现已下载完整的安装包（同一资产 #${asset.id}），跳过下载: ${asset.name}`)
    downloaded = true
  }

  for (const [label, url] of dlMirrors) {
    if (downloaded) break
    if (Date.now() > deadline) { dlErrors.push('总时长超限'); break }
    for (let attempt = 1; attempt <= 2 && !downloaded; attempt++) {
      if (Date.now() > deadline) break
      const controller = new AbortController()
      const remain = Math.max(1000, Math.min(600000, deadline - Date.now()))
      const timer = setTimeout(() => controller.abort(), remain) // 单次最长 10 分钟
      let lastData = Date.now()
      const stallTimer = setInterval(() => { if (Date.now() - lastData > 60000) controller.abort() }, 5000)
      try {
        printBlue(`下载 ${asset.name} (${Math.round((asset.size || 0) / 1048576)}MB) <- ${label}${attempt > 1 ? ` 第${attempt}次` : ''}`)
        const resp = await fetch(url, {
          headers: { 'User-Agent': 'iptv-fpk-updater' },
          signal: controller.signal
        })
        if (!resp.ok) throw new Error(`HTTP ${resp.status}`)
        // 收到数据就续命；停滞 60 秒则 abort，别让卡死连接占着整个超时
        const tap = new Transform({ transform(chunk, _enc, cb) { lastData = Date.now(); cb(null, chunk) } })
        await pipeline(toNodeStream(resp.body), tap, createWriteStream(dest))
        // 校验大小：半截文件重装会失败且难排查
        const gotSize = statSync(dest).size
        if (asset.size && gotSize !== Number(asset.size)) {
          throw new Error(`大小不符(${gotSize} != ${asset.size})`)
        }
        downloaded = true
        try {
          writeFileSync(assetMetaPath, JSON.stringify({ assetId: asset.id || '', size: asset.size || 0, updatedAt: asset.updated_at || '', savedAt: new Date().toISOString() }))
        } catch (e) { printYellow(`写下载元信息失败（不影响更新）: ${e.message}`) }
        printGreen(`下载完成: ${label} (${Math.round(gotSize / 1048576)}MB)`)
      } catch (e) {
        dlErrors.push(`${label}#${attempt}: ${e.message}`)
        printYellow(`镜像 ${label} 第${attempt}次失败: ${e.message}`)
      } finally {
        clearTimeout(timer)
        clearInterval(stallTimer)
      }
    }
  }
  if (!downloaded) {
    throw new Error(`所有下载镜像均失败，请在 Release 页面手动下载 .fpk 后用应用中心安装。尝试记录：${dlErrors.slice(-8).join(' | ')}`)
  }

  // 触发后台重装脚本（detached）：先校验脚本存在，避免白下载 300MB
  const applyScript = fnosCmdPath('apply-update.sh')
  if (!existsSync(applyScript)) throw new Error('缺少 cmd/apply-update.sh，无法完成重装')
  const child = spawn(applyScript, [dest], { detached: true, stdio: ['ignore', 'ignore', 'ignore'] })
  child.unref()

  return {
    success: true,
    downloaded: asset.name,
    version: release.tag_name || '',
    releaseUrl: release.html_url || `https://github.com/${repo}/releases/latest`,
    message: '新版安装包已下载，正在后台安装，服务将短暂中断后自动恢复'
  }
}

''' + UPDATE_NOTIFY_HELPERS + r'''
async function handleRequest(req, res) {

  // 获取请求方法、URL 和请求头
  let { method, url, headers } = req;

  // fnOS 子路径兼容：剥离 /cgi/ThirdParty/<app>/index.cgi 前缀
  url = stripFnosPrefix(url)

  // 清理 URL，去除查询参数
  const urlPath = url.split('?')[0]'''

patch(
    "app.js: 注入 fnOS 工具函数 + 请求路径前缀剥离",
    "app.js",
    "async function handleRequest(req, res) {\n"
    "\n"
    "  // 获取请求方法、URL 和请求头\n"
    "  let { method, url, headers } = req;\n"
    "\n"
    "  // 清理 URL，去除查询参数\n"
    "  const urlPath = url.split('?')[0]",
    FNOS_HELPERS,
)

# ---------- app.js: 3. 桌面根路径直接进后台 ----------
patch(
    "app.js: 根路径 / 也渲染管理后台（飞牛桌面落地页）",
    "app.js",
    "  // 管理后台路由（路径可自定义，默认 /admin；支持 /<adminPath> 和 /密码/<adminPath>）\n"
    "  if (routePath === `/${adminPath}`) {",
    "  // 管理后台路由（路径可自定义，默认 /admin；支持 /<adminPath> 和 /密码/<adminPath>）\n"
    "  // fnOS 落地页：访问应用根路径（/ 或 /cgi/ThirdParty/<app>/index.cgi/）也直接进管理后台\n"
    "  if (routePath === '/' || routePath === `/${adminPath}`) {",
)

# ---------- app.js: 4. restart 在 fnOS 下自行拉起 ----------
patch(
    "app.js: /api/restart 在 fnOS 下调用 cmd/main restart",
    "app.js",
    '      // 2秒后退出进程。注意：本进程仅退出，不会自我拉起，\n'
    '      // 依赖外部守护进程（Docker restart:always / pm2 / systemd）重新启动。\n'
    "      setTimeout(() => {\n"
    '        printMagenta("正在退出进程，等待守护进程（Docker/pm2/systemd）拉起...")\n'
    "        void shutdownProcess()\n"
    "      }, 2000)",
    "      // 2秒后退出进程。Docker/pm2/systemd 环境由外部守护进程拉起；\n"
    "      // fnOS 原生 fpk 环境调用 cmd/main restart 完成 stop+start，避免退出后无人拉起。\n"
    "      setTimeout(() => {\n"
    "        const mainScript = fnosCmdPath('main')\n"
    "        if (existsSync(mainScript)) {\n"
    '          printMagenta("调用 cmd/main restart 重启服务...")\n'
    "          try {\n"
    "            const child = spawn(mainScript, ['restart'], {\n"
    "              detached: true,\n"
    "              stdio: ['ignore', 'ignore', 'ignore']\n"
    "            })\n"
    "            child.unref()\n"
    "            // 不主动 exit：cmd/main stop 会读取 PIDFILE 发信号结束本进程并拉起新的，\n"
    "            // 避免新旧进程竞争或旧进程退出后无人拉起。\n"
    "            return\n"
    "          } catch (e) {\n"
    "            printRed(`调用 cmd/main restart 失败: ${e.message}`)\n"
    "          }\n"
    "        }\n"
    '        printMagenta("正在退出进程，等待外部守护进程（Docker/pm2/systemd）拉起...")\n'
    "        void shutdownProcess()\n"
    "      }, 2000)",
)

# ---------- app.js: 4b. check-update 在 fnOS 下以本仓库 Release 为准 ----------
patch(
    "app.js: check-update 在 fnOS 下改用本仓库 Release 判版本",
    "app.js",
    "        const { latestVersion, hasUpdate } = await checkForUpdate(currentVersion, {\n"
    "          rawUrl: 'https://raw.githubusercontent.com/akiralereal/iptv/main/package.json',\n"
    "          mirrors: GITHUB_RAW_MIRRORS,\n"
    "          fetchImpl: fetch,\n"
    "          // 单个镜像失败属正常回退（会自动尝试下一个），用黄色警告；全部失败才在下方标红\n"
    "          onMirrorError: (url, e) => printYellow(`镜像 ${url} 失败，尝试下一个: ${e.message}`),\n"
    "          onStaleMirror: (url, version) => printYellow(`镜像 ${url} 返回旧版本 ${version}（缓存未过期），尝试下一个`),\n"
    "        })",
    "        // fnOS 部署：以**本仓库最新 Release** 为准 —— 能一键更新的对象是我们打的 fpk，\n"
    "        // 上游源码拿不到。顺带绕开 raw.githubusercontent.com：国内常不可达，上游\n"
    "        // 每镜像只等 5s，全超时会抛 \"The operation was aborted.\"，后台就显示「检查失败」。\n"
    "        const isFnosPkg = isFnosDeploy()\n"
    "        const releaseRepo = process.env.FNPOS_UPDATE_REPO || 'hleiz1/iptv-fpk'\n"
    "        let latestVersion\n"
    "        let hasUpdate\n"
    "        const runUpstreamCheck = async () => checkForUpdate(currentVersion, {\n"
    "          rawUrl: 'https://raw.githubusercontent.com/akiralereal/iptv/main/package.json',\n"
    "          mirrors: GITHUB_RAW_MIRRORS,\n"
    "          fetchImpl: fetch,\n"
    "          // 单个镜像失败属正常回退（会自动尝试下一个），用黄色警告；全部失败才在下方标红\n"
    "          onMirrorError: (url, e) => printYellow(`镜像 ${url} 失败，尝试下一个: ${e.message}`),\n"
    "          onStaleMirror: (url, version) => printYellow(`镜像 ${url} 返回旧版本 ${version}（缓存未过期），尝试下一个`),\n"
    "        })\n"
    "\n"
    "        if (isFnosPkg) {\n"
    "          const own = await fetchOwnLatestVersion(releaseRepo)\n"
    "          if (own.ok) {\n"
    "            latestVersion = own.version\n"
    "            hasUpdate = compareVersions(own.version, currentVersion) > 0\n"
    "            printBlue(`[fnOS] 本仓库最新 fpk: ${own.version}（当前 ${currentVersion}）`)\n"
    "          } else {\n"
    "            // 本仓库 Release 查不到时才回退上游（可能同样失败，但多一条路）\n"
    "            printYellow(`[fnOS] 查询本仓库 Release 失败: ${own.error}，回退上游版本检查`)\n"
    "            const up = await runUpstreamCheck()\n"
    "            latestVersion = up.latestVersion\n"
    "            hasUpdate = up.hasUpdate\n"
    "          }\n"
    "        } else {\n"
    "          const up = await runUpstreamCheck()\n"
    "          latestVersion = up.latestVersion\n"
    "          hasUpdate = up.hasUpdate\n"
    "        }",
)

# ---------- app.js: 5. check-update 告知部署类型 ----------
patch(
    "app.js: /api/check-update 返回 deployType/releaseRepo",
    "app.js",
    "        res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' })\n"
    "        res.end(JSON.stringify({ success: true, currentVersion, latestVersion, hasUpdate }))\n"
    "        printGreen(`当前版本: ${currentVersion}, 最新版本: ${latestVersion}${hasUpdate ? ' (有更新)' : ' (已是最新)'}`)",
    "        // fnOS 原生 fpk 特有：告知前端走一键更新（而非 docker 命令）\n"
    "        res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' })\n"
    "        res.end(JSON.stringify({ success: true, currentVersion, latestVersion, hasUpdate, deployType: isFnosPkg ? 'fnos' : 'other', releaseRepo }))\n"
    "        printGreen(`当前版本: ${currentVersion}, 最新版本: ${latestVersion}${hasUpdate ? ' (有更新)' : ' (已是最新)'}${isFnosPkg ? ' [fnOS fpk]' : ''}`)",
)

# ---------- app.js: 6. 新增 /api/apply-update 路由 ----------
patch(
    "app.js: 新增 /api/apply-update 一键更新路由",
    "app.js",
    '        printRed(`检查更新失败: ${error.message}`)\n'
    "      }\n"
    "      return\n"
    "    }\n"
    "\n"
    "    if (routePath === '/api/my-playlist-config' && method === 'POST') {",
    '        printRed(`检查更新失败: ${error.message}`)\n'
    "      }\n"
    "      return\n"
    "    }\n"
    "\n"
    "    // fnOS 一键自更新：下载 GitHub Release 里的新版 .fpk 并触发后台重装\n"
    "    if (routePath === '/api/apply-update' && method === 'POST') {\n"
    "      if (!isFnosDeploy()) {\n"
    "        res.writeHead(400, { 'Content-Type': 'application/json;charset=UTF-8' });\n"
    "        res.end(JSON.stringify({ success: false, message: '当前部署不是飞牛 fpk，不支持应用内更新' }));\n"
    "        return\n"
    "      }\n"
    "      try {\n"
    "        let targetVersion = ''\n"
    "        try {\n"
    "          const body = await readBody(req)\n"
    "          if (body) targetVersion = (JSON.parse(body).version || '').trim()\n"
    "        } catch { /* 空 body OK，取最新 */ }\n"
    "        const result = await applyFnosUpdate(targetVersion)\n"
    "        res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' });\n"
    "        res.end(JSON.stringify(result));\n"
    "      } catch (error) {\n"
    '        printRed(`一键更新失败: ${error.message}`)\n'
    "        res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' });\n"
    "        res.end(JSON.stringify({ success: false, message: error.message }));\n"
    "      }\n"
    "      return\n"
    "    }\n"
    "\n"
    "    if (routePath === '/api/my-playlist-config' && method === 'POST') {",
)

# ---------- admin.html: 1. API_PREFIX 修正 ----------
patch(
    "admin.html: API_PREFIX 兼容 /index.cgi 根路径",
    "web/admin.html",
    "        // 管理页位于 /<adminPath> 或 /<pass>/<adminPath>，API 前缀 = 去掉 URL 最后一段（管理页路径段）。\n"
    "        // 这样无论管理页改成什么名字都成立：/admin→''，/secret→''，/密码/secret→'/密码'。\n"
    "        const API_PREFIX = window.location.pathname.replace(/\\/[^/]+$/, '');",
    "        // API 前缀：兼容飞牛子路径 /cgi/ThirdParty/<app>/index.cgi/、自定义后台路径、密码前缀。\n"
    "        // 关键修正：桌面入口直接打开根路径时 pathname 以 /index.cgi 结尾，原 replace 会把它剥掉，\n"
    "        // 导致后续所有 /api/* 请求 404/Failed to fetch。\n"
    "        const API_PREFIX = (() => {\n"
    "            let p = window.location.pathname;\n"
    "            p = p.replace(/\\/+$/, '');\n"
    "            if (p.endsWith('/index.cgi')) return p;\n"
    "            return p.replace(/\\/[^/]+$/, '');\n"
    "        })();",
)

# ---------- admin.html: 1b. inlinePlayerBaseUrl 去尾斜杠（避免根路径拼出 //<pid> 双斜杠） ----------
patch(
    "admin.html: inlinePlayerBaseUrl 去尾斜杠（根路径播放 200 文本「当前节目异常」）",
    "web/admin.html",
    "        function inlinePlayerBaseUrl() {\n"
    "            return window.location.origin + window.location.pathname.replace(/\\/[^/]+$/, '');\n"
    "        }",
    "        function inlinePlayerBaseUrl() {\n"
    "            // fnOS 补丁：后台开在根路径（/ 或 /cgi/ThirdParty/<app>/index.cgi/）时 pathname 结尾有 /，\n"
    "            // 原公式会把尾斜杠保留下来，拼 `${replace}/<id>` 变成 `//<id>` 双斜杠 → 服务端匹配不到\n"
    "            // 正常路由、回 200 文本「当前节目异常,您可以尝试观看其他精彩节目」→ 页面就显示播放失败。\n"
    "            // 所有调用点（`${replace}/...`、`${inlinePlayerBaseUrl()}/player`）本来都自带 /，\n"
    "            // 这里统一去掉尾斜杠即可。\n"
    "            return (window.location.origin + window.location.pathname.replace(/\\/[^/]+$/, '')).replace(/\\/+$/, '');\n"
    "        }",
)

# ---------- admin.html: 2. checkUpdate 走 fpk 分支 ----------
patch(
    "admin.html: checkUpdate 区分 fpk/docker 更新方式",
    "web/admin.html",
    "                updateInfo.style.display = 'block';\n"
    "                if (result.hasUpdate) {\n"
    "                    updateInfo.style.color = '#fa8c16';\n"
    "                    updateInfo.innerHTML = `发现新版本 <strong>v${result.latestVersion}</strong>！请在宿主机执行 <code style=\"background:var(--ui-surface-soft);padding:2px 6px;border-radius:3px;\">docker compose pull && docker compose up -d</code> 更新`;\n"
    "                } else {",
    "                updateInfo.style.display = 'block';\n"
    "                if (result.hasUpdate) {\n"
    "                    updateInfo.style.color = '#fa8c16';\n"
    "                    if (result.deployType === 'fnos') {\n"
    "                        // 飞牛 fpk：从配置的 GitHub Release 下载新版安装包并自动重装\n"
    "                        const relUrl = `https://github.com/${result.releaseRepo || 'hleiz1/iptv-fpk'}/releases/latest`;\n"
    "                        updateInfo.innerHTML = `发现新版本 <strong>v${result.latestVersion}</strong>！` +\n"
    "                            `<div style=\"margin-top:8px;display:flex;gap:8px;align-items:center;flex-wrap:wrap;\">` +\n"
    "                            `<button class=\"btn btn-sm btn-primary\" onclick=\"applyUpdate('${result.latestVersion}')\" id=\"applyUpdateBtn\">⬆️ 一键更新</button>` +\n"
    "                            `<a href=\"${relUrl}\" target=\"_blank\" rel=\"noopener\" style=\"font-size:12px;\">查看 Release</a>` +\n"
    "                            `</div>` +\n"
    "                            `<div style=\"margin-top:6px;font-size:12px;color:var(--ui-text-muted,#888);\">更新期间服务会中断约 10-30 秒后自动恢复，配置与频道不会丢失。请先在 Release 页面上传对应版本的 .fpk 安装包。</div>`;\n"
    "                    } else {\n"
    "                        updateInfo.innerHTML = `发现新版本 <strong>v${result.latestVersion}</strong>！请在宿主机执行 <code style=\"background:var(--ui-surface-soft);padding:2px 6px;border-radius:3px;\">docker compose pull && docker compose up -d</code> 更新`;\n"
    "                    }\n"
    "                } else {",
)

# ---------- admin.html: 3. 新增 applyUpdate 函数 ----------
patch(
    "admin.html: 新增 applyUpdate 一键更新前端逻辑",
    "web/admin.html",
    "            } finally {\n"
    "                updateBtn.disabled = false;\n"
    "                updateBtn.textContent = '检查更新';\n"
    "            }\n"
    "        }\n"
    "\n"
    "        // 重启服务",
    "            } finally {\n"
    "                updateBtn.disabled = false;\n"
    "                updateBtn.textContent = '检查更新';\n"
    "            }\n"
    "        }\n"
    "\n"
    "        // 飞牛 fpk 一键自更新：触发后端下载 + appcenter-cli 重装\n"
    "        async function applyUpdate(version) {\n"
    "            const btn = document.getElementById('applyUpdateBtn');\n"
    "            const info = document.getElementById('updateInfo');\n"
    "            if (btn) { btn.disabled = true; btn.textContent = '正在更新...'; }\n"
    "            if (info) {\n"
    "                info.style.color = '#fa8c16';\n"
    "                info.innerHTML = '⬇️ 正在下载新版安装包并安装，服务将在片刻后中断并自动恢复。请勿关闭页面…';\n"
    "            }\n"
    "            try {\n"
    "                const resp = await fetch(API_PREFIX + '/api/apply-update', {\n"
    "                    method: 'POST',\n"
    "                    headers: { 'Content-Type': 'application/json' },\n"
    "                    body: JSON.stringify({ version: version || '' })\n"
    "                });\n"
    "                const result = await resp.json();\n"
    "                if (!result.success) {\n"
    "                    if (info) { info.style.color = '#ff4d4f'; info.textContent = '更新失败: ' + result.message; }\n"
    "                    if (btn) { btn.disabled = false; btn.textContent = '⬆️ 重试一键更新'; }\n"
    "                    return;\n"
    "                }\n"
    "                if (info) {\n"
    "                    info.style.color = '#52c41a';\n"
    "                    info.innerHTML = `✅ ${result.message}<br><span style=\"font-size:12px;\">安装包: ${result.downloaded || ''} ${result.version || ''}</span>`;\n"
    "                }\n"
    "                // 轮询等待服务恢复，恢复后跳回后台\n"
    "                (async () => {\n"
    "                    const deadline = Date.now() + 90000;\n"
    "                    while (Date.now() < deadline) {\n"
    "                        try {\n"
    "                            const r = await fetch(API_PREFIX + '/api/system-config', { cache: 'no-store' });\n"
    "                            if (r.status !== 502 && r.status !== 503 && r.status !== 504) {\n"
    "                                setTimeout(() => { location.href = API_PREFIX + '/admin'; }, 1500);\n"
    "                                return;\n"
    "                            }\n"
    "                        } catch (e) { /* 服务还没起来，继续等 */ }\n"
    "                        await new Promise(r => setTimeout(r, 2000));\n"
    "                    }\n"
    "                    if (info) {\n"
    "                        info.style.color = '#ff4d4f';\n"
    "                        info.innerHTML += '<br><span style=\"font-size:12px;\">等待服务恢复超时，请到飞牛应用中心确认应用状态。</span>';\n"
    "                    }\n"
    "                })();\n"
    "            } catch (error) {\n"
    "                if (info) { info.style.color = '#ff4d4f'; info.textContent = '更新请求失败: ' + error.message; }\n"
    "                if (btn) { btn.disabled = false; btn.textContent = '⬆️ 重试一键更新'; }\n"
    "            }\n"
    "        }\n"
    "\n"
    "        // 重启服务",
)

# ---------- systemConfigAPI.js: entry/apiPrefix 带 fpk 前缀 ----------
patch(
    "systemConfigAPI.js: entry/apiPrefix 带 FNPOS_BASE 前缀",
    "utils/systemConfigAPI.js",
    "      entry: '/' + [pass, adminPath].filter(Boolean).join('/'),\n"
    "      apiPrefix: pass ? '/' + pass : ''",
    "      entry: (process.env.FNPOS_BASE ? process.env.FNPOS_BASE.replace(/\\/+$/, '') : '') + '/' + [pass, adminPath].filter(Boolean).join('/'),\n"
    "      apiPrefix: (process.env.FNPOS_BASE ? process.env.FNPOS_BASE.replace(/\\/+$/, '') : '') + (pass ? '/' + pass : '')",
)

# ---------- utils/browserLauncher.js: headless:true → 'shell'（配合 chrome-headless-shell） ----------
patch(
    "browserLauncher.js: headless:true 改用 puppeteer 'shell' 模式（配合 chrome-headless-shell）",
    "utils/browserLauncher.js",
    # v5.34 起上游把这段的 args 从 BASE_ARGS 改名成 baseArgs（allowGpu 时先 filter 掉 --disable-gpu）：
    #   const baseArgs = allowGpu ? BASE_ARGS.filter(...) : BASE_ARGS
    "      const browser = await launchImpl({\n"
    "        ...launchOptions,\n"
    "        headless,\n"
    "        args: [...baseArgs, ...platformArgs(exists), ...extraArgs],\n",
    "      const browser = await launchImpl({\n"
    "        ...launchOptions,\n"
    "        // fnOS 补丁：打包的是 chrome-headless-shell（无头抓取专用，比完整 chrome 小 ~56MB zip）。\n"
    "        // puppeteer 只有 headless:'shell' 才按无头专用二进制的方式启动；原来的 headless:true\n"
    "        // 是「新无头」，需要完整 Chrome。headless:false（可见浏览器——NAS 无显示本来就不可用）保持原值。\n"
    "        headless: headless === true ? 'shell' : headless,\n"
    "        args: [...baseArgs, ...platformArgs(exists), ...extraArgs],\n",
)

# ---------- admin.html: 订阅地址可手工修改（localStorage 记忆） ----------
patch(
    'admin.html: 订阅地址可手工修改（localStorage 记忆）',
    "web/admin.html",
    r'''            const q = profileQuery();
            const playlistPath = '/interface.m3u';
            const m3u = base + playlistPath + q;
            const m3uCompat = m3u + (q ? '&relay=1' : '?relay=1');   // 兼容版：清单直出，给不跟随 302 的播放器（issue #98）
            const m3uProxy = m3u + (q ? '&relay=2' : '?relay=2');    // 全代理版：清单 + 分片都经服务器，给兼容版仍播不了的播放器（issue #98）
            const epg = base + '/playback.xml';
''',
    r'''            const q = profileQuery();
            const playlistPath = '/interface.m3u';
            // fnOS 补丁：订阅地址可手工更改（仅本浏览器 localStorage 记住；留空 / 点「恢复默认」= 用自动生成的地址）。
            // 改后 普通版 / 兼容版 / 全代理版 都按改后的地址派生（relay 参数自动接在 ? 或 & 后面）。
            let subOverride = '';
            try { subOverride = localStorage.getItem('iptv_subscribe_override') || ''; } catch (e) {}
            const m3uDefault = base + playlistPath + q;
            const m3u = subOverride || m3uDefault;
            const addRelay = (u, n) => u + ((u.includes('?') ? '&' : '?') + 'relay=' + n);
            const m3uCompat = addRelay(m3u, 1);   // 兼容版：清单直出，给不跟随 302 的播放器（issue #98）
            const m3uProxy = addRelay(m3u, 2);    // 全代理版：清单 + 分片都经服务器，给兼容版仍播不了的播放器（issue #98）
            const epg = base + '/playback.xml';
''',
)

# ---------- admin.html: 订阅地址栏加「✎ 改 / 恢复默认」按钮 ----------
patch(
    'admin.html: 订阅地址栏加「✎ 改 / 恢复默认」按钮',
    "web/admin.html",
    r'''                + `<button class="sb-copy sb-copy-muted" onclick="copyToClipboard('${m3uProxy.replace(/'/g, "\\'")}', '全代理版订阅地址')" title="播放清单和媒体都由服务器转发，会占用服务器带宽。">全代理版</button>`
''',
    r'''                + `<button class="sb-copy sb-copy-muted" onclick="copyToClipboard('${m3uProxy.replace(/'/g, "\\'")}', '全代理版订阅地址')" title="播放清单和媒体都由服务器转发，会占用服务器带宽。">全代理版</button>`
                + `<button class="sb-copy sb-copy-muted" onclick="editSubscribeAddress()" title="手工修改订阅地址（仅本浏览器记住；留空 = 恢复默认）">✎ 改</button>`
                + (subOverride ? `<button class="sb-copy sb-copy-muted" onclick="resetSubscribeAddress()" title="恢复默认的订阅地址">恢复默认</button>` : '')
''',
)

# ---------- admin.html: 定义 editSubscribeAddress / resetSubscribeAddress ----------
patch(
    'admin.html: 定义 editSubscribeAddress / resetSubscribeAddress',
    "web/admin.html",
    r'''            bar.innerHTML = html;
        }

        // 三栏高度跟着顶部实际高度走：量出三栏上方（顶栏、标题卡、间距）和下方（面板内边距、
''',
    r'''            bar.innerHTML = html;
        }
        // fnOS 补丁：手工修改订阅地址（仅本浏览器 localStorage 记住；空 = 恢复默认）
        function editSubscribeAddress() {
            let cur = '';
            try { cur = localStorage.getItem('iptv_subscribe_override') || ''; } catch (e) {}
            if (!cur) cur = window.location.origin + API_PREFIX + '/interface.m3u' + profileQuery();
            const next = window.prompt('手工修改订阅地址（留空 = 恢复默认）', cur);
            if (next === null) return;
            try {
                const v = next.trim();
                if (v) localStorage.setItem('iptv_subscribe_override', v);
                else localStorage.removeItem('iptv_subscribe_override');
            } catch (e) {}
            renderSubscribeBar();
            showStatus(next.trim() ? '订阅地址已改成手工值（仅本浏览器记住）' : '订阅地址已恢复默认', 'success');
        }
        function resetSubscribeAddress() {
            try { localStorage.removeItem('iptv_subscribe_override'); } catch (e) {}
            renderSubscribeBar();
            showStatus('订阅地址已恢复默认', 'success');
        }

        // 三栏高度跟着顶部实际高度走：量出三栏上方（顶栏、标题卡、间距）和下方（面板内边距、
''',
)

# ---------- admin.html: 裸 MPEG-TS(.ts) 用 mpegts.js 播放（电信 itv） ----------
patch(
    'admin.html: 裸 MPEG-TS(.ts) 用 mpegts.js 播放（电信 itv，带起播超时+自动重试）',
    "web/admin.html",
    r'''                if (/\.flv(?:[?#]|$)/i.test(url)) {
                    await loadScriptOnce('player-assets/mpegts.js', () => window.mpegts);
                    if (session !== inlinePlayerSession) return;
                    if (!mpegts.getFeatureList().mseLivePlayback) throw new Error('当前浏览器不支持 FLV 直播，请复制地址用播放器打开');
                    const engine = mpegts.createPlayer({ type: 'flv', isLive: true, url }, { enableWorker: false, lazyLoad: false });
                    engine.on(mpegts.Events.ERROR, (type, detail) => session === inlinePlayerSession && inlinePlayerStatus(`播放失败：${detail || type}，可尝试「新窗口打开」，或复制地址用播放器打开`, true));
                    engine.attachMediaElement(video);
                    engine.load();
                    inlinePlayerCleanup = () => { engine.pause(); engine.unload(); engine.detachMediaElement(); engine.destroy(); };
''',
    r'''                // fnOS 补丁：裸 MPEG-TS 也用 mpegts.js 播 —— 电信 itv 的 /itv/rtp/*.ts（udpxy 组播转 HTTP）
                // 是原始 TS 流，不是 HLS/FLV，之前只认 .flv → 落到 <video src> 直接失败。
                // mpegts.js 的 createPlayer 支持 type:'mpegts'（MSEPlayer 允许 mpegts/m2ts/flv）。
                // 组播/udpxy 起流慢、上游偶发断流时，再加「起播超时 + 自动重试」，
                // 免得播放窗一直停在「正在连接媒体…」不动。
                const isFlvUrl = /\.flv(?:[?#]|$)/i.test(url);
                const isTsUrl = !isFlvUrl && /\.ts(?:[?#]|$)/i.test(url);
                if (isFlvUrl || isTsUrl) {
                    await loadScriptOnce('player-assets/mpegts.js', () => window.mpegts);
                    if (session !== inlinePlayerSession) return;
                    if (!mpegts.getFeatureList().mseLivePlayback) throw new Error('当前浏览器不支持直播播放（MSE），请复制地址用播放器打开');
                    const LIVE_MAX_TRIES = 3;      // 首次 + 最多重试 2 次
                    const LIVE_CONNECT_MS = 7000;  // 7 秒还没解析出媒体信息就按起播失败处理
                    let liveEngine = null;
                    let liveTries = 0;
                    let liveStartTimer = 0;
                    let liveRetryTimer = 0;
                    const dropLiveEngine = () => {
                        clearTimeout(liveStartTimer);
                        clearTimeout(liveRetryTimer);
                        const old = liveEngine;
                        liveEngine = null;
                        if (!old) return;
                        try { old.off(mpegts.Events.ERROR, onLiveError); old.off(mpegts.Events.MEDIA_INFO, onLiveInfo); old.off(mpegts.Events.LOADING_COMPLETE, onLiveDone); } catch (e) {}
                        try { old.pause(); old.unload(); old.detachMediaElement(); old.destroy(); } catch (e) {}
                    };
                    const onLiveInfo = () => {
                        if (session !== inlinePlayerSession || !liveEngine) return;
                        clearTimeout(liveStartTimer);
                        inlinePlayerStatus('');
                        video.play().catch(() => {});
                    };
                    const onLiveDone = () => { if (session === inlinePlayerSession && liveEngine) retryLive('流中断'); };
                    const onLiveError = (type, detail) => { if (session === inlinePlayerSession && liveEngine) retryLive(detail || type); };
                    const retryLive = (why) => {
                        if (session !== inlinePlayerSession) return;
                        dropLiveEngine();
                        if (liveTries >= LIVE_MAX_TRIES) {
                            inlinePlayerStatus(`播放失败：${why || '无数据'}（已重试 ${LIVE_MAX_TRIES - 1} 次）。可点上方换个源，或「新窗口打开」用播放器打开`, true);
                            return;
                        }
                        inlinePlayerStatus(`连接中（${why || '等待数据'}），正在重试 ${liveTries}/${LIVE_MAX_TRIES - 1}…`);
                        liveRetryTimer = setTimeout(startLiveEngine, 800);
                    };
                    const startLiveEngine = () => {
                        if (session !== inlinePlayerSession) return;
                        dropLiveEngine();
                        liveTries++;
                        const engine = mpegts.createPlayer({ type: isFlvUrl ? 'flv' : 'mpegts', isLive: true, url }, { enableWorker: false, lazyLoad: false, autoCleanupSourceBuffer: true });
                        liveEngine = engine;
                        engine.on(mpegts.Events.ERROR, onLiveError);
                        engine.on(mpegts.Events.MEDIA_INFO, onLiveInfo);
                        engine.on(mpegts.Events.LOADING_COMPLETE, onLiveDone);
                        engine.attachMediaElement(video);
                        engine.load();
                        clearTimeout(liveStartTimer);
                        liveStartTimer = setTimeout(() => {
                            if (session === inlinePlayerSession && engine === liveEngine) retryLive('连接超时');
                        }, LIVE_CONNECT_MS);
                    };
                    startLiveEngine();
                    inlinePlayerCleanup = () => { dropLiveEngine(); };
''',
)

# ---------- admin.html: 播放弹窗加多源切换容器 #inlinePlayerSources ----------
patch(
    'admin.html: 播放弹窗加多源切换容器 #inlinePlayerSources',
    "web/admin.html",
    r'''        <div class="inline-player-top">
            <strong id="inlinePlayerTitle"></strong>
            <div class="inline-player-tools">
                <button class="btn btn-sm" onclick="openInlinePlayerPage()">新窗口打开</button>
                <button class="btn btn-sm" onclick="closeInlinePlayer()">关闭</button>
            </div>
        </div>
        <div class="inline-player-frame">
''',
    r'''        <div class="inline-player-top">
            <strong id="inlinePlayerTitle"></strong>
            <div class="inline-player-tools">
                <button class="btn btn-sm" onclick="openInlinePlayerPage()">新窗口打开</button>
                <button class="btn btn-sm" onclick="closeInlinePlayer()">关闭</button>
            </div>
        </div>
        <!-- fnOS 补丁：同名多源切换条（由 renderInlineSources 渲染，仅 ≥2 条同名线路时显示） -->
        <div id="inlinePlayerSources" style="display:none;gap:6px;flex-wrap:wrap;align-items:center;padding:6px 2px 0;"></div>
        <div class="inline-player-frame">
''',
)

# ---------- admin.html: 播放窗同名多源切换逻辑 ----------
patch(
    'admin.html: 播放窗同名多源切换逻辑',
    "web/admin.html",
    r'''        async function playInline(rawUrl, name, logo = '') {
            if (!rawUrl) { showStatus('该频道没有播放地址', 'error'); return; }
            const url = browserPlaybackUrl(rawUrl.replace(/\$\{replace\}/g, inlinePlayerBaseUrl()));
''',
    r'''        // fnOS 补丁：播放窗内同名多源切换 —— 弹窗里列出同名的其他线路（同一台的多条源），点一下直接换源重播
        let inlineSourceLines = [];
        function renderInlineSources(name, rawUrl) {
            const box = document.getElementById('inlinePlayerSources');
            if (!box) return;
            let lines = [];
            try {
                if (typeof collectChannelLines === 'function' && typeof sameNameKey === 'function') {
                    const nk = sameNameKey(name);
                    lines = collectChannelLines().filter(l => !l.hidden && l.channel && l.channel.url && sameNameKey(l.name) === nk);
                }
            } catch (e) { lines = []; }
            inlineSourceLines = lines;
            if (lines.length < 2) { box.style.display = 'none'; box.innerHTML = ''; return; }
            const resolveUrl = u => { try { return new URL(String(u).replace(/\$\{replace\}/g, inlinePlayerBaseUrl()), location.href).href; } catch (e) { return String(u); } };
            const cur = resolveUrl(rawUrl);
            box.style.display = 'flex';
            box.innerHTML = lines.map((l, i) => {
                let label = '源';
                try { if (typeof sourceNamesFor === 'function') { const s = sourceNamesFor(l.channel); if (s && s.length) label = s.join('+'); } } catch (e) {}
                let host = '';
                try { if (typeof lineHostLabel === 'function') host = lineHostLabel(l.channel.url) || ''; } catch (e) {}
                const isCur = resolveUrl(l.channel.url) === cur;
                return `<button type="button" class="btn btn-sm" onclick="playInlineSource(${i})" title="${escapeHtml(String(l.channel.url))}"${isCur ? ' style="border-color:#1890ff;color:#1890ff;font-weight:600;"' : ''}>${isCur ? '● ' : ''}${i + 1}. ${escapeHtml(label)}${host ? ' · ' + escapeHtml(host) : ''}</button>`;
            }).join('');
        }
        function playInlineSource(i) {
            const l = inlineSourceLines[i];
            if (l) playInline(l.channel.url, l.name, l.channel.logo || '');
        }
        async function playInline(rawUrl, name, logo = '') {
            if (!rawUrl) { showStatus('该频道没有播放地址', 'error'); return; }
            const url = browserPlaybackUrl(rawUrl.replace(/\$\{replace\}/g, inlinePlayerBaseUrl()));
            try { renderInlineSources(name, rawUrl); } catch (e) {}
''',
)


# ---------- app.js: 7. 版本更新通知（Server酱）定时检查 ----------
patch(
    "app.js: 新版本自动检查 + Server酱 通知的定时任务",
    "app.js",
    "  setInterval(() => cleanCoreDumps(), 60 * 60 * 1000)\n",
    "  setInterval(() => cleanCoreDumps(), 60 * 60 * 1000)\n"
    "\n"
    "  // fnOS 补丁：新版本自动检查（启动 45 秒后跑一次，之后每 30 分钟）——\n"
    "  // 发现「上游发了新版但我们的包没跟上」或「新 fpk 已发布」且开启了 Server酱 通知才推送\n"
    "  const runVersionNotifyCheck = () => { checkVersionNotify(true).catch(e => printYellow(`[版本通知] 检查异常: ${e.message}`)) }\n"
    "  setTimeout(runVersionNotifyCheck, 45 * 1000)\n"
    "  setInterval(runVersionNotifyCheck, 30 * 60 * 1000)\n",
)

# ---------- app.js: 8. /api/update-notify 路由（上游版本 / Server酱 配置 / 测试 / 立即检查） ----------
UPDATE_NOTIFY_ROUTES = r"""    // fnOS 补丁：上游版本 + 新版本 Server酱 通知（「关于我们」页）
    if (routePath === '/api/update-notify' && method === 'GET') {
      res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' })
      res.end(JSON.stringify(updateNotifyStatePayload(readUpdateNotifyConf())))
      return
    }

    if (routePath === '/api/update-notify' && method === 'POST') {
      try {
        const data = JSON.parse((await readBody(req)) || '{}')
        const conf = readUpdateNotifyConf()
        if (data.enabled !== undefined) conf.enabled = !!data.enabled
        if (typeof data.sendKey === 'string' && data.sendKey.trim()) conf.sendKey = data.sendKey.trim()
        if (data.clearKey) conf.sendKey = ''
        writeUpdateNotifyConf(conf)
        res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' })
        res.end(JSON.stringify(updateNotifyStatePayload(conf)))
        printGreen(`版本更新通知已保存：${conf.enabled ? '已开启' : '已关闭'}${conf.sendKey ? '（已填 SendKey）' : '（未填 SendKey）'}`)
      } catch (error) {
        res.writeHead(400, { 'Content-Type': 'application/json;charset=UTF-8' })
        res.end(JSON.stringify({ success: false, message: error.message }))
      }
      return
    }

    if (routePath === '/api/update-notify/test' && method === 'POST') {
      try {
        const data = JSON.parse((await readBody(req)) || '{}')
        const conf = readUpdateNotifyConf()
        const key = typeof data.sendKey === 'string' && data.sendKey.trim() ? data.sendKey.trim() : conf.sendKey
        const requireVN = createRequire(import.meta.url)
        const cur = String(requireVN('./package.json').version || '')
        const result = await serverChanSend(key, '【iPTV】Server酱通知测试',
          `收到这条说明「关于我们 → 版本更新通知」配置正确。\n\n当前版本: v${cur}\n上游最新: ${conf.lastUpstream ? 'v' + conf.lastUpstream : '（还没检查过）'}\n本仓库最新 fpk: ${conf.lastRelease ? 'v' + conf.lastRelease : '（还没检查过）'}`)
        if (key && key === conf.sendKey) {
          conf.lastSend = { at: Date.now(), ok: !!result.ok, message: result.message, title: 'Server酱通知测试' }
          writeUpdateNotifyConf(conf)
        }
        res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' })
        res.end(JSON.stringify({ success: !!result.ok, message: result.message }))
      } catch (error) {
        res.writeHead(400, { 'Content-Type': 'application/json;charset=UTF-8' })
        res.end(JSON.stringify({ success: false, message: error.message }))
      }
      return
    }

    if (routePath === '/api/update-notify/check' && method === 'POST') {
      const vnResult = await checkVersionNotify(true)
      res.writeHead(200, { 'Content-Type': 'application/json;charset=UTF-8' })
      res.end(JSON.stringify(vnResult.ok
        ? { ...updateNotifyStatePayload(readUpdateNotifyConf()), success: true, notices: vnResult.notices || 0, message: vnResult.message || '' }
        : { success: false, message: vnResult.message || '检查失败' }))
      return
    }

"""

patch(
    "app.js: 新增 /api/update-notify 系列路由（上游版本 + Server酱 通知配置）",
    "app.js",
    "    if (routePath === '/api/my-playlist-config' && method === 'POST') {\n",
    UPDATE_NOTIFY_ROUTES + "    if (routePath === '/api/my-playlist-config' && method === 'POST') {\n",
)

# ---------- admin.html: 版本通知卡片 + 上游版本标记样式 ----------
patch(
    "admin.html: 关于我们页加版本通知卡片样式与上游版本样式",
    "web/admin.html",
    "        .about-community-card { grid-column: 1 / -1; }\n",
    r"""        /* fnOS 补丁：版本通知卡片 + 上游版本标记 */
        .about-notify-card { grid-column: 1 / -1; }
        .about-notify-body { padding-left: 46px; }
        .about-panel #upstreamVersionText { color: var(--ui-muted); font-size: 13px; font-variant-numeric: tabular-nums; white-space: nowrap; }
        .about-community-card { grid-column: 1 / -1; }
""",
)

# ---------- admin.html: 版本号旁显示上游最新版本 ----------
patch(
    "admin.html: 关于我们页版本号旁显示上游最新版本",
    "web/admin.html",
    "                                <button class=\"btn btn-sm\" onclick=\"checkUpdate()\" id=\"checkUpdateBtn\">检查更新</button>\n"
    "                            </div>\n",
    "                                <button class=\"btn btn-sm\" onclick=\"checkUpdate()\" id=\"checkUpdateBtn\">检查更新</button>\n"
    "                                <span id=\"upstreamVersionText\" class=\"about-upstream-version\" title=\"上游 akiralereal/iptv 最新版本（GitHub tag）\">上游 —</span>\n"
    "                            </div>\n",
)

# ---------- admin.html: 版本更新通知（Server酱）卡片 ----------
patch(
    "admin.html: 关于我们页加「版本更新通知（Server酱）」卡片",
    "web/admin.html",
    "                        <div class=\"about-community-card\">\n",
    r"""                        <!-- fnOS 补丁：版本更新通知（Server酱） -->
                        <div class="about-notify-card">
                            <div class="about-card-heading">
                                <span class="about-card-icon" aria-hidden="true">
                                    <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" focusable="false">
                                        <path d="M18 8a6 6 0 1 0-12 0c0 7-3 8-3 8h18s-3-1-3-8" />
                                        <path d="M13.7 20a2 2 0 0 1-3.4 0" />
                                    </svg>
                                </span>
                                <strong>版本更新通知（Server酱）</strong>
                            </div>
                            <div class="about-notify-body">
                                <div class="system-config-hint" style="margin:0 0 10px;">
                                    填上 <a href="https://sct.ftqq.com/" target="_blank" rel="noopener noreferrer">Server酱</a> 的 SendKey（Turbo 的 <code>SCT…</code>、Server酱 Max 的 <code>scx-…</code>、原 Server酱³ 的 <code>sctp…</code>、旧版 sckey 都支持，按前缀自动识别）并勾选开启后，后台每 30 分钟对比一次「上游 iptv 最新版本」和「本仓库最新 fpk」，这两种情况会推一条消息到你的微信/App（同一版本只推一次）：
                                    ① 上游发了新版、但我们的包还没跟上（多半是 GitHub Actions 构建失败）；② 新 fpk 已发布、可以一键更新。
                                </div>
                                <div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center;">
                                    <input id="scSendKey" type="password" autocomplete="off" placeholder="Server酱 SendKey（SCT / scx- / sctp 开头）" style="flex:1;min-width:230px;padding:7px 10px;border:1px solid var(--ui-line);border-radius:6px;background:var(--ui-surface);color:var(--ui-text);font-size:13px;" />
                                    <label style="display:inline-flex;gap:6px;align-items:center;font-size:13px;color:var(--ui-text);cursor:pointer;white-space:nowrap;" title="勾选后才会自动推送">
                                        <input type="checkbox" id="scEnabled" onchange="saveUpdateNotify()" /> 有新版本时通知
                                    </label>
                                    <button class="btn btn-sm" onclick="saveUpdateNotify()" id="scSaveBtn">保存</button>
                                    <button class="btn btn-sm" onclick="testUpdateNotify()" id="scTestBtn">发测试</button>
                                </div>
                                <div id="scStatus" class="system-config-hint" style="margin:8px 0 0;"></div>
                            </div>
                        </div>
                        <div class="about-community-card">
""",
)

# ---------- admin.html: 版本通知前端逻辑 + 进入关于页时加载 ----------
patch(
    "admin.html: 版本通知前端逻辑（读取/保存/测试 Server酱 配置）",
    "web/admin.html",
    "        // 检查更新\n"
    "        async function checkUpdate() {\n",
    r"""        // ===== fnOS 补丁：上游版本 + 版本更新通知（Server酱）=====
        async function loadUpdateNotify() {
            try {
                const res = await fetch(API_PREFIX + '/api/update-notify', { cache: 'no-store' });
                const d = await res.json();
                if (!d || !d.success) return;
                renderUpdateNotify(d);
                // 缓存超过 10 分钟就顺手刷新一次（顺带把「上游版本」更新到最新）
                if (!d.lastCheckAt || Date.now() - d.lastCheckAt > 10 * 60 * 1000) refreshUpdateNotify(true);
            } catch (e) { /* 拿不到就保持原样 */ }
        }
        async function refreshUpdateNotify(quiet) {
            try {
                const res = await fetch(API_PREFIX + '/api/update-notify/check', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
                const d = await res.json();
                if (d && d.success) renderUpdateNotify(d);
                else if (!quiet && d && d.message) showStatus('检查失败: ' + d.message, 'error');
            } catch (e) { if (!quiet) showStatus('检查失败: ' + e.message, 'error'); }
        }
        function renderUpdateNotify(d) {
            const keyEl = document.getElementById('scSendKey');
            const enEl = document.getElementById('scEnabled');
            const stEl = document.getElementById('scStatus');
            const upEl = document.getElementById('upstreamVersionText');
            if (upEl) {
                upEl.textContent = d.upstreamVersion ? `上游 v${d.upstreamVersion}` : '上游 —';
                upEl.title = d.upstreamVersion
                    ? `上游 ${d.upstreamRepo || 'akiralereal/iptv'} 最新版本 v${d.upstreamVersion}`
                    : '上游最新版本（还没查到）';
            }
            if (enEl) enEl.checked = !!d.enabled;
            if (keyEl) {
                keyEl.value = '';
                keyEl.placeholder = d.hasKey ? `SendKey 已保存（${d.keyHint}），留空不改` : 'Server酱 SendKey（SCT / scx- / sctp 开头）';
            }
            if (stEl) {
                const parts = [];
                parts.push(d.hasKey ? (d.enabled ? '自动通知已开启' : '已填 SendKey，但未勾选「有新版本时通知」') : '还没填 SendKey');
                if (d.releaseVersion) parts.push(`本仓库最新 fpk v${d.releaseVersion}`);
                if (d.lastCheckAt) parts.push(`上次检查 ${new Date(d.lastCheckAt).toLocaleString()}`);
                if (d.lastSend) parts.push(`上次推送${d.lastSend.ok ? '成功' : '失败：' + (d.lastSend.message || '')}（${new Date(d.lastSend.at).toLocaleString()}）`);
                stEl.textContent = parts.join(' · ');
            }
        }
        async function saveUpdateNotify() {
            const keyEl = document.getElementById('scSendKey');
            const enEl = document.getElementById('scEnabled');
            const stEl = document.getElementById('scStatus');
            const key = keyEl ? keyEl.value.trim() : '';
            const body = { enabled: !!(enEl && enEl.checked) };
            if (key) body.sendKey = key;
            try {
                const res = await fetch(API_PREFIX + '/api/update-notify', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
                const d = await res.json();
                if (!d || !d.success) { if (stEl) stEl.textContent = '保存失败: ' + ((d && d.message) || '未知错误'); return; }
                renderUpdateNotify(d);
                showStatus(d.enabled ? '已开启：有新版本时通过 Server酱 通知' : '已保存：自动通知已关闭', 'success');
            } catch (e) { if (stEl) stEl.textContent = '保存失败: ' + e.message; }
        }
        async function testUpdateNotify() {
            const keyEl = document.getElementById('scSendKey');
            const stEl = document.getElementById('scStatus');
            const btn = document.getElementById('scTestBtn');
            const key = keyEl ? keyEl.value.trim() : '';
            if (btn) { btn.disabled = true; btn.textContent = '发送中...'; }
            try {
                const res = await fetch(API_PREFIX + '/api/update-notify/test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(key ? { sendKey: key } : {}) });
                const d = await res.json();
                if (stEl) stEl.textContent = d && d.success ? '测试消息已发出，请到微信查看' : '发送失败: ' + ((d && d.message) || '未知错误');
                if (d && d.success) showStatus('Server酱 测试消息已发出', 'success');
            } catch (e) { if (stEl) stEl.textContent = '发送失败: ' + e.message; }
            finally { if (btn) { btn.disabled = false; btn.textContent = '发测试'; } }
        }

        // 检查更新
        async function checkUpdate() {
""",
)

patch(
    "admin.html: 进入「关于我们」页时加载上游版本与版本通知配置",
    "web/admin.html",
    "            if (index === 2) {\n"
    "                loadEpgSources();\n"
    "                loadUsers();\n"
    "                loadNotify();\n"
    "                loadAliases();\n"
    "                loadNameSuffixes();\n"
    "                loadGroupRules();\n"
    "            }\n"
    "        }\n",
    "            if (index === 2) {\n"
    "                loadEpgSources();\n"
    "                loadUsers();\n"
    "                loadNotify();\n"
    "                loadAliases();\n"
    "                loadNameSuffixes();\n"
    "                loadGroupRules();\n"
    "            }\n"
    "            // fnOS 补丁：进入「关于我们」时刷新上游版本与版本通知状态\n"
    "            if (index === 3) {\n"
    "                loadUpdateNotify();\n"
    "            }\n"
    "        }\n",
)

patch(
    "admin.html: 点「检查更新」时顺带刷新上游版本/版本通知状态",
    "web/admin.html",
    "                const response = await fetch(API_PREFIX + '/api/check-update');\n",
    "                const response = await fetch(API_PREFIX + '/api/check-update');\n"
    "                // fnOS 补丁：同时刷新上游版本显示与 Server酱 通知状态（后台推送是另一条路，这里只是即时显示）\n"
    "                try { refreshUpdateNotify(true); } catch (e) {}\n",
)


# 补丁已应用后的标记串（用于幂等检测）
ALREADY_MARKERS = [
    ("app.js", "function fnosBasePrefix"),
    ("web/admin.html", "p.endsWith('/index.cgi')"),
    ("utils/systemConfigAPI.js", "FNPOS_BASE"),
    ("utils/browserLauncher.js", "headless === true ? 'shell' : headless"),
    ("web/admin.html", "iptv_subscribe_override"),
    ("web/admin.html", "id=\"inlinePlayerSources\""),
    ("web/admin.html", "type: isFlvUrl ? 'flv' : 'mpegts'"),
    ("app.js", "async function serverChanSend"),
    ("web/admin.html", "id=\"scSendKey\""),
    ("web/admin.html", "function loadUpdateNotify"),
]


def main():
    if len(sys.argv) < 2:
        print("用法: python3 fnos_patch.py <上游源码目录> [--check]", file=sys.stderr)
        return 2
    src = sys.argv[1]
    check_only = "--check" in sys.argv

    if not os.path.isdir(src):
        print(f"[FAIL] 源码目录不存在: {src}", file=sys.stderr)
        return 1

    # 幂等检测：已打过补丁则报错（避免重复插入）
    for rel, marker in ALREADY_MARKERS:
        p = os.path.join(src, rel)
        if not os.path.isfile(p):
            print(f"[FAIL] 缺少文件: {rel}", file=sys.stderr)
            return 1
        with io.open(p, "r", encoding="utf-8", errors="replace") as f:
            if marker in f.read():
                print(f"[FAIL] {rel} 已包含补丁标记 '{marker}'，疑似重复应用补丁。"
                      f"请在干净的上游源码上运行。", file=sys.stderr)
                return 1

    print(f"=== 应用 fnOS 适配补丁（共 {len(PATCHES)} 处）到 {src} ===")
    if check_only:
        print("  [check 模式] 只校验锚点，不写文件")

    # 第一轮：全部校验锚点唯一性（不写盘），任一失败即中止
    plan = []
    for name, rel, old, new in PATCHES:
        p = os.path.join(src, rel)
        if not os.path.isfile(p):
            print(f"[FAIL] {name}", file=sys.stderr)
            print(f"       文件不存在: {rel}", file=sys.stderr)
            return 1
        with io.open(p, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        cnt = content.count(old)
        if cnt != 1:
            print(f"[FAIL] {name}", file=sys.stderr)
            print(f"       锚点在 {rel} 中出现 {cnt} 次（要求恰好 1 次）。", file=sys.stderr)
            print(f"       上游可能已改动此处。锚点片段：", file=sys.stderr)
            snippet = old.strip().splitlines()
            for line in snippet[:4]:
                print(f"         | {line}", file=sys.stderr)
            if len(snippet) > 4:
                print(f"         | ... ({len(snippet)} 行)", file=sys.stderr)
            return 1
        plan.append((name, rel, old, new, content))
        print(f"  OK   {name}")

    if check_only:
        print(f"\n=== 全部 {len(PATCHES)} 处锚点均可命中（未写文件）===")
        return 0

    # 第二轮：按文件聚合后写盘（同一文件多处补丁需顺序应用）
    by_file = {}
    for name, rel, old, new, content in plan:
        by_file.setdefault(rel, []).append((name, old, new))

    for rel, items in by_file.items():
        p = os.path.join(src, rel)
        with io.open(p, "r", encoding="utf-8", errors="replace") as f:
            content = f.read()
        for name, old, new in items:
            if content.count(old) != 1:
                print(f"[FAIL] {name}：写盘阶段锚点不再唯一（同一文件内补丁相互影响）", file=sys.stderr)
                return 1
            content = content.replace(old, new, 1)
        with io.open(p, "w", encoding="utf-8", newline="") as f:
            f.write(content)
        print(f"  写入 {rel}（{len(items)} 处补丁）")

    print(f"\n=== 补丁应用完成：{len(PATCHES)} 处 ===")
    return 0


if __name__ == "__main__":
    sys.exit(main())
