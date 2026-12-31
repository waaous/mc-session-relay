# MC 会话中继

一个带中文 GUI 的 **Minecraft Java 保活（1.20.4 / 协议 765）+ 本地多版本透明中继**工具，默认面向 `3c3u.org:25565`。保活端固定使用 1.20.4；同一正版账号的本地 Minecraft 客户端可以在目标服务器支持的范围内自由选择版本，经本地代理接入。

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![AI Generated](https://img.shields.io/badge/AI-Generated-purple.svg)](AI_GENERATED.md)
[![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%2064--bit-blue.svg)](#运行环境与网络)
[![KeepAlive](https://img.shields.io/badge/KeepAlive-1.20.4%20%2F%20765-62b47a.svg)](#协议实现范围)
[![Minecraft Client](https://img.shields.io/badge/Minecraft%20client-multi--version%20(target--dependent)-62b47a.svg)](#协议实现范围)

![应用图标](assets/app.png)

> 本项目是个人工具，与 Mojang、Microsoft、Prism Launcher 或 3c3u.org 均无关联。请只使用自己的正版账号，并遵守目标服务器规则及 Microsoft/Mojang 的服务条款。AFK/保活/中继工具可能被部分服务器禁止，使用前请自行确认。

> **制作者：waaous** · **AI 生成声明**：本项目由 AI 编码助手（DeepSeek Harness / `deepseek-flash`）生成，由 waaous 审核并发布。详见 [AI_GENERATED.md](AI_GENERATED.md)。

> **v1.1.0 起**：本地中继不再把客户端限制为 1.20.4/协议 765。客户端可用目标服务器支持的版本（已验证 1.21.11 / 协议 774）；保活端仍固定使用 1.20.4/765。客户端必须连接本地代理 `127.0.0.1:25565`，而不是直接连接 `3c3u.org`。

## 下载与仓库

- GitHub 仓库：<https://github.com/waaous/mc-session-relay>
- 发布页（可执行文件与便携压缩包）：<https://github.com/waaous/mc-session-relay/releases/latest>
- Git 克隆：`git clone https://github.com/waaous/mc-session-relay.git`

## 功能概览

- **主界面**：`开始连接`、`断开连接`、`设置` 三个主要操作，实时显示连接状态、正版认证状态、上游服务器状态、本地监听状态、会话模式、目标服务器、KeepAlive 统计、中继流量与运行日志。
- **独立设置页**：目标服务器地址/端口、本地监听地址/端口、认证方式、OAuth Client ID、自动重连开关、重连初始/最大间隔与随机抖动、KeepAlive 自动应答与超时判定、日志级别与日志保存路径。保存时逐项校验，可恢复默认值。
- **Microsoft 正版认证**：OAuth 2.0 设备代码流 → Xbox Live → XSTS → Minecraft Services → 正版角色档案；不会要求或保存 Microsoft 密码。
- **安全令牌存储**：Microsoft 刷新令牌和 Minecraft 访问令牌通过 **Windows DPAPI（当前用户）** 加密后保存在本机，不使用明文回退；日志不记录令牌。
- **令牌刷新与过期重认证**：Minecraft 访问令牌临近过期时自动使用刷新令牌续期；刷新令牌失效、被撤销或 OAuth Client ID 改变时提示重新登录。
- **空闲保活**：无客户端接入时，内置无头 1.20.4 客户端完成正版加密登录、配置阶段并进入游戏状态，原样应答配置/游戏阶段的 `KeepAlive` 与 `Ping`，不会发送协议不允许的主动心跳。
- **本地透明中继**：同一正版账号的 Minecraft 客户端连接本地端口后，工具校验其账号（现代客户端核对用户名与 UUID，旧版客户端按协议格式核对用户名/可选 UUID），关闭保活端，将握手虚拟主机改写为目标服务器，再把包括登录加密握手在内的后续 TCP 字节流按客户端原始协议双向透明转发。客户端版本不受工具限制，只需目标服务器支持。
- **单一账号会话管理**：同一账号在工具实例间有命名互斥锁；客户端介入时会先让出保活上游，客户端退出后再恢复保活，避免工具与客户端同时以同一账号登录而互踢。
- **生命周期管理**：上游异常断开检测、登录/配置阶段超时、可选自动重连、指数退避 + 随机抖动、“在其他位置登录”类踢出后的 60 秒避让；断开时关闭监听、上游、活动中继与认证临时状态。

## 快速开始

### 使用安装包（推荐）

从 [GitHub Releases](https://github.com/waaous/mc-session-relay/releases/latest) 下载 `MCSessionRelay-Setup-1.1.0.exe` 并双击运行：

- 默认按当前 Windows 用户安装到 `%LOCALAPPDATA%\Programs\MCSessionRelay`，**不需要管理员权限**。
- 自动创建开始菜单快捷方式，可选创建桌面快捷方式；安装完成后可勾选直接启动。
- 在“设置 → 应用 → 已安装的应用”中可找到“MC 会话中继”，或使用开始菜单中的卸载快捷方式。卸载会删除程序文件、快捷方式和卸载注册表项，但**保留** `%LOCALAPPDATA%\MCSessionRelay` 下的配置、日志与加密令牌；如需彻底清除，请先在应用内“退出登录”，再手动删除该数据目录。
- 安装包当前**没有代码签名**，Windows SmartScreen 可能提示“未知发布者”。只有在确认文件来自本仓库 Releases 且 SHA-256 与 Release 说明一致时才继续运行（“更多信息 → 仍要运行”）。
- 升级时运行新版本安装包即可，用户配置与令牌不会被覆盖。

### 直接运行（便携 EXE）

也可以从 [GitHub Releases](https://github.com/waaous/mc-session-relay/releases/latest) 下载免安装的 `MCSessionRelay.exe` 或便携压缩包直接运行（Windows 10/11 64 位）。源码仓库不提交二进制文件，克隆源码后请按下方步骤运行或打包。首次启动会在 `%LOCALAPPDATA%\MCSessionRelay` 下创建配置、日志和加密令牌文件。

完成安装或解压后，按以下步骤使用：

1. 在主界面点击 **登录 Microsoft**。
2. 浏览器会自动打开 Microsoft 登录页（也可点击“打开登录页”）。输入界面显示的一次性代码，并用拥有 Minecraft Java Edition 的 Microsoft 账号完成授权。
3. 授权成功后，主界面“正版认证”显示 `已登录 · 角色名`。必要时打开 **设置** 修改目标、本地端口、重连与保活参数，点击 **保存配置**。
4. 点击 **开始连接**。认证与上游登录完成后，“当前连接状态”显示 `在线（保活中）`，上游服务器显示 `已在线`，本地监听显示 `监听中 · 127.0.0.1:25565`。
5. 启动 Minecraft Java 客户端（**版本只需目标服务器支持**；例如 1.20.4，或 1.21.11 / 协议 774），使用**同一个 Microsoft 正版账号**登录官方启动器。在多人游戏中添加服务器 `127.0.0.1:25565` 并加入。
   - 工具检测到该登录请求后，会先关闭保活端，再把客户端会话透明中继到 `3c3u.org:25565`。界面显示 `在线（客户端中继）`。
   - 客户端退出后，工具自动恢复保活端（短暂离线重登后回到 `在线（保活中）`）。
6. 点击 **断开连接** 关闭本地监听与上游连接。需要删除本机令牌时再点击 **退出登录**。

> 不要让同一个账号在工具保活期间**直接**连接 `3c3u.org`，否则可能触发“已在其他地方登录”互踢。正确方式是始终通过本地监听地址接入。

> 工具不会自动拦截发往 `3c3u.org` 的直连流量：客户端必须在服务器地址中填写 `127.0.0.1:25565`（或你配置的本地监听地址）。如果直接连接 `3c3u.org`，在保活端已在线时通常会看到 `You are already connected to this proxy!`。

### 从源码运行

需要 Windows 64 位、Python 3.12+（64 位）和可用的 Tk：

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
.\.venv\Scripts\python.exe main.py
```

运行测试与打包：

```powershell
.\.venv\Scripts\python.exe -m pytest -q
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
```

`build.ps1` 会先运行全部测试，再用 PyInstaller 生成单文件 `dist\MCSessionRelay.exe`。`tools/generate_icon.py` 可重新生成图标（仅开发时需要 Pillow；运行时不需要）。

生成 EXE 安装包需要安装 **Inno Setup 6.5+**（本次使用 6.7.4 构建；`ISCC.exe` 位于默认安装目录时会被自动找到，也可通过环境变量 `ISCC` 指定）。先构建上面的主程序，再运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\build-installer.ps1
```

也可以一步完成（需要已安装 Inno Setup）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1 -Installer
```

安装包输出为 `dist\MCSessionRelay-Setup-<版本>.exe`（当前为 `MCSessionRelay-Setup-1.1.0.exe`）。安装脚本位于 `installer/MCSessionRelay.iss`，界面使用简体中文/英文。

打包后的可执行文件也带有无需网络、无需账号的自检：

```powershell
.\dist\MCSessionRelay.exe --self-test --report .\build\self-test.txt
```

自检会验证内置加密库（AES-CFB8/RSA）、压缩帧、配置读写、Windows DPAPI 令牌加解密、单账号互斥锁以及 GUI 模块是否随包正确加载；退出码 `0` 表示通过，结果同时写入 `--report` 指定的文件。

还可在隐藏窗口中构建真实 Tk 主界面并检查六个状态卡、初始按钮状态与日志区域（不访问网络、不会连接服务器）：

```powershell
.\dist\MCSessionRelay.exe --gui-smoke-test --report .\build\gui-smoke-test.txt
```

## 运行环境与网络

### 直接运行 EXE

- **操作系统**：Windows 10 或 Windows 11，64 位；无需管理员权限。未在 Windows Server、Windows 7 或 32 位 Windows 上验证。
- **运行时依赖**：不需要安装 Python、Java、Node.js 或数据库；Python 运行时、Tkinter 与 `cryptography` 已打包进 EXE。
- **桌面与浏览器**：需要可用的 Windows 桌面会话来显示 Tk 界面；需要浏览器完成 Microsoft 设备代码登录。
- **账号**：一个拥有 Minecraft Java Edition 档案的 Microsoft 正版账号；本地中继客户端必须使用同一账号。
- **令牌绑定**：DPAPI 密文绑定当前 Windows 用户；更换 Windows 用户或电脑后需要重新登录。
- **时间**：系统时间需要基本准确，否则 TLS 与令牌校验可能失败。

### 源码运行与打包

- Windows 64 位、Python 3.12 或更新版本（64 位，含 Tkinter）。
- 运行依赖：`cryptography>=43.0`。
- 测试/打包依赖：`pytest`、`pyinstaller`；生成 EXE 安装包另需 Inno Setup 6.5+；重新生成图标另需 Pillow。
- 打包命令：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\build.ps1
```

### 网络要求

需要出站访问：

- `3c3u.org:25565`（或你在设置中配置的目标主机与端口，TCP）
- `login.microsoftonline.com`（HTTPS 443，Microsoft OAuth 设备代码与令牌）
- `user.auth.xboxlive.com`、`xsts.auth.xboxlive.com`（HTTPS 443，Xbox Live/XSTS）
- `api.minecraftservices.com`（HTTPS 443，Minecraft 登录与档案）
- `sessionserver.mojang.com`（HTTPS 443，正版会话加入登记）

本地需要有空闲的监听端口，默认 `127.0.0.1:25565`。若使用中继，Minecraft Java 客户端应连接该本地地址；客户端版本只需目标服务器支持。客户端本身还需要能访问目标服务器。

## 关键设计说明：单账号“接管”到底是怎么实现的

Minecraft 的正版会话与**某一条 TCP 连接及其 AES 共享密钥**绑定。一个已经在服务器上完成加密握手的连接，不能被另一个本地客户端直接“接过去”继续使用——除非把整个 Minecraft 世界/实体/区块/配置协议在本地重写成完整的代理服务端，这远超“本地透明中继”的范围，也容易在协议细节上出错。

因此本工具在**账号会话槽位**层面做接管，而不是窃取或复用原连接的加密状态：

```text
空闲模式
  [工具内置保活端] ── 正版加密登录 ──▶ 3c3u.org
  [本地监听]        （接受同一账号客户端接入）

客户端接入
  1. 本地监听读取握手与 Login Start（均未加密）
  2. 校验用户名和 UUID 与工具登录的正版账号完全一致
  3. 先关闭保活端上游并等待其完全退出
  4. 用客户端自己的正版凭据建立新的上游连接
  5. 改写握手虚拟主机/端口后，双向原样转发全部后续字节
  6. 客户端退出 → 关闭中继 → 重新启动保活端
```

这保证了服务器侧同一账号同一时间只有一个本工具相关的会话，避免“工具在线 + 客户端登录”互相踢；代价是切换时会有一次正常的重新登录间隔。中继期间，客户端自己完成与服务器的正版验证和加密握手，工具只转发 TCP 字节流，不伪造认证结果；配置/游戏阶段的 KeepAlive 由真实客户端自动处理。

额外保护：

- 每个账号有一个进程间命名互斥锁（Windows `Local\MCSessionRelay-Account-<uuid>`）。第二个工具实例、或同一实例的第二个引擎尝试使用同一账号时会被拒绝。
- 本地客户端用户名或 UUID 不匹配、协议不是 765、或已有另一个客户端正在中继时，工具会向该客户端发送合法的 Login Disconnect 说明原因，**不打断保活连接**。
- 若服务器以“already logged in / another location / 已在其他地方登录”等理由踢出保活端，工具会把下一次重连退避延长到至少 60 秒，避免与工具之外启动的同账号客户端来回互踢。

## 账号认证与 OAuth Client ID

认证使用 `https://login.microsoftonline.com/consumers/oauth2/v2.0/devicecode`，scope 为 `XboxLive.signin offline_access`。随后依次调用：

1. `https://user.auth.xboxlive.com/user/authenticate`（`RpsTicket = d=<Microsoft access token>`）
2. `https://xsts.auth.xboxlive.com/xsts/authorize`（RelyingParty 为 `rp://api.minecraftservices.com/`）
3. `https://api.minecraftservices.com/authentication/login_with_xbox`
4. `https://api.minecraftservices.com/entitlements/mcstore`（信息性检查；Xbox Game Pass 可能没有所有权条目但有档案）
5. `https://api.minecraftservices.com/minecraft/profile`
6. 真正登录服务器时调用 `https://sessionserver.mojang.com/session/minecraft/join` 登记会话加入

### 默认 Client ID 的特别说明

设置页默认填入：

```text
c36a9fb6-4f2a-41ff-90bd-ae7cc92031eb
```

这是开源项目 **Prism Launcher 公开发布的公共 OAuth 客户端 ID**（公共客户端没有 client secret，不是秘密），本工具并非该 ID 的注册所有者，也不代表 Prism Launcher。很多第三方启动器使用它，但它可能随时变更、被限流或被 Mojang/Microsoft 限制，使用前请自行确认相关条款。更稳妥的做法是在 Azure 注册自己的应用，并在获得 Mojang 对 Minecraft API 的批准后，把该应用自己的 Client ID 填入设置页。

- Azure 应用注册需要允许公共客户端流（设备代码流）。
- 新注册的应用通常还需要通过 Mojang 的 Minecraft API 权限申请（<https://aka.ms/mce-reviewappid>），否则 `login_with_xbox` 会返回 `403 Invalid app registration`。工具会显示对应中文提示。
- 更换 Client ID 后，旧 Client ID 下保存的令牌不能继续使用，需要重新登录。

### 令牌存储

- `%LOCALAPPDATA%\MCSessionRelay\auth.dat` 是 JSON 信封，其中 `data` 为 DPAPI 密文；加密绑定当前 Windows 用户，复制到其他用户/电脑无法解密。
- 存有 Microsoft 刷新令牌、Minecraft 访问令牌、过期时间、角色名与角色 UUID、Client ID；不保存 Microsoft 密码，也不保存 Microsoft access token。
- 令牌更新采用临时文件 + `os.replace` 原子替换。
- DPAPI 文件损坏、无法解密或刷新令牌失效时，工具会要求重新登录；不会降级为明文存储。
- 日志与界面均不会输出刷新令牌、访问令牌、设备代码 `device_code` 或密码。一次性 `user_code` 仅显示在界面中，不写入日志。

## 配置参考

配置文件位于 `%LOCALAPPDATA%\MCSessionRelay\config.json`（可用环境变量 `MCSESSIONRELAY_DATA_DIR` 覆盖数据目录，便于便携或测试）。

| 配置项 | 默认值 | 校验/说明 |
|---|---|---|
| 目标服务器地址 | `3c3u.org` | 主机名或 IP；不接受 URL、路径、空格；自动转为小写 IDNA 形式 |
| 目标服务器端口 | `25565` | 1–65535 |
| 本地监听地址 | `127.0.0.1` | IP 地址或 `localhost`；非环回地址会记录安全警告 |
| 本地监听端口 | `25565` | 1–65535；目标为环回地址且端口相同时拒绝，防止代理回环 |
| 保活端协议 | `765`（Java 1.20.4） | 保活端固定使用 765；本地客户端版本不受此配置限制，能否加入由目标服务器支持范围决定 |
| 认证方式 | Microsoft 设备代码流 | 当前唯一支持的认证方式 |
| OAuth Client ID | 见上文 | 必须是标准 UUID |
| 自动重连 | 开启 | 关闭时上游异常断开后停止并关闭本地监听 |
| 重连初始间隔 | `3` 秒 | 0.2–600 秒 |
| 重连最大间隔 | `120` 秒 | 0.2–3600 秒，且不小于初始间隔 |
| 随机抖动 | `20%`（配置值 `0.2`） | 0–50% |
| KeepAlive 自动应答 | 固定开启 | Minecraft 只允许客户端回传服务端发来的 KeepAlive ID；关闭会导致无法保活，因此校验为必须开启 |
| 保活超时判定 | `90` 秒 | 30–600 秒；超过该时间未收到服务器任何数据包则判定上游死链 |
| 日志级别 | `INFO` | `DEBUG` / `INFO` / `WARNING` / `ERROR` / `CRITICAL` |
| 日志保存路径 | `<数据目录>\logs\relay.log` | 不能为空或目录；相对路径基于数据目录解析；保存时验证可写 |

行为细节：

- 退避公式：`delay = min(max, initial × 2^(attempt-1)) × (1 ± jitter)`。抖动后仍以最大间隔封顶；检测到同账号在其他位置登录时至少等待 60 秒。
- 修改重连、保活超时和日志参数会立即生效；目标服务器、本地监听地址和 OAuth Client ID 的修改在**下次开始连接**时生效，当前运行中的会话与监听不被中断。
- 日志文件使用 UTF-8，单文件约 2 MB 自动轮转，保留 3 个历史文件。界面日志级别随设置改变，“清空显示”不删除磁盘日志。

## 协议实现范围

**保活端**按 **Minecraft Java 1.20.4 / 协议 765** 实现并验证：

- 握手 `next_state=1`（服务器列表查询）或 `2`（登录）；本地中继另外允许 `3`（1.20.5+ Transfer）。
- 登录：Login Start（用户名 + UUID）、Encryption Request/Response（RSA PKCS#1 v1.5 + AES/CFB8，key = IV = 16 字节随机共享密钥）、会话服务器 join、Set Compression、Login Success、Login Acknowledged、Login Plugin Request（按协议回复“未理解”）。
- 配置阶段：Client Information、Registry Data、Feature Flags、Update Tags、Finish Configuration、配置阶段 KeepAlive/Ping、资源包请求。
- 游戏阶段：Join Game 后进入在线状态；原样应答 KeepAlive；应答 Ping、Chunk Batch Start（回报期望速率）；处理重新进入配置（Start Configuration）；资源包请求按“拒绝”合法应答；识别服务器断开原因。
- 断开原因：登录阶段读取 JSON 文本组件；配置/游戏阶段读取 1.20.3+ 网络 NBT 文本组件，失败时回退到可打印 UTF-8 扫描。

资源包会被**如实拒绝**（`declined`），因为无头保活端不能加载资源包。若服务器强制资源包并因此踢出，可在日志中看到原因；工具不会伪称资源包已加载。未知的游戏数据包（区块、实体、聊天、计分板等）被安全忽略，不需要空闲客户端回应；配置阶段遇到不认识的包会记录调试日志。

**本地客户端**按原始协议透明转发，不翻译、不改写协议版本：

- 握手协议版本保持客户端原值，只改写虚拟主机/端口；后续登录、加密、配置、游戏数据全部按原始 TCP 字节流转发。
- Login Start 账号校验按协议年代处理：协议 ≤760（1.19.2 及更早）只有用户名；761–763（1.19.3–1.20.1）为用户名 + 可选 UUID；≥764（1.20.2+）为用户名 + UUID。更新版本可能在尾部追加字段，工具会忽略未知尾部字段，账号校验后仍原样转发。
- 已对真实目标验证协议 774（Minecraft 1.21.11）的登录握手可到达 Encryption Request；自动化测试覆盖了 765 与 774 客户端经本地代理的完整中继。客户端能否最终进入服务器取决于目标服务器及其 ViaVersion/版本支持。
- 目标服务器将来如果连保活端使用的 765 协议都不再支持，则需要更新保活端实现；本地客户端可用的版本范围始终由目标服务器决定。

> 工具不会拦截直连 `3c3u.org` 的流量，也不会对服务端数据包做版本翻译。客户端必须连接本地监听地址；服务器是否接受某个客户端版本与工具无关。

## 日志与故障排查

常见问题：

| 现象 | 处理 |
|---|---|
| 登录时提示 `Invalid app registration` | 当前 Client ID 未被 Minecraft Services 接受。默认 Prism 公共 ID 失效时，使用自己已获批准的 Client ID；新 Azure 应用需先向 Mojang 申请权限。 |
| 提示“需要重新登录/刷新令牌失效” | 令牌被撤销、过期或 Client ID 已更改。点击“登录 Microsoft”重新授权；“退出登录”可删除旧令牌。 |
| 本地监听启动失败 | 端口被占用（例如另一个工具或 Minecraft 服务端占用 25565）。在设置中改用其他端口，并让客户端连接对应端口。 |
| 客户端被拒绝，提示账号不一致 | Minecraft 客户端必须用与工具相同的 Microsoft 账号登录官方启动器；离线模式/其他账号会被拒绝，保活连接不受影响。 |
| 客户端版本被服务器拒绝（提示 Outdated client/Server 等） | v1.1.0 起工具不再限制本地客户端版本；请确认目标服务器支持该版本，或换一个服务器支持的客户端版本。保活端本身固定为 1.20.4/765。 |
| 客户端直接连接出现 `You are already connected to this proxy!` | 客户端仍在直连 `3c3u.org`。请改为连接本地代理 `127.0.0.1:25565`（或你设置的本地监听地址）。 |
| 客户端登录后短暂掉线又恢复保活 | 这是单账号移交/恢复过程。检查日志中的“本地客户端接管”“中继结束”“恢复保活”。 |
| 频繁掉线并被服务器以重复登录为由踢出 | 确认没有在工具之外直接登录同一账号；确认另一个工具实例未运行。日志会记录退避与踢出原因。若服务器要求强制资源包，日志会出现“资源包装…回复拒绝”。 |
| 一直无法上线，日志显示保活超时 | 上游无数据超过“保活超时判定”秒。检查目标地址、端口、网络和服务器状态；自动重连会按退避继续尝试。 |
| 状态一直“正在认证/正在重连” | 查看日志中的网络错误、Microsoft/Xbox/XSTS 错误码说明；Microsoft 设备授权窗口是否被关闭。 |

日志默认位于 `%LOCALAPPDATA%\MCSessionRelay\logs\relay.log`；界面按钮“打开日志文件”会直接打开当前日志。出错时可把日志级别设为 `DEBUG` 复现一次。

## 测试与验证

测试套件共 93 项（`pytest`），覆盖：

- VarInt、字符串、压缩帧、加密连接、心跳/登录数据包解析、握手改写、Transfer intent、多版本 Login Start 解析与 NBT/JSON 断开原因；
- 配置默认值、归一化、非法输入、回环检测、原子保存/读取、损坏配置、日志路径；
- Windows DPAPI 加解密、密文篡改检测、文件不含明文令牌；
- Microsoft 设备代码、Xbox/XSTS/Minecraft 交换链、错误映射、过期刷新与 refresh token 轮换、失效清理、退出登录；
- 协议级假服务器集成测试：真实 RSA/AES 在线模式握手、压缩、配置阶段 Ping、KeepAlive 应答；协议 765 与 774 的本地客户端经代理完成登录、游戏阶段回显、字节统计；旧版/现代 Login Start 的账号门校验；账号不匹配时保活不中断；状态查询不打断保活；上游断开自动重连；关闭自动重连；同账号第二引擎被互斥锁拒绝；中继中断开清理；同账号最大并发会话数为 1；
- Tk 隐藏窗口冒烟测试：主界面六个状态卡、按钮联动、设备代码面板显示/取消、设置四页签、非法校验、保存后的磁盘/引擎/界面联动、恢复默认值、已登录账号展示。

本次交付前已执行：

```text
93 passed
```

并对真实目标做过一次不含账号凭据的只读连通探测（`tools/probe_server.py`）：

```text
目标：3c3u.org:25565（Minecraft Java 1.20.4 / 765）
状态查询成功：§53C3U.org§r / 协议 765；在线 538 / 上限 510
Ping/Pong 往返：15.0 ms
登录阶段响应：Encryption Request（在线模式校验已启用）
  serverId 长度：0；RSA 公钥 DER：162 字节；verify token：4 字节
```

再以协议 774（Minecraft 1.21.11）握手探测：

```text
目标：3c3u.org:25565（登录握手协议 774）
状态查询成功：§53C3U.org§r / 协议 774；在线 637 / 上限 512
Ping/Pong 往返：16.0 ms
登录阶段响应：Encryption Request（在线模式校验已启用）
  serverId 长度：0；RSA 公钥 DER：162 字节；verify token：4 字节；Should Authenticate=True
```

这说明目标服务器接受 1.21.11（协议 774）的登录握手并返回正版加密请求；协议 774 的 Encryption Request 末尾带有 `Should Authenticate` 布尔字段，本地中继会原样转发。保活端仍固定使用目标支持的 1.20.4/765。

**使用真实正版账号的登录、3c3u.org 实机在线与完整游戏客户端实机中继需要用户自己的 Microsoft 账号授权，交付环境未执行这一步**；GUI 的桌面截图验收也因当前会话未获得屏幕访问授权而未进行，界面通过上述 Tk 组件级测试、透明隐藏窗口几何检查，以及打包 EXE 内置的 `--gui-smoke-test`（在隐藏窗口中构建真实主界面）验证。

安装包已完成构建与安装/卸载验证：

- 使用 Inno Setup 6.7.4 生成 `MCSessionRelay-Setup-1.1.0.exe`，支持简体中文/英文向导。
- 在临时目录静默安装 v1.0.0 后再覆盖升级到 v1.1.0 成功；安装后的 `MCSessionRelay.exe` 版本为 1.1.0，且与发布 EXE 的 SHA-256 一致；安装后的主程序 `--self-test` 与 `--gui-smoke-test` 均通过。
- 静默卸载成功，安装目录与卸载注册表项均已移除。
- 安装包当前未签名（`NotSigned`），首次运行可能触发 Windows SmartScreen 提示。

## 目录结构

```text
main.py                    程序入口
LICENSE                    MIT 许可证
AI_GENERATED.md            AI 生成声明
mc_relay/
  constants.py             默认值与常量
  config.py                配置模型、校验与原子保存
  secure_store.py          Windows DPAPI 令牌存储
  auth.py                  设备代码、Xbox/XSTS/Minecraft 认证链
  account_lock.py          同账号进程间互斥
  protocol.py              VarInt/帧/压缩/加密/握手与聊天组件解析
  bot.py                   1.20.4 无头保活客户端
  engine.py                生命周期、单一账号协调、本地中继
  gui.py                   主界面与独立设置页
  logging_setup.py         轮转文件日志与 GUI 队列处理器
tests/                     单元测试、协议级假服务器、GUI 组件测试
tools/
  probe_server.py          目标状态/登录握手只读探测
  generate_icon.py         图标生成（仅开发）
assets/                    图标
dist/MCSessionRelay.exe    打包后的 Windows 可执行文件（由 build.ps1 生成，不提交到 Git）
dist/MCSessionRelay-Setup-1.1.0.exe  安装包（由 build-installer.ps1 生成，不提交到 Git）
installer/
  MCSessionRelay.iss       Inno Setup 安装脚本
  ChineseSimplified.isl    官方仓库中的简体中文语言文件（原作者 Zhenghan Yang / Kira，文件头保留）
build-installer.ps1        生成 EXE 安装包
```

## 已知边界与安全提醒

- 支持 Windows（令牌保护依赖 DPAPI）。保活端固定使用 Minecraft Java 1.20.4（协议 765）；本地客户端版本不受工具限制，但必须为目标服务器支持的 Java 版本，且同一次中继只允许一个客户端。
- 空保活端不等于真实玩家客户端：它不移动、不渲染世界、不回应服务器插件要求、不加载资源包。若服管要求真实玩家行为或禁止挂机/中继，请勿使用。
- 中继在登录前只解析握手与 Login Start；之后不解析、不修改加密内容，也不缓存完整游戏数据包。它不做抗 DPI、混淆、反检测或隐藏流量；不要把本地监听暴露到不可信网络。
- 服务器列表查询使用临时上游 TCP 连接，不消耗账号登录槽位；本地登录客户端使用单账号互斥门，同一时间只允许一个中继客户端。
- 本工具不实现“多账号池”“自动聊天”“自动移动”“绕过封禁”“伪造正版验证”等功能。
- 安装包与主程序均未做代码签名；如 Windows SmartScreen 提示未知发布者，请先核对 Release 页面 SHA-256。安装包默认按当前用户安装，不写入系统级目录。

## 更新记录

- **v1.1.0**：本地中继不再把客户端限制为协议 765；按协议年代解析 Login Start（旧版仅用户名、1.19.3–1.20.1 可选 UUID、1.20.2+ 用户名+UUID）并在校验后原样转发；支持 1.20.5+ Transfer intent（`next_state=3`）；已验证协议 774（1.21.11）客户端可到达 Encryption Request 并完成自动化中继测试；保活端仍为 1.20.4/765；GUI 文案与安装包更新。
- **v1.0.0**：初版，包含 Microsoft 设备代码认证、DPAPI 令牌存储、1.20.4 保活、本地中继、GUI、安装包。

## 作者与 AI 生成声明

- **制作者 / 发布者**：waaous（GitHub：<https://github.com/waaous>）
- **AI 生成**：本项目的源代码、测试、构建脚本与文档由 AI 编码助手（DeepSeek Harness，模型 `deepseek-flash`）生成；waaous 提出需求并负责审核、运行验证与发布决策。
- **项目地址**：<https://github.com/waaous/mc-session-relay>
- **完整声明**：[AI_GENERATED.md](AI_GENERATED.md)

## 许可证

本项目采用 [MIT License](LICENSE) 开源，版权归 waaous 所有（Copyright © 2026 waaous）。
