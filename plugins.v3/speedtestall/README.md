# 全能测速（SpeedTestAll）v1.1.0

MoviePilot V3 插件。对五个公开测速节点执行**延迟 / 下载 / 上传**测量，支持 **IPv4 / IPv6 双栈**，汇总后通过系统通知推送。

## 内置节点

| 节点 ID | 名称 | 测速通道 | 不可达时回落 |
|---|---|---|---|
| `ustc` | 科技大学 | LibreSpeed 后端 `backend/garbage.php` / `backend/empty.php`，IPv6 走 `test6.ustc.edu.cn` | 是 |
| `ikuai` | 爱快官方 | speedtest.net 近端服务器（与爱快官方测速同款 Ookla 通道） | 否 |
| `speedtestnet` | 测速网 | speedtest.net 近端服务器 | 否 |
| `neu` | 东北大学 | LibreSpeed `garbage.php` / `empty.php` | 是 |
| `nju` | 南京大学 | LibreSpeed `garbage.php` / `empty.php` | 是 |

单节点失败不影响其它节点。校园站点返回的端点路径经常迁移，插件对每个节点按优先级探测多个候选路径；仍不可达时按配置回落到 speedtest.net 近端服务器，并在报告里用 `via` 字段标注真实测速通道。

## 测量方式与此前的失败原因

- **延迟**：LibreSpeed 节点请求 `empty.php`；Ookla 节点请求 `latency.txt`。
- **下载**：LibreSpeed 流式读取 `garbage.php?ckSize=20`；Ookla 使用 `download?nocache=…&size=10000000`（此前误用 `download.php`，返回 404）。
- **上传**：向 `empty.php`（LibreSpeed）或 `upload.php`（Ookla）POST 512 KB 数据块并计时。
- 带宽 = `采样字节 × 8 ÷ 耗时 ÷ 1e6` Mbps；下载与上传各自独立计时。

v1.0.0 大面积失败的原因：

1. 科技大学把 LibreSpeed 后端放在 `backend/` 子目录，旧实现请求根目录 `garbage.php` 得到 404；
2. Ookla 下载端点是 `/speedtest/download?size=…`，旧实现用 `download.php` 得到 404；
3. 宿主机的 `HTTP_PROXY` / `HTTPS_PROXY` 会被标准库自动读取，代理转发导致 403 / 超时。v1.1.0 默认绕过系统代理，需要时可手动开启；
4. 部分校园站点本身不可达或返回反爬挑战页，旧实现直接记为失败。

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
- **单节点采样秒数**：默认 5 秒，范围 1–30；下载和上传分别采样该时长。
- **单请求超时秒数**：默认 10 秒，范围 3–60。
- **IP 协议栈**：`auto`（IPv4 优先、失败回落 IPv6）/ `ipv4` / `ipv6`。选 `ipv6` 时科技大学自动使用 `test6.ustc.edu.cn`；报告会记录本次出口 IP 与实际使用的栈。
- **测上传速率**：默认开启。
- **节点不可达时自动回落**：默认开启，使用 speedtest.net 近端服务器并在结果中标注。
- **使用系统代理**：默认关闭。仅当宿主机必须经代理出网时开启。
- **推送测速结果通知**：默认开启，使用 MoviePilot 原生「插件」通知类型。

## 立即运行一次

配置页底部有「立即运行一次」按钮。点击后调用插件 API `POST /plugin/SpeedTestAll/run`（登录 token 鉴权），完成后弹出回执，结果同时写入通知与插件日志。

也可直接调用接口：

```
POST http://<MoviePilot>:3000/api/v1/plugin/SpeedTestAll/run
X-API-KEY: <你的 API Key>
```

最近一次报告保存在插件数据的 `speedtestall_last_report` 键中，含 `time`、`duration`、`ip_stack`、`public_ip`、`measure_upload` 与逐节点 `results`（每条含 `ping_ms`、`download_mbps`、`upload_mbps`、`ip_stack`、`via`、`error`）。

## 备注

- 插件仅使用 Python 标准库，不引入第三方依赖。
- 测速结果受本地网络、容器网络模式与节点负载影响；节点不可达时报告里会给出具体错误。
- 从旧版本升级含 `get_api()` 或配置项改动的插件后，需要重载插件或重启 MoviePilot，动态路由与配置表单才会刷新。
