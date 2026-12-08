# 两市研究与模拟组合看板

公开站点：https://geneelias.github.io/Sequoia-X/

## 当前公开内容

经用户明确授权，公开页面展示真实模拟组合的观察池、持仓、成交记录、历史估值和周收益。严格价值组合与量价实验组合分别展示，两市币种分别核算。

公开看板从加密状态生成字段白名单中的 JSON 和静态页面。账本数据库、加密密钥、Webhook 和内部财务材料通过原有加密状态保存。

## 本地真实快照

```bash
.venv/bin/python -m sequoia_x.reporting.dashboard
```

只读当前本地报告/账本，输出 reports/dashboard/index.html。GitHub已接管后，旧云端副本可能过期，不把它当成最新生产账本。

## 无示例的公开页面

```bash
python -m sequoia_x.reporting.dashboard --public-empty --output _site
```

此模式不读取真实报告、数据库、.env或密钥，不生成虚构记录。两市切换、搜索、排序和图表控件保留，但没有已公开数据时均显示空状态。页面没有CDN或外部API请求。

发布工作流为 `.github/workflows/dashboard-pages.yml`，支持手动发布，并在研究任务成功完成后自动更新。仓库变量 `SEQUOIA_DASHBOARD_PUBLIC=true` 启用授权公开的数据发布。

站点使用 GitHub Actions 发布到 Pages，构建产物只有 `index.html`、`dashboard.json` 和 `.nojekyll`。发布完成后，核对 Pages 状态和实际 HTTP 页面内容。

## 飞书与后台

飞书消息入口名称为“打开看板”，不再含演示字样。已发送的历史消息不会被这次网页更新自动修改。

选股、模拟记账、周复盘由 GitHub Actions 运行。Pages 展示最近一次发布的静态快照，页面标注报告日期与生成时间。

本次授权范围为模拟组合数据，后续增加其他公开字段时应确认数据范围。
