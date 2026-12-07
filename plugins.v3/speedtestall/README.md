# 全能测速（SpeedTestAll）

MoviePilot V3 插件。对五个公开测速节点执行延迟与下载速率测量，汇总后通过系统通知推送。

## 内置节点

| 节点 ID | 名称 | 测速通道 |
|---|---|---|
| `ustc` | 科技大学 | 中国科学技术大学测速站（LibreSpeed） |
| `ikuai` | 爱快官方 | 爱快官方线路测速同款 speedtest.net 通道 |
| `speedtestnet` | 测速网 | speedtest.net 公共服务器列表 |
| `neu` | 东北大学 | 东北大学网络测速站（LibreSpeed） |
| `nju` | 南京大学 | 南京大学校园网测速站（LibreSpeed） |

每个节点分别测两项：

- **延迟**：对节点首页发起一次 HTTP 请求并计时（ms）。
- **下载**：LibreSpeed 节点流式读取 `garbage.php`；Ookla 类节点先从 `speedtest.net/api/js/servers` 取近端服务器，再将 `upload.php` 替换为 `download.php` 流式采样。按 `采样字节 × 8 ÷ 耗时 ÷ 1e6` 计算 Mbps。

单节点失败会记录错误并继续测下一个节点，不会中断整轮任务。

## 安装

插件源地址填仓库地址（不要填 raw 链接）：

```
https://github.com/hmily91/MoviePilot-Plugins
```

在插件市场安装 `全能测速`，启用并保存配置。

## 配置

- **启用插件**：控制 Cron 定时任务是否注册；关闭后仍可手动运行。
- **Cron 定时表达式**：5 段，默认 `0 8 * * *`（每天 08:00）。
- **参与测速的节点**：多选，默认全选 5 个节点。
- **单节点下载采样秒数**：默认 5 秒，范围 1–30。
- **单请求超时秒数**：默认 10 秒，范围 3–60。
- **推送测速结果通知**：默认开启，使用 MoviePilot 原生「插件」通知类型。

## 立即运行一次

配置页底部有「立即运行一次」按钮。点击后调用插件 API `POST /plugin/SpeedTestAll/run`（登录 token 鉴权），完成后弹出回执，结果同时写入通知与插件日志。

也可直接调用接口：

```
POST http://<MoviePilot>:3000/api/v1/plugin/SpeedTestAll/run
X-API-KEY: <你的 API Key>
```

最近一次报告保存在插件数据中，键名 `speedtestall_last_report`。

## 备注

- 插件仅使用 Python 标准库，不引入第三方依赖。
- 测速结果受本地网络、代理与节点负载影响；节点不可达时会显示具体错误。
- 从旧版本升级含 `get_api()` 改动的插件后，需要重载插件或重启 MoviePilot，动态路由才会刷新。
