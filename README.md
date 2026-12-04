# subq-auto

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

SubQ（`console.subq.ai`）控制台的半自动登录、注册与 API Key 创建工具。

浏览器是**可见的 Google Chrome**：脚本负责填邮箱、读邮件验证码、提交登录、创建并保存 API Key；**只有 reCAPTCHA 需要人点一次**（“I'm not a robot”），不绕过任何人机验证。

> 仅用于你本人拥有或被授权的邮箱与账号；请遵守 SubQ / Auth0 / Microsoft / Apple 的服务条款。使用前请阅读 [免责声明](DISCLAIMER.md)。邮箱服务商以本地 Maildesk 为例，你也可以通过 `--pickup` 接自己的取件服务。

## 工作流程

1. 打开 `console.subq.ai`，跳到 Auth0 登录页；
2. 填入指定邮箱（来自 Maildesk 的 hotmail 账号或 iCloud 隐藏邮箱）；
3. 人在 Chrome 里勾选 reCAPTCHA；
4. 脚本轮询该邮箱的收件箱 / 垃圾邮件，取最新验证码并填入（SubQ 当前为 8 位数字）；
5. 登录成功后从站点 localStorage 读取 Auth0 access token；
6. `GET /v1/organizations` 取组织 ID，带 `X-Organization-Id` 头调 `POST /v1/organization/api-keys` 创建 key；
7. 把 `raw_key` 写入文件（权限 600），并用它请求 `https://api.subq.ai/v1/models` 验证。

## 依赖

- Python 3.9+
- Google Chrome（Playwright 的 `channel="chrome"`）
- Python 包：`playwright`
- 可选：本地 [Maildesk](http://127.0.0.1:7777) 邮件工作台（提供 hotmail / iCloud 隐藏邮箱与读信接口），或自己的取件地址（`--pickup`）

```bash
python3 -m pip install -r requirements.txt
```

## 网页控制台（推荐）

```bash
./console.sh        # http://127.0.0.1:8790
```

页面从 Maildesk 加载 hotmail 账号和 iCloud 隐藏邮箱，支持搜索、翻页与「全部 / iCloud / Hotmail」筛选；选中邮箱后选「登录 / 注册」、点「开始」。

- 注册时点 **「+ iCloud 新邮箱」** 会通过 Maildesk 现建一个隐藏邮箱并自动选中；
- 页面里能看到阶段进度、实时日志、生成结果，可一键复制完整 key；
- 注册模式使用独立浏览器目录 `.profiles/signup-<邮箱>`，不会复用登录态。

## 命令行用法

先确认 Maildesk 在跑：

```bash
curl -s http://127.0.0.1:7777/api/accounts | head -c 200
```

列出可用邮箱：

```bash
./run.sh --list-accounts 20
```

登录并建 key：

```bash
./run.sh --account your-mailbox@example.com
```

注册新账号（密码自动随机生成并记录到 `accounts.txt`）：

```bash
./run.sh --account your-mailbox@example.com --signup
```

用 iCloud 隐藏邮箱注册：

```bash
./run.sh --account alias@icloud.com --signup
```

用 iCloud 现建一个新隐藏邮箱再注册：

```bash
./run.sh --provider icloud --new-alias --signup
```

只打开登录页、不提交，用来检查环境：

```bash
./run.sh --dry-run --account your-mailbox@example.com
```

## 命令行参数

| 参数 | 说明 |
| --- | --- |
| `--account` | Maildesk 里的邮箱（hotmail 或 `@icloud.com`）；不传会列出前 20 个并在终端让你选 |
| `--email` | 同 `--account`（兼容旧用法） |
| `--provider` | `auto`（默认按域名判断）/ `hotmail` / `icloud` |
| `--icloud-account` | iCloud 账号 ID；不传会自动查找 |
| `--new-alias` | 注册时先通过 Maildesk 新建一个 iCloud 隐藏邮箱并改用该地址 |
| `--maildesk` | Maildesk 地址，默认 `http://127.0.0.1:7777` |
| `--list-accounts [N]` | 列出前 N 个可用邮箱后退出，默认 20 |
| `--pickup` | 可选：取件地址；给了就改从取件地址读码 |
| `--password` | 可选：覆盖密码；不传时注册会随机生成，登录会读取 `accounts.txt` 里的记录 |
| `--signup` | 走注册流程 |
| `--key-name` | API key 标签，默认 `cli-<时间>` |
| `--out` | 保存路径，默认 `subq-api-key.txt` |
| `--profile` | Chrome 用户目录，默认 `.profile`（注册模式自动改用 `.profiles/signup-<邮箱>`） |
| `--no-verify` | 不验证新 key 是否可用 |
| `--dry-run` | 只打开登录页截图 |
| `--captcha-timeout` | 等待人工验证的秒数，默认 600 |
| `--mail-timeout` | 等待验证码邮件的秒数，默认 180 |
| `--no-input` | 非交互模式，缺输入直接失败（网页控制台使用） |

## 验证码读取方式

hotmail 走 Maildesk 的 `POST /api/mail`，body：

```json
{"email": "your-mailbox@example.com", "url": "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages?..."}
```

脚本同时查 `inbox` 和 `junkemail`，取 `receivedDateTime` 最新的邮件。登录前先抓一次作为基线，之后只接受新到的邮件，避免误用旧验证码。匹配顺序：发件人/主题含 `subq` → 含 `verification`/`code` → 任意带数字的新邮件。

**验证码长度**：SubQ（Auth0）目前发 **8 位** 数字验证码（例如 `Your verification code is: 12345678`）。脚本按关键词后的完整数字串提取（4–10 位），填入时把输入框的 `name/type/maxlength` 等属性写进日志；提交后会读取 `error-element-*` / `role=alert` 错误提示，失败重试最多 3 次。

iCloud 隐藏邮箱走 Maildesk 的 iCloud 接口（需要 Maildesk 配置好 iCloud Prime）：

```text
GET  /api/icloud/accounts                       # 账号列表（id / email / hasSession / hasImap）
GET  /api/icloud/aliases?account_id=...         # 隐藏邮箱列表
POST /api/icloud/aliases {"account_id": "..."}  # 新建隐藏邮箱
GET  /api/icloud/inbox?account_id=...&alias=... # 收件箱（有 IMAP 时带正文）
GET  /api/icloud/message?account_id=...&uid=...&folder=INBOX
```

只有摘要的邮件会用 `message` 接口补正文（带缓存），基线与匹配逻辑和 hotmail 相同。

## 输出

创建成功的 key 写入 `--out` 指定的文件，默认 `subq-api-key.txt`：

```text
SUBQ_API_KEY=...
SUBQ_API_KEY_NAME=laptop-cli
SUBQ_ACCOUNT_EMAIL=you@example.com
CREATED_AT=2026-01-01T00:00:00+0800
BASE_URL=https://api.subq.ai/v1
```

权限为 600。网页控制台会把 key 存到 `keys/<邮箱>-<时间>.txt`，并在页面里提供「复制完整 key」。

## 账号密码记录

注册时脚本生成 18 位随机密码（`SubQ` + 14 位字母数字，必含大小写和数字），在提交密码前就写入 `accounts.txt`（权限 600）：

```text
email----password----created_at----mode
```

登录遇到密码页时会先读这里同一邮箱的密码；网页控制台的「复制密码」读取的也是这个文件。重复注册同一邮箱会覆盖旧行。

## 目录与登录态

- `.profile/`：登录模式使用的 Chrome 目录。再次运行若仍处于登录状态，会直接建 key；想重新登录就删掉该目录。
- `.profiles/signup-<邮箱>/`：注册模式专用目录，从登出状态开始，避免把 key 建到旧账号上。要完全重新注册，删掉对应目录。
- `shots/`：失败截图。
- `keys/`、`accounts.txt`、`subq-api-key.txt`：本地凭据，已加入 `.gitignore`，不会提交。

## 说明

- 若登录后提示没有账号：加 `--signup`；若控制台返回 `INVITE_REQUIRED` / `EMAIL_NOT_ACCEPTED`，说明该邮箱不在 SubQ 的白名单里。
- Chrome 使用 `no_viewport=True` 启动，窗口由 `--start-maximized` 决定，避免打开时先缩放再最大化造成跳动。
- 本工具不绕过 reCAPTCHA，也不包含任何邮箱、密码或 API Key。

## 免责声明

本工具为个人项目，与 SubQ、Auth0、Microsoft、Apple 均无关联，未获其授权或支持；使用风险与责任限制详见 [DISCLAIMER.md](DISCLAIMER.md)。

## 许可证

[MIT](LICENSE) © 2026 JamesZhaoY
