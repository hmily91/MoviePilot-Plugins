# 全能测速（SpeedTestAll）v1.2.0

MoviePilot V3 插件。测量**延迟 / 下载 / 上传**速率，支持 **IPv4 / IPv6 双栈**，节点不可达或被测速服务器限速时自动切换通道，结果通过系统通知推送。

## 内置节点

| 节点 ID | 名称 | 主通道 | 不可达/限速时回落 |
|---|---|---|---|
| `ustc` | 科技大学 | LibreSpeed `backend/garbage.php` + `backend/empty.php`，IPv6 走 `test6.ustc.edu.cn` | Cloudflare → speedtest.net |
| `ikuai` | 爱快官方 | speedtest.net 近端服务器（Ookla 通道） | 低于 1 Mbps 时改用 Cloudflare 重测 |
| `speedtestnet` | 测速网 | speedtest.net 近端服务器 | 低于 1 Mbps 时改用 Cloudflare 重测 |
| `neu` | 东北大学 | LibreSpeed `garbage.php` + `empty.php` | Cloudflare → speedtest.net |
| `nju` | 南京大学 | LibreSpeed `garbage.php` + `empty.php` | Cloudflare → speedtest.net |
| `cloudflare` | Cloudflare 出口 | `speed.cloudflare.com/__down` / `__up`，原生 IPv6 | — |

单节点失败不影响其它节点。报告的 `via` 字段标明**实际使用的测速通道**，回落时会同时保留原始错误原因。

## 为什么之前测速失败或速率只有 0.4 Mbps

- **端点路径错**：科技大学把 LibreSpeed 后端放在 `backend/` 子目录，旧实现请求根目录 `garbage.php` → 404；Ookla 下载端点是 `/speedtest/download?size=…`（无 `.php`），旧实现用 `download.php` → 404。
- **代理干扰**：宿主机 `HTTP_PROXY/HTTPS_PROXY` 被标准库自动读取，代理转发导致 403/超时。现在默认绕过系统代理。
- **校园站点不可达**：东北大学经常超时，南京大学返回反爬挑战页（`.within.website`）；插件会检测 HTML 响应，不算作测速数据。
- **Ookla 近端服务器限速**：speedtest.net 返回的 `speedtest.dukekunshan.edu.cn:8080` 在国内部分线路实测 2 MB 要 28 秒（约 0.6 Mbps），这是"测速成功但数值完全不可用"的直接原因。v1.2.0 在速率低于 1 Mbps 时改用 Cloudflare 出口重测（同一环境实测 5 MB / 2.6 秒）。

## 测量方式

- **延迟**：LibreSpeed 请求 `empty.php`；Ookla 请求 `latency.txt`；Cloudflare 请求 `__down?bytes=0`。
- **下载**：流式读取 `garbage.php` / `download?size=` / `__down?bytes=`，按 `字节×8÷耗时÷1e6` 计算 Mbps。
- **上传**：向 `empty.php` / `upload.php` / `__up` POST 数据块独立计时。
- 下载与上传分别采样配置中的秒数。

## 安装

插件源地址填仓库地址（不要填 raw 链接）：

```
https://github.com/hmily91/MoviePilot-Plugins
```

在插件市场安装 `全能测速`，启用并保存配置。

## 配置

- **启用插件**：控制 Cron 定时任务是否注册；关闭后仍可手动运行。
- **Cron 定时表达式**：5 段，默认 `0 8 * * *`。
- **参与测速的节点**：多选，默认全选 6 个节点。想只测真实出口带宽时，建议只选 `cloudflare`。
- **单节点采样秒数**：默认 5 秒，范围 1–30；下载和上传分别计时。
- **单请求超时秒数**：默认 10 秒，范围 3–60。
- **IP 协议栈**：`auto`（IPv4 优先、失败回落 IPv6）/ `ipv4` / `ipv6`。Cloudflare 原生支持 IPv6，报告会记录出口 IP 与 colo。
- **测上传速率**：默认开启。
- **节点不可达时自动回落**：默认开启。
- **使用系统代理**：默认关闭，仅当宿主机必须经代理出网时开启。
- **推送测速结果通知**：默认开启，使用 MoviePilot 原生「插件」通知类型。

## 立即运行一次

配置页底部「立即运行一次」按钮调用 `POST /plugin/SpeedTestAll/run`，也可直接调用：

```
POST http://<MoviePilot>:3000/api/v1/plugin/SpeedTestAll/run
X-API-KEY: <你的 API Key>
```

最近一次报告保存在插件数据中，键名 `speedtestall_last_report`。

## 备注

- 仅使用 Python 标准库，不引入第三方依赖。
- 从旧版本升级含 `get_api()` 改动的插件后，需要重载插件或重启 MoviePilot，动态路由才会刷新。
