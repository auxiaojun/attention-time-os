// Attention Time OS — 家长面板配置
// Worker 部署好之后，把 Worker 地址填进下面这一行，然后重新部署本面板。
// 部署 Worker 的步骤见 ../cloudflare/README.md；Worker 没部署好之前这里留空，
// 面板登录时会明确提示“后端还没部署”，而不是报看不懂的错误。
// 注意：这里只放 Worker 地址（公开的 API 地址），绝不要放任何密码/Token。
window.ATO_CONFIG = {
  workerUrl: ""
};
