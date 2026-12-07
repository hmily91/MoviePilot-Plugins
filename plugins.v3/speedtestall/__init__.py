"""
全能测速（MoviePilot V3 插件）

对 5 个公开测速节点（科技大学 / 爱快官方 / 测速网 / 东北大学 / 南京大学）
逐个测量网络延迟与下载速率，结果写入插件数据，并通过 MoviePilot 原生
通知通道推送。支持 Cron 定时执行，也支持配置页「立即运行一次」按钮。

严格遵循 MoviePilot V3 插件合同：
    - 主类继承 app.sdk.plugin._PluginBase，定义在目录的 __init__.py；
    - 定时任务由 get_service() 交给宿主调度器，插件不自建调度线程；
    - 配置走 update_config / get_config，运行状态走 save_data / get_data；
    - 配置页按钮用 props.onclick 字符串函数 + window.MoviePilotAPI.post；
    - get_api() 的 auth 必须是字符串 "bear"，布尔值会静默走 apikey 鉴权；
    - 不依赖第三方包，仅使用 Python 标准库（urllib / json / time）。
"""

from __future__ import annotations

import json
import time
import urllib.request
from typing import Any, Optional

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

# ---------------------------------------------------------------------------
# 内置节点。kind=librespeed 使用 LibreSpeed 的 garbage.php 下载探针；
# kind=ookla 先向 speedtest.net 公共服务器列表 API 取一台近端服务器，
# 再把 upload.php 换成 download.php 作为下载探针（爱快官方测速同样基于该机制）。
# ---------------------------------------------------------------------------
NODES: list[dict[str, Any]] = [
    {
        "id": "ustc",
        "name": "科技大学",
        "kind": "librespeed",
        "home": "http://test.ustc.edu.cn/",
        "ping": "http://test.ustc.edu.cn/",
        "download": "http://test.ustc.edu.cn/garbage.php?ckSize=20",
    },
    {
        "id": "ikuai",
        "name": "爱快官方",
        "kind": "ookla",
        "home": "https://www.speedtest.net/",
        "ping": "https://www.speedtest.net/",
    },
    {
        "id": "speedtestnet",
        "name": "测速网",
        "kind": "ookla",
        "home": "https://www.speedtest.net/",
        "ping": "https://www.speedtest.net/",
    },
    {
        "id": "neu",
        "name": "东北大学",
        "kind": "librespeed",
        "home": "https://speed.neu.edu.cn/",
        "ping": "https://speed.neu.edu.cn/",
        "download": "https://speed.neu.edu.cn/garbage.php?ckSize=20",
    },
    {
        "id": "nju",
        "name": "南京大学",
        "kind": "librespeed",
        "home": "https://test.nju.edu.cn/",
        "ping": "https://test.nju.edu.cn/",
        "download": "https://test.nju.edu.cn/garbage.php?ckSize=20",
    },
]

DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "cron": "0 8 * * *",
    "nodes": [node["id"] for node in NODES],
    "duration": 5,
    "notify": True,
    "timeout": 10,
}


def _text(value: Any) -> str:
    if value is None:
        return ""
    return str(getattr(value, "value", value))


class SpeedTestAll(_PluginBase):
    """全能测速主类。"""

    plugin_name = "全能测速"
    plugin_desc = "科技大学/爱快官方/测速网/东北大学/南京大学五节点延迟与下载测速，支持立即运行与通知"
    plugin_icon = ICON_URL
    plugin_version = "1.0.0"
    plugin_author = "hmily"
    author_url = "https://github.com/hmily91/MoviePilot-Plugins"
    plugin_config_prefix = "speedtestall_"
    plugin_order = 60
    auth_level = 1

    def __init__(self) -> None:
        super().__init__()
        self._cfg: dict[str, Any] = dict(DEFAULTS)
        self._enabled = False

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    def init_plugin(self, config: Optional[dict[str, Any]] = None) -> None:
        merged = dict(DEFAULTS)
        merged.update(config or {})
        self._cfg = merged
        self._enabled = bool(merged.get("enabled"))
        logger.info(
            f"【{self.plugin_name}】已加载：启用={self._enabled} "
            f"Cron={merged.get('cron')} 节点={len(merged.get('nodes') or [])} "
            f"时长={merged.get('duration')}s 通知={merged.get('notify')}"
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
                        "内置 5 个节点：科技大学 / 爱快官方 / 测速网 / 东北大学 / 南京大学。"
                        "逐节点测量延迟与下载速率，完成后推送汇总通知。"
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
                        (6, [field("duration", "VTextField", label="单节点下载采样秒数",
                                   placeholder="5",
                                   **{"persistent-hint": True,
                                      "hint": "1-30 秒，越大越接近真实带宽，但耗时更长"})]),
                    ),
                    row((12, [field("nodes", "VSelect", label="参与测速的节点（多选）",
                                    items=self._node_options(), multiple=True, chips=True,
                                    **{"closable-chips": True, "item-title": "title",
                                       "item-value": "value", "persistent-hint": True,
                                       "hint": "至少保留一个节点；留空时按全选处理"})])),
                    row((12, [field("timeout", "VTextField", label="单请求超时秒数",
                                    placeholder="10",
                                    **{"persistent-hint": True,
                                       "hint": "3-60 秒，节点不可达时按该秒数跳过"})])),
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
                "summary": "立即运行一次测速并推送通知",
                # V3 动态路由只把字符串 "bear" 当作登录 token 鉴权；
                # 其它值（含布尔 True）都会落到 apikey 鉴权，前端调用 401。
                "auth": "bear",
            }
        ]

    # ------------------------------------------------------------------
    # 测速实现
    # ------------------------------------------------------------------

    def _log(self, message: str) -> None:
        logger.info(f"【{self.plugin_name}】{message}")

    def _request(self, url: str, timeout: int):
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "Mozilla/5.0 (MoviePilot SpeedTestAll)"},
        )
        return urllib.request.urlopen(req, timeout=timeout)

    def _measure_ping(self, url: str, timeout: int) -> float:
        started = time.monotonic()
        with self._request(url, timeout) as response:
            response.read(1)
        return round((time.monotonic() - started) * 1000, 1)

    def _resolve_download_url(self, node: dict[str, Any], timeout: int) -> str:
        if node.get("kind") != "ookla":
            return node["download"]
        api = (
            "https://www.speedtest.net/api/js/servers"
            "?engine=js&https_functional=true&limit=1"
        )
        with self._request(api, timeout) as response:
            servers = json.loads(response.read().decode("utf-8", "ignore"))
        if not servers or not servers[0].get("url"):
            raise RuntimeError("未获取到 speedtest.net 服务器地址")
        base = servers[0]["url"].rstrip("/")
        if base.endswith("upload.php"):
            base = base[: -len("upload.php")]
        return f"{base}download.php?nocache={int(time.time())}"

    def _measure_download(self, url: str, duration: int, timeout: int) -> float:
        started = time.monotonic()
        total = 0
        with self._request(url, timeout) as response:
            while time.monotonic() - started < duration:
                chunk = response.read(65536)
                if not chunk:
                    break
                total += len(chunk)
        elapsed = max(time.monotonic() - started, 0.001)
        return round(total * 8 / elapsed / 1_000_000, 2)

    def run_once(self, kwargs: Any = None) -> dict[str, Any]:
        """执行一次完整测速；Cron 与配置页按钮共用同一入口。"""
        duration = max(1, min(30, int(self._cfg.get("duration") or 5)))
        timeout = max(3, min(60, int(self._cfg.get("timeout") or 10)))
        selected = set(self._cfg.get("nodes") or [])
        results: list[dict[str, Any]] = []

        for node in NODES:
            if selected and node["id"] not in selected:
                continue
            item: dict[str, Any] = {
                "id": node["id"],
                "name": node["name"],
                "ping_ms": None,
                "download_mbps": None,
                "error": "",
            }
            try:
                item["ping_ms"] = self._measure_ping(node["ping"], timeout)
            except Exception as error:  # 单节点失败不影响其余节点
                item["error"] = f"延迟测量失败：{error}"
            try:
                url = self._resolve_download_url(node, timeout)
                item["download_mbps"] = self._measure_download(url, duration, timeout)
            except Exception as error:
                item["error"] = (item["error"] + "；" if item["error"] else "") + f"下载测速失败：{error}"
            results.append(item)
            self._log(
                f"{node['name']}：延迟={item['ping_ms']}ms "
                f"下载={item['download_mbps']}Mbps 错误={item['error'] or '无'}"
            )

        report = {
            "time": time.strftime("%Y-%m-%d %H:%M:%S"),
            "duration": duration,
            "results": results,
        }
        try:
            self.save_data(REPORT_DATA_KEY, report)
        except Exception as error:
            self._log(f"保存测速报告失败：{error}")

        lines = [f"测速时间：{report['time']}（每节点采样 {duration} 秒）"]
        for item in results:
            lines.append(
                f"- {item['name']}：延迟 {item['ping_ms'] if item['ping_ms'] is not None else '—'} ms，"
                f"下载 {item['download_mbps'] if item['download_mbps'] is not None else '—'} Mbps"
                + (f"（{item['error']}）" if item["error"] else "")
            )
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
