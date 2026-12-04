# iPTV 飞牛（fnOS）fpk 自动构建

把上游 [akiralereal/iptv](https://github.com/akiralereal/iptv) 的源码自动打包成飞牛原生 `.fpk`，
并在应用内支持「一键更新」。

**上游发新版本 → 本仓库 Actions 自动套补丁 + 打包 + 发 Release → 应用内点一键更新。全程无需本地打包。**

---

## 这个仓库解决什么问题

飞牛第三方应用（fpk）需要一堆平台适配，而上游是面向 Docker 的：

| 上游（Docker）行为 | 飞牛上会发生什么 | 本仓库的补丁 |
|---|---|---|
| 路由按 `/admin`、`/api/*` 设计 | 飞牛托管在 `/cgi/ThirdParty/<app>/index.cgi/` 子路径下，后台 500 | 后端剥离 CGI 前缀；前端正确计算 API 前缀 |
| 「重启服务」= `process.exit(0)`，靠 Docker `restart:always` 拉起 | 进程退出后**无人拉起**，服务直接死掉 | 改调 `cmd/main restart`（stop + start） |
| 更新提示让你跑 `docker compose pull` | 飞牛没有 docker compose，提示无效 | 改为应用内「一键更新」：下载 Release 里的 `.fpk` + `appcenter-cli` 重装 |
| 无 fnOS 生命周期脚本 | 装不上（缺 `cmd/*` 会被判「应用包不符合系统要求」） | 提供 9 个标准生命周期脚本 + 守护脚本 |
| 依赖宿主有 Node / Chromium | 飞牛没有则抓取模块全废 | 内置 Linux Node + Chrome-for-Testing |

---

## 一次性配置（只需做一遍）

1. 建一个 GitHub 仓库（例如 `hleiz1/iptv-fpk`），把本目录 push 上去。
2. 确认 Actions 已启用：**Settings → Actions → General → Workflow permissions → Read and write**。
3. 在仓库 **Actions** 页手动跑一次 `Build fnOS fpk from upstream`（`upstream_version` 留空 = 取上游最新）。
4. 首次构建成功后会在 **Releases** 生成 `v<版本>` 与 `.fpk` 附件。
5. 若你的仓库名不是 `hleiz1/iptv-fpk`，改两个地方：
   - `payload/fpkroot/cmd/main` 里 `FNPOS_UPDATE_REPO`
   - 或者更简单：在飞牛上给应用进程设同名环境变量 `FNPOS_UPDATE_REPO=owner/repo`

之后每天 UTC 20:00 自动检查上游新版本并构建（也可随时手动触发）。

---

## 应用签名（推荐配置）

飞牛从 **v1.2.1202** 起会在手动安装时**检查 fpk 签名**，未签名的包会提示「签名风险」需勾选确认。
本流水线支持用**飞牛开发者证书**自动签名（可用官方 `fnpack` 的 `cert`/`build --key --cert`）。

### 前置：拿到开发者证书

在 [飞牛应用开放平台](https://developer.fnnas.com/) 注册开发者账号并申请证书，会得到两个文件：

- `developer.key` —— **私钥**
- `developer.crt` —— 证书

> 官方文档：[应用签名](https://developer.fnnas.com/docs/quick-started/app-signing/)、[fnpack](https://developer.fnnas.com/docs/cli/fnpack/)
>
> 若本机已用 `fnpack cert import` 导入过，证书通常在：
> - Windows：`%APPDATA%\fnpack\certificates\`
> - Linux/macOS：`~/.config/fnpack/certificates/` 或 `~/.fnpack/`
>
> 用 `fnpack cert status` 可查看当前已导入证书的主体信息。

### 配置到 GitHub Secrets

**⚠️ 私钥绝对不能提交到代码仓库**（尤其仓库设为 Public 后）。只放 Secrets：

仓库 → **Settings → Secrets and variables → Actions → New repository secret**

| Secret 名称 | 值 |
|---|---|
| `FNOS_DEV_KEY` | `developer.key` 的**完整内容**（含 `-----BEGIN PRIVATE KEY-----` 和结尾行） |
| `FNOS_DEV_CERT` | `developer.crt` 的**完整内容** |

配置后 workflow 会自动：

1. 下载官方 `fnpack`（版本由 `FNPACK_VERSION` 控制，默认 1.3.4）
2. 把两个 Secret 写回临时文件（`tr -d '\r'` 去掉 CRLF，`chmod 600`）
3. `fnpack cert import` 校验后，`fnpack build --key --cert` 签名打包
4. 校验 `META-INF/{checksums.json, signature.json, developer.crt}` 齐全

**未配置 Secrets 也不会失败** —— 会自动降级为 `fnpack build --nosign`，只是发出去的包未签名。

### 签名到底改了什么

签名不改变 `app.tgz`，只是在外层 fpk 增加一个目录：

```
META-INF/
├── checksums.json   # 每个文件的 sha256 清单
├── signature.json   # {"version":1,"algorithm":"RSA-SHA256","certificate_sha256":"...","signature":"<base64>"}
└── developer.crt    # 开发者证书
```

> 正因为签名只能用官方 `fnpack build`，本流水线已从自研 tar 打包切换为 **fnpack 打包**。
> 副作用要当心：fnpack 会忠实复制源文件权限位，所以 `scripts/assemble_project.py` 会先把
> `cmd/` 与 `runtime/` 全部归一为 0755，再由 `verify_fpk.py` 在 CI 里把关
> （`cmd/main`、`node`、`chrome` 丢可执行位会导致应用装完起不来）。

---

## 一键更新是怎么工作的

```
应用「关于我们 → 检查更新」
   └─ GET /api/check-update      读上游 package.json 版本 → 有新版则返回 deployType=fnos
      └─ 用户点「⬆️ 一键更新」   POST /api/apply-update
         ├─ 查 GitHub Release API  取本仓库最新 Release 的 .fpk asset
         ├─ 下载到数据目录 _update/
         └─ detached 执行 cmd/apply-update.sh
              ├─ cmd/main stop
              ├─ appcenter-cli uninstall      （保留 @appdata 数据卷）
              ├─ 清理 @appcenter / var/apps 残留
              ├─ appcenter-cli install-fpk    （必须「先卸后装」：升级路径不会解压 app.tgz）
              └─ appcenter-cli start
```

> 为什么要「先卸后装」：fnOS 的升级路径**不会重新解压 `app.tgz`**，直接 upgrade 会得到一个
> 外壳是新的、内部代码还是旧的包。所以必须先卸载再安装。
> `@appdata` 数据卷独立保留，配置/账号/订阅/我的频道都不会丢。

---

## 补丁失效了怎么办（重要）

`scripts/fnos_patch.py` 用的是**精确锚点**匹配：每个补丁点必须在上游源码里恰好出现一次。
上游大改（比如 v5.4.1 把 `app.js` 从 54KB 重写到 103KB）后锚点可能失配，此时：

- Actions **会直接失败**，不会产出任何 `.fpk`（fail-closed，避免发出「能装但后台 500」的坏包）；
- 失败日志会打印**哪个补丁、哪个文件、锚点出现几次**，以及锚点片段。

处理方式：根据日志更新 `scripts/fnos_patch.py` 里对应的锚点，再重跑 workflow。

想先探测上游是否兼容而不构建，可以本地跑：

```bash
python3 scripts/fnos_patch.py <上游源码目录> --check
```

---

## 本地手动构建（不使用 Actions 时）

```bash
# 1. 取上游源码
curl -fsSL https://codeload.github.com/akiralereal/iptv/tar.gz/refs/tags/v5.6.1 -o up.tar.gz
mkdir -p app && tar xzf up.tar.gz -C app --strip-components=1

# 2. 套补丁（锚点不匹配会直接报错退出）
python3 scripts/fnos_patch.py app

# 3. 装依赖（跳过 puppeteer 自带 chromium，我们用内置的）
cd app && PUPPETEER_SKIP_DOWNLOAD=true npm ci --omit=dev --no-audit --no-fund && cd ..

# 4. 下载运行时（约 620MB，已存在则跳过）
python3 scripts/fetch_runtime.py --dest app --upstream app

# 5. 打包 + 校验
python3 scripts/build_fpk.py --app app --payload payload --out dist
python3 scripts/verify_fpk.py dist/*.fpk
```

产物：`dist/com.hleiz.iptv-<版本>.fpk`

安装：飞牛 App Center → 手动安装 → 上传该文件。

---

## 目录结构

```
.github/workflows/build-fpk.yml   自动构建流水线
scripts/
  fnos_patch.py                   上游源码 → 应用 fnOS 补丁（fail-closed）
  fetch_runtime.py                下载 Linux Node + Chrome-for-Testing
  build_fpk.py                    打双层 tar.gz 的 .fpk + 写 manifest
  verify_fpk.py                   校验结构/权限/checksum/补丁锚点（fail-closed）
payload/
  fpkroot/                        外层 fpk 内容
    cmd/                          9 个生命周期脚本 + main 守护 + apply-update.sh
    config/                       privilege(run-as root，自更新需要) / resource
    wizard/                       空（无安装向导）
    ICON.PNG / ICON_256.PNG
  app_overlay/                    合进内层 app.tgz 的壳专属文件（ui/ 桌面入口）
```

---

## 已知限制

- **Chromium 版本是固定的**（默认 `145.0.7632.67`）。上游升级 puppeteer 后若需要新版 Chrome，
  在仓库 **Settings → Variables** 建 `CHROME_VERSION` 覆盖即可；Node 大版本会从上游 `Dockerfile`
  的 `FROM node:XX` 自动推断。
- **需要 `run-as: root`**：一键更新要调 `appcenter-cli`，非 root 做不到。
- **一键更新会中断服务约 10–30 秒**，属正常现象，前端会自动轮询等服务恢复。
- 单次构建约 5–10 分钟、产物约 320MB；运行时已用 Actions cache 加速。
