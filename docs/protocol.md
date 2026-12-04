# subq.ai 登录协议分析

分析对象：`https://console.subq.ai`（SubQ Platform 控制台）与其鉴权服务。
证据来源：控制台前端 bundle `/assets/index-rZ2PZ2YL.js`、`/assets/api-keys-BvYTx_NN.js`，Auth0 OIDC 发现文档，Auth0 登录页 HTML。

## 1. 组件

| 组件 | 地址 |
| --- | --- |
| 控制台 SPA | https://console.subq.ai （Vite + React，路由 `/login`、`/api-keys`、`/onboarding`、`/join/$code`） |
| 鉴权 | Auth0 租户 `https://auth.subq.ai`（OIDC issuer `https://auth.subq.ai/`） |
| 平台 API | `https://platform.api.subq.ai`（前端常量 `jv`） |
| 模型 API | `https://api.subq.ai/v1` |
| 文档 / 试用 | https://docs.subq.ai、https://playground.subq.ai |

## 2. Auth0 客户端配置（bundle 内明文）

```js
domain: "auth.subq.ai"
clientId: "YdT0AVKqV3GCAm4P2kvAYGAglPfP8NMN"
audience: "auth.subq.ai"
redirect_uri: window.location.origin        // https://console.subq.ai
cacheLocation: "localstorage"
useRefreshTokens: true
authorizationParams: { prompt: "select_account" }
```

- 授权码 + PKCE（`code_challenge_method=S256`，challenge 必须 43–128 字符）。
- scope：`openid profile email offline_access`。
- 令牌缓存 key 形如 `@@auth0spajs@@::YdT0AVKqV3GCAm4P2kvAYGAglPfP8NMN::auth.subq.ai::<scope>`。

## 3. 登录流程

1. 打开 `https://auth.subq.ai/authorize?...&response_type=code&code_challenge=...&state=...&nonce=...`
2. 302 到 `/u/login/identifier?state=<opaque>`，页面标题 `Log in | SubQ Console`。
   - 表单 `POST` 当前 URL，字段：`state`、`username`（邮箱）、`captcha`、`js-available`、`webauthn-available`、`is-brave`、`webauthn-platform-available`。
   - 人机验证：**reCAPTCHA v2**，`data-captcha-provider="recaptcha_v2"`，sitekey `6Lfnkj4uAAAAAN56s1FZipRBiB2BWySes7swi4bF`，token 填入隐藏域 `captcha`；页面文案「Select the checkbox to verify you are not a robot.」。
   - 另有 Google（`google-oauth2`）与 Microsoft（`microsoft-entra-id`）社交登录。
3. 提交邮箱后按租户连接类型进入下一步（密码或邮件验证码；租户 OIDC 声明支持 `http://auth0.com/oauth/grant-type/passwordless/otp`，说明密码或邮件 OTP 均可用）。实际分支需用真实邮箱观察。
4. 验证通过后 302 回 `https://console.subq.ai/?code=<code>&state=<state>`（失败时带 `error`/`error_description`）。
5. SPA 调 `POST https://auth.subq.ai/oauth/token`（`grant_type=authorization_code` + `code_verifier`）换取 access/refresh/id token。
6. 之后所有平台请求带 `Authorization: Bearer <access_token>` 调 `https://platform.api.subq.ai/v1/...`。

注册页 `/u/signup/identifier` 同样是「邮箱 + reCAPTCHA」结构；控制台还会返回 `INVITE_REQUIRED`、`EMAIL_NOT_ACCEPTED`、`ACCOUNT_DELETED` 等业务错误（邀请制/白名单）。

## 4. API Key 接口

Base：`https://platform.api.subq.ai`，鉴权同上。

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/v1/organizations` | 当前账号的组织列表，返回 `{"success":true,"data":[{"id","name","role",...}]}`；`id` 即 orgId |
| GET | `/v1/organization/api-keys` | 列表，支持 `cursor`、`limit`、`q`、`status`、`tier`、`key_type` |
| POST | `/v1/organization/api-keys` | 创建，body `{"name": "<标签>"}` + 请求头 `X-Organization-Id: <orgId>`；缺头时返回 400 `orgId: must have required property 'orgId'`。响应含 `raw_key`（仅创建时返回一次） |
| GET | `/v1/organization/api-keys/{id}` | 详情 |
| PUT | `/v1/organization/api-keys/{id}` | 改 `name` |
| DELETE | `/v1/organization/api-keys/{id}` | 吊销 |
| POST | `/v1/organization/api-keys/{id}/rotate` | 轮换 |

前端「API Key Created」弹窗提示：key 只显示一次，需立即复制。

## 5. 自动化边界

- 邮箱提交页有人机验证（reCAPTCHA v2），需要真人在可见浏览器里点一次复选框；不绕过验证。
- 其余步骤（填邮箱、读取验证码、完成认证、创建 key、落盘）可自动化。
