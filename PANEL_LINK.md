# 家长面板 — 公开链接（Windows Phase 1）

## 链接

**https://attention-time-os-panel.vercel.app/**

打开就是登录页，不用装任何东西，手机和电脑浏览器都能开。

（注意：每次重新部署会产生一个新的部署专属网址；上面这个项目域名永远指向最新版。不要收藏某一次部署的专属网址，例如 `attention-time-os-panel-aocti6o9r-….vercel.app`，它会停留在旧版。）

## 怎么登录

- 用户名：`parent`（固定，已经填好了，不用改）
- 密码：部署 Worker 时创建的家长密码（见下面“密码从哪来”）

密码只存在本次会话（sessionStorage），关闭标签页即清除，不会写进任何文件。

## 密码从哪来 — 现在还没设置

**这个密码现在还没有。** 它不是面板自带的，也不是我随便定的，要等 Worker 部署好那一步才产生：

1. 按 `cloudflare/README.md` 部署 Worker + D1（需要一个免费 Cloudflare 账号）。
2. 部署时用命令生成两个密码：一个给家长（就是这个面板的登录密码），一个给 Windows 电脑（装机时用）。
3. 把家长密码算成 SHA-256 哈希写进 D1 的 `families` 表（README 里有完整命令）。
4. 把 Worker 地址填进面板的 `parent-panel/config.js` 里的 `workerUrl`，再运行一次 `parent-panel/deploy-panel.py` 重新部署面板。

完成这 4 步之后，用用户名 `parent` + 那个家长密码就能登录面板，看到今日剩余时间、各设备用量、加减时间、锁定等功能。

## 现在能做什么 / 不能做什么

能做（已验证）：
- 打开链接，看到用户名 `parent` + 密码登录框。
- 没部署 Worker 时，页面会明确提示“后端还没部署，登录会失败 — 先按 cloudflare/README.md 部署 Worker”，不会报看不懂的错误。

不能做（要等 Worker 部署好）：
- 登录本身。点登录会提示后端还没部署，因为 Worker 地址还是空的，密码也还没创建。
- 剩余时间、加减时间、锁定、用量统计——这些都要连上 Worker 才能用。

**不要现在试登录**，一定会失败，这是预期的，不是面板坏了。

## 改用户名（不用重装）

面板里新增了“账号设置”卡片：查理用户名填一个，超级管理员用户名可填多个、用英文逗号隔开（例如 `xiaojun, hui`）。

- 点“保存账号设置”后，电脑约 60 秒内生效（下次同步时），不用重装、不用重启服务。
- 改名不会清零当天的剩余额度：额度是按家庭算的，不是按用户名算的。
- 改了查理用户名之后，旧用户名不再计时，新用户名开始计时。
- 电脑断网时改名不会马上生效，等它联网第一次同步后才生效；断网期间电脑继续用上次记住的用户名计时。

## 改家长 PIN（不用重装）

面板里新增了“修改家长 PIN”卡片：新 PIN 输两遍（4–8 位数字），点“保存新 PIN”。

- 点保存后，电脑约 60 秒内生效（下次同步时），旧 PIN 随即失效，剩余额度不变。
- 出于安全，当前 PIN 无法显示也无法找回 — 忘了 PIN 就在这里设个新的（登录面板不需要 PIN，只需要面板密码）。
- PIN 只用来在查理的电脑上解锁 / 进入家长模式；面板登录用的是另一个家长密码，两者互不影响。

## 以后怎么改密码

密码没有存在面板文件里，改密码不用动面板：

1. 生成一个新密码（例如 `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`）。
2. 算出它的 SHA-256 哈希：`printf '<新密码>' | sha256sum`。
3. 更新 D1 里的哈希：
   ```sql
   wrangler d1 execute attention-time-os --command="UPDATE families SET parent_token_hash='<新密码的SHA-256哈希>' WHERE id='family-1';"
   ```
4. 旧密码立即失效，Windows 电脑的设备密码不受影响（那是另一行 `devices` 表里的 `device_token_hash`）。

## 技术说明

- 面板是纯静态站（`index.html` + `config.js`），部署在 Vercel 的 `attention-time-os-panel` 项目（`prj_HIIOKojFIsoQCfsXVdMjw5eOiv1C`）。
- Worker 地址不写死在页面里，来自 `config.js` 的 `window.ATO_CONFIG.workerUrl`，所以家长永远不用自己填网址。
- 登录时面板用 `GET /parent/status` + 请求头 `X-Parent-Token: <密码>` 向 Worker 验证；密码只放请求头和 sessionStorage。
- 项目默认带的 Vercel Authentication（打开链接先要 Vercel 登录）已关掉，否则家长打不开链接。
- 重新部署面板：改完 `config.js` 后在 `parent-panel/` 目录运行 `python3 deploy-panel.py`（用已存的 Vercel 凭证，不用再输密钥）。
