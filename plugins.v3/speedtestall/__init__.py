"""
全能测速（MoviePilot V3 插件）

对 5 个公开测速节点（科技大学 / 爱快官方 / 测速网 / 东北大学 / 南京大学）
逐个测量延迟、下载速率与上传速率，结果写入插件数据，并通过 MoviePilot
原生通知通道推送。支持 IPv4/IPv6 双栈、Cron 定时，以及配置页
「立即运行一次」按钮。

严格遵循 MoviePilot V3 插件合同：
    - 主类继承 app.sdk.plugin._PluginBase，定义在目录的 __init__.py；
    - 定时任务由 get_service() 交给宿主调度器，插件不自建调度线程；
    - 配置走 update_config / get_config，运行状态走 save_data / get_data；
    - 配置页按钮用 props.onclick 字符串函数 + window.MoviePilotAPI.post；
    - get_api() 的 auth 必须是字符串 "bear"，布尔值会静默走 apikey 鉴权；
    - 不依赖第三方包，仅使用 Python 标准库。
"""

from __future__ import annotations

import http.client
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from app.sdk.plugin import _PluginBase

try:
    from app.sdk.logging import logger
except ImportError:  # 纯本地静态检查时的兜底
    import logging

    logger = logging.getLogger("SpeedTestAll")


PLUGIN_ID = "SpeedTestAll"
ICON_URL = (
    "https://raw.githubusercontent.com/hmily91/MoviePilot-Plugins/"
    "main/icons/speedtestall.png"
)
REPORT_DATA_KEY = "speedtestall_last_report"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

# Ookla（speedtest.net）公共服务器发现接口。必须带完整浏览器 UA，
# 简写 UA 会被 CDN 返回 403。
OOKLA_SERVERS_API = (
    "https://www.speedtest.net/api/js/servers"
    "?engine=js&https_functional=true&limit=10"
)

# Cloudflare 的公开测速端点：不需要 API Key，原生支持 IPv6，且不受
# speedtest.net 近端服务器限速影响。作为可靠回落通道和独立可选节点。
CLOUDFLARE_BASE = "https://speed.cloudflare.com/"
CLOUDFLARE_DOWNLOAD_BYTES = 10_000_000
# Ookla 公共服务器在国内某些线路会被压到 0.3~0.6 Mbps，低于该阈值时
# 视为不可用，改用 Cloudflare 通道重新测。
SLOW_MBPS_THRESHOLD = 1.0

# 爱快路由器本地 v4 API。Token 在爱快后台「系统设置 → API Token」生成，
# 由用户在插件配置页自行填写，源码不内置任何凭据；以 Authorization: Bearer
# 传入；设备使用自签证书，需关闭证书校验。
# /monitoring/interfaces-traffic 返回 wans_stat_history：爱快自身持续运行的
# 线路测速结果（avg/max 上下行、RTT、丢包率），每 5 分钟一条。它测的是路由
# 出口本身的线路质量，比插件从 NAS 容器内发包更权威，也不受容器限速影响。
IKUAI_DEFAULT_URL = "https://192.168.31.1"
IKUAI_DEFAULT_TOKEN = ""
IKUAI_TRAFFIC_PATH = "/api/v4.0/monitoring/interfaces-traffic"

# ---------------------------------------------------------------------------
# 内置节点。
#   hosts     : IPv4 / IPv6 两个入口；科技大学有专用 IPv6 域名 test6。
#   protocol  : librespeed 用 garbage.php + empty.php；ookla 用
#               latency.txt + download?size= + upload.php。
#   *_paths   : 按优先级排列的候选路径，逐个探测直到拿到有效数据（校园站点
#               后端路径经常迁移，硬编码单一路径是此前大面积失败的主因）。
#   fallback  : 自身不可达时改用 speedtest.net 近端服务器，结果中标注 via。
# ---------------------------------------------------------------------------
NODES: list[dict[str, Any]] = [
    {
        "id": "ustc",
        "name": "科技大学",
        "protocol": "librespeed",
        "hosts": {
            "ipv4": "http://test.ustc.edu.cn/",
            "ipv6": "http://test6.ustc.edu.cn/",
        },
        "ping_paths": ["backend/empty.php", "empty.php"],
        "download_paths": [
            "backend/garbage.php?ckSize=20",
            "garbage.php?ckSize=20",
        ],
        "upload_paths": ["backend/empty.php", "empty.php"],
        "fallback": True,
    },
    {
        "id": "ikuai",
        "name": "爱快官方",
        "protocol": "ookla",
        "hosts": {
            "ipv4": "https://www.speedtest.net/",
            "ipv6": "https://www.speedtest.net/",
        },
        "fallback": False,
    },
    {
        "id": "speedtestnet",
        "name": "测速网",
        "protocol": "ookla",
        "hosts": {
            "ipv4": "https://www.speedtest.net/",
            "ipv6": "https://www.speedtest.net/",
        },
        "fallback": False,
    },
    {
        "id": "neu",
        "name": "东北大学",
        "protocol": "librespeed",
        "hosts": {
            "ipv4": "https://speed.neu.edu.cn/",
            "ipv6": "https://speed.neu.edu.cn/",
        },
        "ping_paths": ["empty.php", "backend/empty.php", "getIP.php"],
        "download_paths": [
            "garbage.php?ckSize=20",
            "backend/garbage.php?ckSize=20",
        ],
        "upload_paths": ["empty.php", "backend/empty.php"],
        "fallback": True,
    },
    {
        "id": "nju",
        "name": "南京大学",
        "protocol": "librespeed",
        "hosts": {
            "ipv4": "https://test.nju.edu.cn/",
            "ipv6": "https://test.nju.edu.cn/",
        },
        "ping_paths": ["empty.php", "backend/empty.php", "getIP.php"],
        "download_paths": [
            "garbage.php?ckSize=20",
            "backend/garbage.php?ckSize=20",
        ],
        "upload_paths": ["empty.php", "backend/empty.php"],
        "fallback": True,
    },
    {
        "id": "cloudflare",
        "name": "Cloudflare 出口",
        "protocol": "cloudflare",
        "hosts": {
            "ipv4": CLOUDFLARE_BASE,
            "ipv6": CLOUDFLARE_BASE,
        },
        "fallback": False,
    },
    {
        # 直接读取爱快路由自身的线路测速结果，不由插件发包。
        "id": "ikuai_router",
        "name": "爱快路由（实测线路）",
        "protocol": "ikuai_router",
        "hosts": {"ipv4": IKUAI_DEFAULT_URL, "ipv6": IKUAI_DEFAULT_URL},
        "fallback": False,
    },
]

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "cron": "0 8 * * *",
    "nodes": [node["id"] for node in NODES],
    "duration": 5,
    "notify": True,
    "timeout": 10,
    "ip_stack": "auto",
    "use_proxy": False,
    "fallback": True,
    "measure_upload": True,
    "ikuai_url": IKUAI_DEFAULT_URL,
    "ikuai_token": IKUAI_DEFAULT_TOKEN,
}


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value))


def _forced_connection(base: type, family: int | None) -> type:
    """返回一个强制地址族的 http.client 连接类。

    socket.create_connection 没有 family 参数，必须自己用 getaddrinfo 筛选
    地址族并逐个尝试，否则 IPv6 模式会在连接阶段直接报错。
    """

    def _connect(address, timeout=None, source_address=None, **kwargs):
        host, port = address
        last_error: Optional[OSError] = None
        # DNS 偶发失败时重试一次，避免整轮测速因一次解析抖动作废。
        infos: list[Any] = []
        for _ in range(2):
            try:
                infos = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
                break
            except OSError as error:
                last_error = error
        for af, socktype, proto, _canon, sockaddr in infos:
            sock = socket.socket(af, socktype, proto)
            try:
                if timeout is not None:
                    sock.settimeout(timeout)
                if source_address:
                    sock.bind(source_address)
                sock.connect(sockaddr)
                return sock
            except OSError as error:
                sock.close()
                last_error = error
        raise last_error or RuntimeError(f"无法连接 {host}:{port}")

    class _Connection(base):  # type: ignore[misc, valid-type]
        def __init__(self, host: str, port: int | None = None, *args: Any, **kwargs: Any) -> None:
            # 新版 Python 的 HTTPSConnection 构造器不再接受 check_hostname，
            # 证书主机名校验由 SSLContext.check_hostname 负责。
            kwargs.pop("check_hostname", None)
            super().__init__(host, port, *args, **kwargs)
            if family is not None:
                # 实例级覆盖，避免影响进程内其它连接。
                self._create_connection = _connect  # type: ignore[attr-defined]

    return _Connection


class _FamilyHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, family: int | None = None) -> None:
        super().__init__()
        self._family = family

    def http_open(self, req: urllib.request.Request):
        return self.do_open(_forced_connection(http.client.HTTPConnection, self._family), req)


class _FamilyHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, family: int | None = None, context: ssl.SSLContext | None = None) -> None:
        super().__init__(context=context)
        self._family = family
        self._context = context or ssl.create_default_context()

    def https_open(self, req: urllib.request.Request):
        return self.do_open(
            _forced_connection(http.client.HTTPSConnection, self._family),
            req,
            context=self._context,
            check_hostname=self._context.check_hostname,
        )


class SpeedTestAll(_PluginBase):
    """全能测速主类。"""

    plugin_name = "全能测速"
    plugin_desc = (
        "新增爱快路由节点：直接读取爱快实测线路速率（下载/上传/延迟/丢包）并推送；"
        "另含科技大学/测速网/东北大学/南京大学与 Cloudflare 出口，IPv4/IPv6 双栈"
    )
    plugin_icon = ICON_URL
    plugin_version = "1.3.0"
    plugin_author = "hmily"
    author_url = "https://github.com/hmily91/MoviePilot-Plugins"
    plugin_config_prefix = "speedtestall_"
    plugin_order = 60
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = dict(DEFAULTS)
        self._enabled = False
        self._opener_cache: dict[str, Any] = {}
        self._ookla_cache: dict[str, str] = {}

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def init_plugin(self, config: Optional[dict[str, Any]] = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(config or {})
        self._cfg = merged
        self._enabled = bool(merged.get("enabled"))
        self._opener_cache.clear()
        self._ookla_cache.clear()
        logger.info(
            f"【{self.plugin_name}】已加载：启用={self._enabled} "
            f"Cron={merged.get('cron')} 节点={len(merged.get('nodes') or [])} "
            f"时长={merged.get('duration')}s 协议栈={merged.get('ip_stack')} "
            f"上传={merged.get('measure_upload')} 通知={merged.get('notify')}"
        )

    def get_state(self) -> bool:
        return self._enabled

    @staticmethod
    def get_command() -> list[dict[str, Any]]:
        return []

    def get_service(self) -> list[dict[str, Any]]:
        if not self.get_state():
            return []
        try:
            from apscheduler.triggers.cron import CronTrigger

            trigger = CronTrigger.from_crontab(
                _text(self._cfg.get("cron")) or DEFAULTS["cron"]
            )
        except Exception as error:
            logger.error(f"【{self.plugin_name}】Cron 注册失败：{error}")
            return []
        return [
            {
                "id": "SpeedTestAll.Run",
                "name": "全能测速 · 定时测速与推送",
                "trigger": trigger,
                "func": self.run_once,
                "kwargs": {},
            }
        ]

    def stop_service(self) -> None:
        self._enabled = False
        logger.info(f"【{self.plugin_name}】已停止")

    # ------------------------------------------------------------------
    # 配置页 / API
    # ------------------------------------------------------------------

    def _node_options(self) -> list[dict[str, Any]]:
        return [{"title": f"{n['name']}（{n['id']}）", "value": n["id"]} for n in NODES]

    def get_form(self) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        field = lambda model, component, **props: {  # noqa: E731
            "component": component,
            "props": {"model": model, **props},
        }
        row = lambda *cols: {  # noqa: E731
            "component": "VRow",
            "content": [
                {"component": "VCol", "props": {"cols": 12, "md": width}, "content": items}
                for width, items in cols
            ],
        }
        alert = lambda text, kind="info": {  # noqa: E731
            "component": "VAlert",
            "props": {"type": kind, "variant": "tonal", "density": "compact"},
            "text": text,
        }

        # FormRender.vue 只识别 props 里以 on 开头的字符串函数，不认顶层 events。
        onclick = (
            "function(e) { "
            f"window.MoviePilotAPI.post('plugin/{PLUGIN_ID}/run', {{}})"
            ".then(function(r) { "
            "var d = (r && r.data) ? r.data : r; "
            "alert(d && d.message ? d.message : '测速已完成，请查看通知与插件日志'); "
            "})"
            ".catch(function(err) { "
            "console.error(err); "
            "alert('调用失败，请查看浏览器控制台与插件日志'); "
            "}) }"
        )

        form = [
            {
                "component": "VForm",
                "content": [
                    row((12, [alert(
                        "「爱快路由（实测线路）」直接读取爱快路由自身测出的线路速率（下载/上传/延迟/丢包），"
                        "数值来自路由、不经过本机测速；其余节点由插件发包测量。"
                        "校园节点不可达时回落 Cloudflare，via 字段标明真实通道。"
                    )])),
                    row(
                        (6, [field("enabled", "VSwitch", label="启用插件")]),
                        (6, [field("notify", "VSwitch", label="推送测速结果通知")]),
                    ),
                    row(
                        (6, [field("cron", "VTextField", label="Cron 定时表达式",
                                   placeholder="0 8 * * *",
                                   **{"persistent-hint": True,
                                      "hint": "5 段：分 时 日 月 周，默认每天 08:00"})]),
                        (6, [field("duration", "VTextField", label="单节点采样秒数",
                                   placeholder="5",
                                   **{"persistent-hint": True,
                                      "hint": "1-30 秒，下载和上传分别采样该时长"})]),
                    ),
                    row(
                        (6, [field("ip_stack", "VSelect", label="IP 协议栈",
                                   items=[
                                       {"title": "自动（v4 优先，失败回落 v6）", "value": "auto"},
                                       {"title": "仅 IPv4", "value": "ipv4"},
                                       {"title": "仅 IPv6", "value": "ipv6"},
                                   ],
                                   **{"item-title": "title", "item-value": "value",
                                      "persistent-hint": True,
                                      "hint": "科技大学提供 test6 专用 IPv6 节点"})]),
                        (6, [field("timeout", "VTextField", label="单请求超时秒数",
                                   placeholder="10",
                                   **{"persistent-hint": True,
                                      "hint": "3-60 秒，节点不可达时按该秒数跳过"})]),
                    ),
                    row((12, [field("nodes", "VSelect", label="参与测速的节点（多选）",
                                    items=self._node_options(), multiple=True, chips=True,
                                    **{"closable-chips": True, "item-title": "title",
                                       "item-value": "value", "persistent-hint": True,
                                       "hint": "至少保留一个节点；留空时按全选处理"})])),
                    row(
                        (4, [field("measure_upload", "VSwitch", label="测上传速率")]),
                        (4, [field("fallback", "VSwitch", label="节点不可达时自动回落")]),
                        (4, [field("use_proxy", "VSwitch", label="使用系统代理")]),
                    ),
                    row(
                        (6, [field("ikuai_url", "VTextField", label="爱快路由地址",
                                   placeholder=IKUAI_DEFAULT_URL,
                                   **{"persistent-hint": True,
                                      "hint": "爱快后台地址，默认 https://192.168.31.1"})]),
                        (6, [field("ikuai_token", "VTextField", label="爱快 API Token",
                                   placeholder="在爱快后台 系统设置 → API Token 生成",
                                   **{"persistent-hint": True,
                                      "hint": "用于读取线路测速历史，勿泄露"})]),
                    ),
                    row((12, [alert(
                        "「使用系统代理」默认关闭：本机代理会转发测速流量并可能导致 403 或测速失真；"
                        "仅当宿主机必须经代理出网时才开启。爱快节点走内网直连，不受该开关影响。", "warning"
                    )])),
                    row((12, [{
                        "component": "VBtn",
                        "props": {
                            "color": "primary",
                            "variant": "flat",
                            "size": "small",
                            "class": "mr-2 mb-2",
                            "onclick": onclick,
                        },
                        "text": "立即运行一次",
                    }])),
                ],
            },
        ]
        return form, dict(DEFAULTS)

    def get_page(self) -> list[dict[str, Any]]:
        return []

    def get_api(self) -> list[dict[str, Any]]:
        return [
            {
                "path": "/run",
                "endpoint": self.api_run,
                "methods": ["POST"],
                "summary": "立即运行一次测速（延迟/下载/上传）并推送通知",
                # V3 动态路由只把字符串 "bear" 当作登录 token 鉴权；
                # 其它值（含布尔 True）都会落到 apikey 鉴权，前端调用 401。
                "auth": "bear",
            }
        ]

    # ------------------------------------------------------------------
    # HTTP 传输层
    # ------------------------------------------------------------------

    def _log(self, message: str) -> None:
        logger.info(f"【{self.plugin_name}】{message}")

    def _opener(self, stack: str, insecure: bool = False):
        # 爱快是内网自签证书，单独用不校验证书的 opener；公网节点仍严格校验。
        key = f"{stack}:{'insecure' if insecure else 'secure'}"
        if key not in self._opener_cache:
            family = {
                "ipv4": socket.AF_INET,
                "ipv6": socket.AF_INET6,
            }.get(stack)
            proxies = None if self._cfg.get("use_proxy") else {}
            context = ssl._create_unverified_context() if insecure else None
            handlers: list[Any] = [
                urllib.request.ProxyHandler(proxies),
                _FamilyHTTPHandler(family),
                _FamilyHTTPSHandler(family, context=context),
            ]
            self._opener_cache[key] = urllib.request.build_opener(*handlers)
        return self._opener_cache[key]

    def _request(
        self,
        url: str,
        stack: str = "auto",
        timeout: int = 10,
        data: Optional[bytes] = None,
        method: Optional[str] = None,
        headers: Optional[dict[str, str]] = None,
        insecure: bool = False,
    ):
        final_headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}
        final_headers.update(headers or {})
        req = urllib.request.Request(url, data=data, headers=final_headers, method=method)
        return self._opener(stack, insecure=insecure).open(req, timeout=timeout)

    def _stacks(self) -> list[str]:
        selected = _text(self._cfg.get("ip_stack")) or "auto"
        if selected == "ipv6":
            return ["ipv6"]
        if selected == "ipv4":
            return ["ipv4"]
        # auto：v4 优先，v6 兜底；两个栈都试过后才判定节点不可达。
        return ["auto", "ipv6"]

    @staticmethod
    def _is_html(body: bytes) -> bool:
        head = body[:256].lstrip().lower()
        return head.startswith((b"<!doctype", b"<html", b"<head")) or b"not a bot" in head

    def _public_ip(self, stack: str, timeout: int) -> str:
        # ipify 偶发不可达，改用 Cloudflare trace 兜底（同时给出出口 colo）。
        for url in ("https://api64.ipify.org?format=json", CLOUDFLARE_BASE + "cdn-cgi/trace"):
            try:
                with self._request(url, stack=stack, timeout=min(timeout, 6)) as response:
                    body = response.read(4096).decode("utf-8", "ignore")
                if "ipify" in url:
                    return str(json.loads(body).get("ip", ""))
                fields = dict(
                    line.split("=", 1) for line in body.splitlines() if "=" in line
                )
                colo = fields.get("colo", "")
                return f"{fields.get('ip', '')} ({colo})" if colo else fields.get("ip", "")
            except Exception:
                continue
        return ""

    # ------------------------------------------------------------------
    # 协议实现
    # ------------------------------------------------------------------

    def _measure_ikuai(self, stack: str, timeout: int) -> dict[str, Any]:
        """读取爱快路由自身的线路测速历史，返回统一结构。

        爱快 v4 API 没有开放「立即测速」的写接口（UI 上按钮走内部通道），
        但 /monitoring/interfaces-traffic 暴露了它持续测出的 wans_stat_history，
        每 5 分钟一条，含 avg/max 上下行、RTT 与丢包率。取最新一条 wan1 记录
        （无 wan1 时退而取 all），即为路由当前实测的线路质量。
        """
        base = _text(self._cfg.get("ikuai_url")) or IKUAI_DEFAULT_URL
        token = _text(self._cfg.get("ikuai_token")) or IKUAI_DEFAULT_TOKEN
        if not token:
            raise RuntimeError("未配置爱快 API Token，请在插件配置页填写")
        url = base.rstrip("/") + IKUAI_TRAFFIC_PATH
        with self._request(
            url,
            stack=stack,
            timeout=max(timeout, 10),
            headers={
                "Authorization": "Bearer " + token,
                "Accept": "application/json",
            },
            insecure=True,
        ) as response:
            raw = response.read(2_000_000)
        if self._is_html(raw):
            raise RuntimeError("爱快返回了登录页而非 API 数据，请检查 Token")
        body = raw.decode("utf-8", "ignore")
        payload = json.loads(body)
        if payload.get("code") not in (0, 20000):
            raise RuntimeError(
                f"爱快 API 错误 {payload.get('code')}: {payload.get('message')}"
            )
        rows = (((payload.get("results") or {}).get("wans_stat_history")) or [])
        if not rows:
            raise RuntimeError("爱快暂无线路测速记录，请先在路由 UI 开启线路监控")
        # 同一个 timestamp 会有 all / wan1 / wan2 多行，优先取实际拨号的 wan1。
        latest_ts = max(int(row.get("timestamp") or 0) for row in rows)
        same_ts = [row for row in rows if int(row.get("timestamp") or 0) == latest_ts]
        chosen = next(
            (row for row in same_ts if str(row.get("interface")) == "wan1"),
            None,
        ) or next(
            (row for row in same_ts if str(row.get("interface")) == "all"),
            same_ts[0],
        )

        def _number(key: str) -> Optional[float]:
            try:
                value = float(str(chosen.get(key, "")).strip())
                return round(value, 2)
            except (TypeError, ValueError):
                return None

        avg_down = _number("avg_download")
        max_down = _number("max_download")
        avg_up = _number("avg_upload")
        max_up = _number("max_upload")
        rtt = _number("avg_rtt")
        loss = _number("drop_rate")
        # 优先用峰值速率作为「实测线路速率」，与爱快 UI 展示口径一致；
        # 峰值缺失时退回均值。
        download = max_down if max_down is not None else avg_down
        upload = max_up if max_up is not None else avg_up
        if download is None:
            raise RuntimeError("爱快测速记录中没有有效下载速率")
        stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(latest_ts))
        return {
            "ping_ms": rtt,
            "download_mbps": download,
            "upload_mbps": upload,
            "avg_download_mbps": avg_down,
            "avg_upload_mbps": avg_up,
            "max_download_mbps": max_down,
            "max_upload_mbps": max_up,
            "loss_rate": loss,
            "measured_at": stamp,
            "wan": str(chosen.get("interface") or ""),
            "via": f"爱快路由实测（{stamp}，{chosen.get('interface')}）",
        }

    def _ookla_base(self, stack: str, timeout: int) -> str:
        """取一台**当前可用**的 speedtest.net 近端服务器基址。

        服务器列表里靠前的节点经常临时不可达，只取第一台会让整轮测速失败；
        这里用 latency.txt 做快速探活，命中后缓存给同轮其它节点复用。
        """
        cached = self._ookla_cache.get(stack)
        if cached:
            return cached
        with self._request(
            OOKLA_SERVERS_API,
            stack=stack,
            timeout=timeout,
            headers={"Referer": "https://www.speedtest.net/"},
        ) as response:
            servers = json.loads(response.read().decode("utf-8", "ignore"))
        if not servers:
            raise RuntimeError("未获取到 speedtest.net 服务器地址")
        bases: list[str] = []
        for server in servers:
            url = str(server.get("url") or "").rstrip("/")
            if not url:
                continue
            if url.endswith("upload.php"):
                url = url[: -len("upload.php")]
            if url not in bases:
                bases.append(url)
        last_error: Optional[Exception] = None
        for base in bases[:10]:
            try:
                with self._request(
                    f"{base}latency.txt?x={int(time.time() * 1000)}",
                    stack=stack,
                    timeout=min(timeout, 6),
                ) as response:
                    response.read(64)
                self._ookla_cache[stack] = base
                return base
            except Exception as error:
                last_error = error
        raise RuntimeError(f"没有可用的 speedtest.net 服务器：{last_error}")

    @staticmethod
    def _probe_node(protocol: str, name: str = "Cloudflare 出口") -> dict[str, Any]:
        """构造一次回落测速用的临时节点定义。"""
        base = CLOUDFLARE_BASE if protocol == "cloudflare" else "https://www.speedtest.net/"
        return {
            "id": "cloudflare" if protocol == "cloudflare" else "speedtestnet",
            "name": name,
            "protocol": protocol,
            "hosts": {"ipv4": base, "ipv6": base},
        }

    def _endpoints(self, node: dict[str, Any], stack: str, timeout: int):
        """构造当前节点的 ping / download / upload URL 候选列表。"""
        host = str(node["hosts"].get(stack) or node["hosts"]["ipv4"]).rstrip("/") + "/"
        if node["protocol"] == "cloudflare":
            ping = [f"{host}__down?bytes=0"]
            dl = [f"{host}__down?bytes={CLOUDFLARE_DOWNLOAD_BYTES}"]
            ul = [f"{host}__up"]
            return host, ping, dl, ul
        if node["protocol"] == "ookla":
            base = self._ookla_base(stack, timeout)
            nonce = int(time.time() * 1000)
            ping = [f"{base}latency.txt?x={nonce}"]
            dl = [f"{base}download?nocache={nonce}&size=2000000"]
            ul = [f"{base}upload.php?nocache={nonce}"]
            return host, ping, dl, ul
        ping = [host + p for p in node.get("ping_paths", ["empty.php"])]
        dl = [host + p for p in node.get("download_paths", ["garbage.php?ckSize=20"])]
        ul = [host + p for p in node.get("upload_paths", ["empty.php"])]
        return host, ping, dl, ul

    def _measure_ping(self, urls: list[str], stack: str, timeout: int) -> float:
        last: Optional[Exception] = None
        for url in urls:
            try:
                started = time.monotonic()
                with self._request(url, stack=stack, timeout=timeout) as response:
                    response.read(64)
                return round((time.monotonic() - started) * 1000, 1)
            except Exception as error:  # 换下一个候选路径
                last = error
        raise RuntimeError(f"延迟探测失败：{last}")

    def _measure_download(
        self, urls: list[str], stack: str, duration: int, timeout: int
    ) -> float:
        # Ookla 服务端要现生成随机负载，超时下限放宽以免首包就被判超时。
        download_timeout = max(timeout, 15)
        last: Optional[Exception] = None
        for url in urls:
            started = time.monotonic()
            total = 0
            try:
                with self._request(url, stack=stack, timeout=download_timeout) as response:
                    first = response.read(65536)
                    if self._is_html(first):
                        raise RuntimeError("节点返回了挑战页而非测速数据")
                    total += len(first)
                    while time.monotonic() - started < duration:
                        chunk = response.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                elapsed = max(time.monotonic() - started, 0.001)
                if total <= 0:
                    raise RuntimeError("下载字节数为 0")
                return round(total * 8 / elapsed / 1_000_000, 2)
            except Exception as error:
                last = error
                if time.monotonic() - started >= duration:
                    break
        raise RuntimeError(f"下载测速失败：{last}")

    def _measure_upload(
        self, urls: list[str], stack: str, duration: int, timeout: int
    ) -> float:
        # 复用同一块 payload，避免每轮随机填充抢占测速 CPU。
        # Ookla 的 upload.php 用 64 KB；Cloudflare __up 连接开销大，用 512 KB。
        payload_size = (
            512 * 1024 if any("cloudflare.com" in url for url in urls) else 64 * 1024
        )
        payload = os.urandom(payload_size)
        # 单次 POST 建连开销较大，上传超时下限放宽到 15 秒。
        upload_timeout = max(timeout, 15)
        last: Optional[Exception] = None
        for url in urls:
            started = time.monotonic()
            total = 0
            try:
                while time.monotonic() - started < duration:
                    with self._request(
                        url,
                        stack=stack,
                        timeout=upload_timeout,
                        data=payload,
                        method="POST",
                        headers={"Content-Type": "application/octet-stream"},
                    ) as response:
                        body = response.read(256)
                    if self._is_html(body):
                        raise RuntimeError("节点返回了挑战页而非上传端点")
                    total += len(payload)
                elapsed = max(time.monotonic() - started, 0.001)
                if total <= 0:
                    raise RuntimeError("上传字节数为 0")
                return round(total * 8 / elapsed / 1_000_000, 2)
            except Exception as error:
                last = error
                if time.monotonic() - started >= duration:
                    break
        raise RuntimeError(f"上传测速失败：{last}")

    def _measure_node(
        self,
        node: dict[str, Any],
        stack: str,
        duration: int,
        timeout: int,
        measure_upload: bool,
    ) -> dict[str, Any]:
        item: dict[str, Any] = {
            "id": node["id"],
            "name": node["name"],
            "ping_ms": None,
            "download_mbps": None,
            "upload_mbps": None,
            "ip_stack": stack,
            "via": node["name"],
            "error": "",
        }
        # Ookla 近端服务器可能中途失效：失败一次后清缓存换下一台重试。
        attempts = 2 if node["protocol"] == "ookla" else 1
        for attempt in range(attempts):
            try:
                _, ping_urls, dl_urls, ul_urls = self._endpoints(node, stack, timeout)
                item["ping_ms"] = self._measure_ping(ping_urls, stack, timeout)
                item["download_mbps"] = self._measure_download(
                    dl_urls, stack, duration, timeout
                )
                if measure_upload:
                    item["upload_mbps"] = self._measure_upload(
                        ul_urls, stack, duration, timeout
                    )
                return item
            except Exception:
                if attempt + 1 < attempts:
                    self._ookla_cache.pop(stack, None)
                else:
                    raise
        return item

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------

    def run_once(self, kwargs: Any = None) -> dict[str, Any]:
        """执行一次完整测速；Cron 与配置页按钮共用同一入口。"""
        try:
            duration = max(1, min(30, int(self._cfg.get("duration") or 5)))
            timeout = max(3, min(60, int(self._cfg.get("timeout") or 10)))
        except (TypeError, ValueError):
            duration, timeout = 5, 10
        selected = set(self._cfg.get("nodes") or [])
        measure_upload = bool(self._cfg.get("measure_upload", True))
        allow_fallback = bool(self._cfg.get("fallback", True))
        stacks = self._stacks()
        primary_stack = stacks[0]
        public_ip = self._public_ip(primary_stack, timeout)
        results: list[dict[str, Any]] = []

        for node in NODES:
            if selected and node["id"] not in selected:
                continue
            item: dict[str, Any] = {
                "id": node["id"],
                "name": node["name"],
                "ping_ms": None,
                "download_mbps": None,
                "upload_mbps": None,
                "ip_stack": primary_stack,
                "via": node["name"],
                "error": "",
            }
            origin_error = ""
            fallback_error = ""

            # 爱快节点直接读取路由实测数据，不做发包测速与回落。
            if node["protocol"] == "ikuai_router":
                try:
                    measured = self._measure_ikuai(primary_stack, timeout)
                    measured.update(
                        {
                            "id": node["id"],
                            "name": node["name"],
                            "ip_stack": primary_stack,
                            "error": "",
                        }
                    )
                    item = measured
                except Exception as error:
                    item["error"] = f"{type(error).__name__}: {error}"
                results.append(item)
                self._log(
                    f"{node['name']}：下载={item['download_mbps']}Mbps "
                    f"上传={item['upload_mbps']}Mbps 延迟={item['ping_ms']}ms "
                    f"丢包={item.get('loss_rate')}% 采样={item.get('measured_at')} "
                    f"错误={item['error'] or '无'}"
                )
                continue

            def _try_channel(protocol: str, label: str, note: str):
                nonlocal fallback_error
                probe = self._probe_node(protocol, node["name"])
                for stack in stacks:
                    try:
                        measured = self._measure_node(
                            probe, stack, duration, timeout, measure_upload
                        )
                        measured["id"] = node["id"]
                        measured["name"] = node["name"]
                        measured["via"] = label
                        measured["error"] = note
                        return measured
                    except Exception as error:
                        if not fallback_error:
                            fallback_error = f"{type(error).__name__}: {error}"
                return None

            for stack in stacks:
                try:
                    item = self._measure_node(node, stack, duration, timeout, measure_upload)
                    break
                except Exception as error:
                    if not origin_error:
                        origin_error = f"{type(error).__name__}: {error}"

            # 自身端点全挂：先走 Cloudflare（通常可达且不限速），再走 Ookla。
            if item["download_mbps"] is None and allow_fallback:
                note = f"原节点不可达：{origin_error}" if origin_error else ""
                if node["protocol"] != "cloudflare":
                    replaced = _try_channel("cloudflare", "Cloudflare 出口（节点回落）", note)
                    if replaced:
                        item = replaced
                if item["download_mbps"] is None and node.get("fallback") and node["protocol"] != "ookla":
                    replaced = _try_channel(
                        "ookla", "speedtest.net 近端服务器（节点回落）", note
                    )
                    if replaced:
                        item = replaced

            # Ookla 公共服务器在很多国内线路会被压到 <1 Mbps，此时改用 Cloudflare
            # 重测并取更可信的结果，避免「测速成功但数值完全不可用」。
            if (
                allow_fallback
                and node["protocol"] == "ookla"
                and item["download_mbps"] is not None
                and item["download_mbps"] < SLOW_MBPS_THRESHOLD
            ):
                slow = item["download_mbps"]
                replaced = _try_channel(
                    "cloudflare",
                    "Cloudflare 出口（替代限速服务器）",
                    f"原 Ookla 服务器仅 {slow} Mbps，已改用 Cloudflare 重测",
                )
                if replaced and (replaced["download_mbps"] or 0) > slow:
                    item = replaced

            if item["download_mbps"] is None:
                item["error"] = origin_error or fallback_error or "未知错误"
            results.append(item)
            self._log(
                f"{node['name']}：延迟={item['ping_ms']}ms "
                f"下载={item['download_mbps']}Mbps 上传={item['upload_mbps']}Mbps "
                f"栈={item['ip_stack']} 通道={item['via']} 错误={item['error'] or '无'}"
            )

        report = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "duration": duration,
            "ip_stack": primary_stack,
            "public_ip": public_ip,
            "measure_upload": measure_upload,
            "results": results,
        }
        try:
            self.save_data(REPORT_DATA_KEY, report)
        except Exception as error:
            self._log(f"保存测速报告失败：{error}")

        lines = [
            f"测速时间：{report['time']}（每节点采样 {duration} 秒，"
            f"协议栈 {primary_stack}{'，出口 IP ' + public_ip if public_ip else ''}）"
        ]
        for item in results:
            lines.append(
                f"- {item['name']}：延迟 "
                f"{item['ping_ms'] if item['ping_ms'] is not None else '—'} ms，"
                f"下载 {item['download_mbps'] if item['download_mbps'] is not None else '—'} Mbps，"
                f"上传 {item['upload_mbps'] if item['upload_mbps'] is not None else '—'} Mbps"
            )
            if item.get("avg_download_mbps") is not None:
                lines.append(
                    f"  均值下载 {item['avg_download_mbps']} / 上传 "
                    f"{item.get('avg_upload_mbps')} Mbps，丢包 "
                    f"{item.get('loss_rate') if item.get('loss_rate') is not None else '—'}%"
                )
            if item["via"] != item["name"]:
                lines.append(f"  通道：{item['via']}")
            if item["error"]:
                lines.append(f"  错误：{item['error']}")
        text = "\n".join(lines)

        if self._cfg.get("notify", True):
            self._notify("测速报告", text)

        ok = sum(1 for item in results if item["download_mbps"] is not None)
        summary = f"测速完成：{ok}/{len(results)} 个节点成功，详情已推送通知"
        self._log(summary)
        return {"summary": summary, "time": report["time"], "results": results}

    def api_run(self, kwargs: Any = None) -> dict[str, Any]:
        """配置页「立即运行一次」接口。"""
        self._log("收到「立即运行一次」请求")
        try:
            result = self.run_once()
            return {"success": True, "message": result["summary"], "results": result["results"]}
        except Exception as error:
            message = f"测速失败：{error}"
            self._log(message)
            return {"success": False, "message": message}

    def _notify(self, title: str, text: str) -> None:
        try:
            from app.schemas.types import MessageType

            self.post_message(mtype=MessageType.Plugin, title=f"全能测速 · {title}", text=text)
        except Exception as error:
            self._log(f"通知发送失败：{error}")
