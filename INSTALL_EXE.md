# Attention Time OS — Windows 安装（.exe 版）

> 状态（2026-12-06）：安装程序已写好并通过本地检查，但 GitHub 仓库尚未建好，
> Release 也还没发布，所以下面这个下载链接目前还打不开。仓库建好、构建跑通后，
> 这个文件里的链接就是最终链接，不用再改步骤。

## 一、这是什么

`AttentionTimeSetup.exe` 是一个图形界面的安装程序（约几十 MB，里面已经打包好
了计时服务 `AttentionTimeAgent.exe`、倒计时/锁屏界面 `AttentionTimeOverlay.exe`
和 NSSM 服务工具）。家长在查理的 Windows 笔记本上双击它、回答几个问题，
电脑就装好并开始按每天额度计时了。

**不需要的东西：** 不用装 Python，不用开 PowerShell，不用自己装 NSSM，
不用手动改注册表或任务计划。

**先要准备好的东西（安装前就要有）：**
1. Cloudflare Worker 已部署（见 `cloudflare/README.md`），拿到 Worker 网址和
   设备 Token。安装程序会问你要这两样，它不会自己生成。
2. 查理的 Windows 用户名、家长管理员用户名。查理必须是标准用户，
   不能是管理员（安装程序会检查，不通过就拒绝安装）。
3. 一个家长 PIN（4–8 位数字），安装时现设现用，只存哈希值。

## 二、安装步骤（家长在 Windows 笔记本上操作）

1. 下载安装程序：
   [AttentionTimeSetup.exe](https://github.com/auxiaojun/attention-time-os/releases/download/v0.1-windows/AttentionTimeSetup.exe)
   （Release v0.1-windows 的附件；也可以打开
   https://github.com/auxiaojun/attention-time-os/releases/tag/v0.1-windows
   下载。）
2. 找到下载好的 `AttentionTimeSetup.exe`，**右键 → 以管理员身份运行**。
   - 程序没有微软签名，Windows 会弹 SmartScreen 警告（“Windows 已保护你的电脑”）。
     这是正常的：点 **更多信息 → 仍要运行**。
   - 接着会弹 UAC（“你要允许此应用对你的设备进行更改吗？”），点 **是**。
3. 在窗口里填 5 项（设备 Token 是第 4 项，安装时才需要）：
   - 查理的 Windows 用户名（例如 `charlie`）——只是初始值，以后改名不用重装，在家长面板“账号设置”里改，约 60 秒生效，剩余额度不变
   - 家长管理员用户名（例如 `xiaojun`）——同样只是初始值，可在面板里改，还能加到多个超级管理员用户名（英文逗号隔开）
   - Worker 网址（例如 `https://attention-time-os.<你的子域>.workers.dev`）
   - 设备 Token（粘贴，输入时不显示）
   - 家长 PIN（4–8 位数字，只有家长知道）
   - 安装位置默认 `C:\Program Files\AttentionTimeOS`，一般不用改。
4. 点 **安装**，等日志走完，看到“安装完成”就好了。安装程序会：
   - 检查查理不是管理员；
   - 把三个程序复制到安装目录；
   - 写 `config.json`（只有 SYSTEM 和管理员能读，家长 PIN 只存哈希）；
   - 装好 `AttentionTimeOS` 服务（SYSTEM 身份，开机自启）并启动；
   - 建好登录时自动启动的倒计时任务。
5. 用查理账号登录一次，确认右下角出现倒计时（“剩余 1:30:00”这样）。

## 三、安装后必须在真机上验证（不要跳过）

按 `TESTING.md` 的清单逐项核对，重点是这几条：
1. 家长面板里的剩余额度和笔记本上的倒计时一致。
2. 查理账号到点后自动锁屏；查理用自己的 PIN 解开后 1–2 秒内又锁回去。
3. 你切到自己账号用电脑，不扣查理的时间；切回来他还是锁着的。
4. 熄屏听 LX Music 不扣时间；只把亮度调到 0（屏幕还亮着）照样扣时间；
   外接显示器还亮着也照样扣时间。
5. 断网后继续计时，离线额度用完就锁；联网后用量对得上。
6. 改系统时间不管用（计时用的是单调时钟）。

## 四、卸载

- 再打开 `AttentionTimeSetup.exe`（也要管理员身份），点 **卸载**。
  勾选“卸载时同时删除本地配置”会连 `config.json` 一起删掉；
  不勾的话重装时 PIN 和 Token 还在。
- 也可以用原来 `windows-agent/uninstall.ps1`（管理员 PowerShell）。
- 注意：卸载只删本机服务和本地文件，Cloudflare D1 里的用量历史不动；
  卸载后请重启一次电脑，清掉内存里的锁定状态。

## 五、诚实说明（限制）

- **exe 没有签名。** 每次运行都会有 SmartScreen 警告，要点“更多信息 → 仍要运行”。
  这不是病毒，是因为没花钱买代码签名证书（一年几百美元）。介意的话可以先
  把文件发给 Windows Defender 扫一遍再运行。
- **安装程序不会帮你部署 Cloudflare。** Worker 网址和设备 Token 必须先按
  `cloudflare/README.md` 部署好再来安装，否则服务启动后连不上，倒计时不会走。
- **第一阶段没有浏览器标签页检测、没有 Windows 课件豁免。** 查理账号亮屏的
  所有时间都算，包括浏览器后台播 YouTube、浏览器里的网课（Windows 课件豁免
  是 1.1 版的事；iPad 的课件豁免另做）。
- **家长 PIN 忘了没有“找回”，但不用重装。** 忘了的话直接登录家长面板
  （面板密码和 PIN 是两回事），在“修改家长 PIN”卡片里设个新 PIN，
  约 60 秒后电脑上就生效，旧 PIN 随即失效。重装也能设新 PIN，但已经
  不再是唯一办法。平时要改 PIN 也是在面板里改，不用重装。
