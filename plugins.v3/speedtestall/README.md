# 全能测速（SpeedTestAll）v1.3.0

MoviePilot V3 插件。测量**延迟 / 下载 / 上传**速率，支持 **IPv4 / IPv6 双栈**；v1.3.0 新增**爱快路由节点**，直接读取爱快自己测出的线路速率（含丢包率）。节点不可达或被测速服务器限速时自动切换通道，结果通过系统通知推送。

## 内置节点

| 节点 ID | 名称 | 主通道 | 不可达/限速时回落 |
|---|---|---|---|
| `ikuai_router` | 爱快路由（实测线路） | **爱快 v4 API** 读取 `wans_stat_history`（路由自身线路测速结果） | —（读取失败时在报告中标注错误） |
| `ustc` | 科技大学 | LibreSpeed `backend/garbage.php` + `backend/empty.php`，IPv6 走 `test6.ustc.edu.cn` | Cloudflare → speedtest.net |
| `ikuai` | 爱快官方 | speedtest.net 近端服务器（Ookla 通道） | 低于 1 Mbps 时改用 Cloudflare 重测 |
| `speedtestnet` | 测速网 | speedtest.net 近端服务器 | 低于 1 Mbps 时改用 Cloudflare 重测 |
| `neu` | 东北大学 | LibreSpeed `garbage.php` + `empty.php` | Cloudflare → speedtest.net |
| `nju` | 南京大学 | LibreSpeed `garbage.php` + `empty.php` | Cloudflare → speedtest.net |
| `cloudflare` | Cloudflare 出口 | `speed.cloudflare.com/__down` / `__up`，原生 IPv6 | — |

单节点失败不影响其它节点。报告的 `via` 字段标明**实际使用的测速通道**，回落时会同时保留原始错误原因。

## 爱快路由节点（v1.3.0 新增）

这个节点**不由插件发包测速**，而是直接调用爱快路由的 API，把它自己持续测出的线路结果取回来显示并推送：

- 接口：`GET {ikuai_url}/api/v4.0/monitoring/interfaces-traffic`
- 鉴权：`Authorization: Bearer {ikuai_token}`
- 数据源：`results.wans_stat_history`，爱快每 5 分钟写入一条，取最新的 `wan1` 记录（无则取 `all`）
- 字段映射：`max_download` → 下载、`max_upload` → 上传、`avg_rtt` → 延迟、`drop_rate` → 丢包；同时保留 avg/max 四个值
- 自签证书：该节点自动关闭证书校验，且走内网直连，不受「使用系统代理」开关影响

配置方法：在插件配置页填写「爱快路由地址」（默认 `https://192.168.31.1`）与「爱快 API Token」。Token 在爱快后台「系统设置 → API Token」生成，**源码与配置 schema 均不内置任何 Token，必须由使用者自行填写**；未填写时该节点会给出明确提示。

**为什么这样设计**：爱快 v4 开放 API 没有提供「立即触发一次测速」的写接口（UI 上的「线路测速」按钮走的是内部协议），但读取线路监测历史的接口是开放的。这些数值由路由器从 WAN 口实测得出，比插件从 NAS 容器内发包更接近真实出口线路质量，也不受容器网络限速影响。报告中的采样时间即该条记录的真实时间，不是插件运行时间。

## 为什么之前测速失败或速率只有 0.4 Mbps

- **端点路径错**：科技大学把 LibreSpeed 后端放在 `backend/` 子目录，旧实现请求根目录 `garbage.php` → 404；Ookla 下载端点是 `/speedtest/download?size=…`（无 `.php`），旧实现用 `download.php` → 404。
- **代理干扰**：宿主机 `HTTP_PROXY/HTTPS_PROXY` 被标准库自动读取，代理转发导致 403/超时。现在默认绕过系统代理。
- **校园站点不可达**：东北大学经常超时，南京大学返回反爬挑战页（`.within.website`）；插件会检测 HTML 响应，不算作测速数据。
- **Ookla 近端服务器限速**：speedtest.net 返回的近端服务器在国内部分线路实测 2 MB 要 28 秒（约 0.6 Mbps）。v1.2.0 在速率低于 1 Mbps 时改用 Cloudflare 出口重测。

## 测量方式

- **爱快路由**：读取 `/api/v4.0/monitoring/interfaces-traffic` 的 `wans_stat_history`，取最新 wan1 记录（峰值下载/上传、平均 RTT、丢包率）。
- **延迟**：LibreSpeed 请求 `empty.php`；Ookla 请求 `latency.txt`；Cloudflare 请求 `__down?bytes=0`。
- **下载**：流式读取直到采样时长结束，换算 Mbps。
- **上传**：POST 固定 payload 并独立计时。

## 通知与「立即运行一次」

配置页「立即运行一次」按钮通过 `POST /plugin/SpeedTestAll/run` 触发，Cron 由宿主调度器注册。两种入口执行同一套逻辑，完成后统一推送「全能测速 · 测速报告」通知，包含每个节点的延迟、下载、上传；爱快节点额外给出均值与丢包率。

## 配置

| 字段 | 说明 |
|---|---|
| `ikuai_url` | 爱快后台地址，默认 `https://192.168.31.1` |
| `ikuai_token` | 爱快 API Token（后台「系统设置 → API Token」生成），用于读取线路测速历史 |
| `nodes` | 参与测速的节点，多选；留空按全选处理 |
| `duration` / `timeout` | 单节点采样秒数 / 单请求超时秒数 |
| `ip_stack` | `auto` / `ipv4` / `ipv6` |
| `notify` / `fallback` / `measure_upload` / `use_proxy` | 通知、回落、上传测速、系统代理开关 |
