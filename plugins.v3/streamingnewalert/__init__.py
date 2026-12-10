# -*- coding: utf-8 -*-
"""
MoviePilot V3 插件：影视平台上新提醒（StreamingNewAlert）

功能概述：
    定时抓取爱奇艺 / 优酷 / 腾讯视频三大平台的「新上线正片」（电影、电视剧），
    按「平台 + 内容类型 + 内容名称 + 上映年份」做永久去重，
    通过 MoviePilot 全局消息通道推送提醒（复用用户已配置的微信 / 钉钉 / Telegram 等渠道）。

设计要点：
    1. 主类继承 MoviePilot V3 插件基类（app.sdk.plugin._PluginBase，自动兼容旧路径）。
    2. 定时任务通过 get_service() 注册 CronTrigger，由宿主调度器统一管理，不自建后台调度器。
    3. 「立即执行」通过插件配置开关 + 宿主一次性任务接口（app.sdk.scheduler）实现，并带线程兜底。
    4. 已推送记录持久化在插件数据目录（get_data_path()）下的 pushed_history.json，重启不丢失。
    5. 全部网络与解析逻辑均做异常兜底，单平台失败不影响其他平台，绝不向主程序抛出未捕获异常。
    6. 不引入任何需要手动安装的第三方依赖：优先使用 requests（MoviePilot 宿主自带），
       缺失时自动回退到标准库 urllib。
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# ============================================================================
# 一、宿主依赖导入
# ---------------------------------------------------------------------------
# 设计原则：**这一段绝对不能抛出异常**。
# MoviePilot 的加载器（app/runtime/extensions/plugin/lifecycle.py）在
#   instance = plugin(); instance.init_plugin(...)
# 外层虽然兜了 try/except，但一旦这里抛出 ImportError/AttributeError 等，
# 插件就会被标记为 LOAD_FAILED（前端提示「插件加载失败」）。
# 因此所有宿主依赖都走「安全导入」：拿不到就降级为 None，功能受限但不影响加载。
# ============================================================================

import logging as _std_logging


def _safe_import(loader):
    """
    执行导入回调；任何异常都吞掉并返回 None。

    :param loader: 无参回调，内部完成 import 并返回目标对象
    :return: 导入成功返回对象，失败返回 None
    """
    try:
        return loader()
    except BaseException:  # noqa: BLE001  宿主差异不可预测，必须全部兜住
        return None


# 1.0 先准备一个「最小日志器」，保证后续任何阶段都能记录诊断信息
logger = (
    _safe_import(lambda: __import__("app.sdk.logging", fromlist=["logger"]).logger)
    or _safe_import(lambda: __import__("app.log", fromlist=["logger"]).logger)
    or _std_logging.getLogger("StreamingNewAlert")
)

# 1.1 系统原生日志方法（宿主 logger 优先，缺失时退回标准库）
logger = _safe_import(lambda: __import__("app.sdk.logging", fromlist=["logger"]).logger) \
    or _safe_import(lambda: __import__("app.log", fromlist=["logger"]).logger) \
    or _std_logging.getLogger("StreamingNewAlert")


# 1.2 插件基类：V3 SDK -> 旧版 app.plugins -> 终极兜底基类
#     注意 1：必须绑定到 _PluginBase 这个名字，且主类直接以 _PluginBase 作为父类，
#             加载器与安装扫描都靠这个字面量识别插件类。
#     注意 2：MoviePilot V3 的加载器只接受**小写目录名**
#             （loader.py: targets = [plugin_id.lower()]），
#             所以插件物理目录必须是 streamingnewalert，而 plugin.json 的 id 保持原始大小写。
def _import_plugin_base():
    """按优先级尝试导入宿主插件基类。"""
    for module_path, attr in (
        ("app.sdk.plugin", "_PluginBase"),
        ("app.sdk.plugin", "PluginBase"),
        ("app.sdk.plugin.base", "_PluginBase"),
        ("app.plugins", "_PluginBase"),
        ("app.plugins", "PluginBase"),
    ):
        module = _safe_import(lambda p=module_path: __import__(p, fromlist=[attr]))
        if module is not None and hasattr(module, attr):
            return getattr(module, attr)
    return None


_PluginBase = _import_plugin_base()

if _PluginBase is None:  # pragma: no cover - 仅在宿主结构完全变化时的最后兜底
    # 兜底基类：保证本模块能被导入、插件类能被实例化，不会因基类缺失直接崩溃。
    # 此时插件功能不可用，但会在日志中明确提示原因，便于排查。
    class _PluginBase:  # type: ignore[no-redef]
        plugin_name = ""
        plugin_desc = ""
        plugin_order = 9999

        def __init__(self):
            pass

        def init_plugin(self, config: dict = None):
            pass

        def get_state(self):
            return False

    try:
        logger.error(
            "[影视上新] 未能导入宿主插件基类 _PluginBase，插件已降级为不可用状态，"
            "请检查 MoviePilot 版本是否兼容（要求 >=3.0.0）"
        )
    except Exception:  # noqa: BLE001
        pass

# 兼容别名（必须以下划线开头，否则 loader 遍历模块命名空间时
# 会先命中基类并 break，导致真正的插件类 StreamingNewAlert 被跳过）
_PluginBaseAlias = _PluginBase

# 1.3 系统配置（读取代理、TMDB Key 等）
settings = _safe_import(lambda: __import__("app.sdk.config", fromlist=["settings"]).settings) \
    or _safe_import(lambda: __import__("app.core.config", fromlist=["settings"]).settings)

# 1.4 消息类型 / 消息渠道（推送用，缺失时退化为字符串/None）
NotificationType = _safe_import(
    lambda: getattr(__import__("app.schemas", fromlist=["NotificationType"]), "NotificationType", None)
) or _safe_import(
    lambda: getattr(__import__("app.schemas.types", fromlist=["NotificationType"]), "NotificationType", None)
)

MessageChannel = _safe_import(
    lambda: getattr(__import__("app.schemas", fromlist=["MessageChannel"]), "MessageChannel", None)
) or _safe_import(
    lambda: getattr(__import__("app.schemas.types", fromlist=["MessageChannel"]), "MessageChannel", None)
)

# 1.5 事件管理器与事件类型（远程命令用）
eventmanager = _safe_import(
    lambda: getattr(__import__("app.sdk.events", fromlist=["eventmanager"]), "eventmanager", None)
) or _safe_import(
    lambda: getattr(__import__("app.core.event", fromlist=["eventmanager"]), "eventmanager", None)
)

EventType = _safe_import(
    lambda: getattr(__import__("app.schemas.types", fromlist=["EventType"]), "EventType", None)
)

# 1.6 定时触发器（缺失时退化为 interval 描述）
CronTrigger = _safe_import(
    lambda: getattr(
        __import__("apscheduler.triggers.cron", fromlist=["CronTrigger"]), "CronTrigger", None
    )
)

# 1.7 HTTP 客户端：优先 requests（宿主一般自带），缺失则用标准库 urllib
requests = _safe_import(lambda: __import__("requests"))

import urllib.error
import urllib.request
from urllib.parse import quote, urlencode


# ============================================================================
# 二、常量定义
# ============================================================================

PLUGIN_ID = "StreamingNewAlert"

# 支持的平台（key 与配置项一一对应）
PLATFORMS: Dict[str, str] = {
    "iqiyi": "爱奇艺",
    "youku": "优酷",
    "tencent": "腾讯视频",
}

# 内容类型（key 与配置项一一对应）
CONTENT_TYPES: Dict[str, str] = {
    "movie": "电影",
    "tv": "电视剧",
}

# 非正片 / 待上线状态的排除关键词（命中即丢弃）
EXCLUDE_KEYWORDS: List[str] = [
    "预告", "预告片", "先行版", "终极预告", "定档", "官宣", "开机", "杀青",
    "花絮", "幕后", "特辑", "彩蛋", "片段", "精彩片段", "cut", "CUT", "剪辑",
    "解说", "解读", "影评", "盘点", "混剪", "reaction", "Reaction",
    "纪录片", "综艺", "短视频", "微短剧", "番外", "衍生", "花絮特辑",
    "待播", "即将上映", "即将上线", "即将播出", "未上映", "未开播", "敬请期待",
    "主题曲", "推广曲", "插曲", "片尾曲", "MV", "OST", "原声",
    "首映礼", "路演", "发布会", "专访", "采访", "预告花絮",
]

# 明确的「未上线」状态词（出现在状态字段中时直接排除）
STATUS_OFFLINE_WORDS: List[str] = [
    "预告", "待播", "即将上映", "即将上线", "即将播出", "未上映", "未开播", "敬请期待", "定档",
]

# 明确的「已上线」状态词（用于状态字段校验，命中之一或状态为空即视为可播）
STATUS_ONLINE_WORDS: List[str] = [
    "上线", "热播", "正在热播", "正在播放", "正片", "独播", "会员", "vip", "VIP",
    "免费", "付费", "已更新", "全集", "播出中", "热映", "正在热映",
]

# 剧集「更新集数」标记：命中说明是每日更新提醒而非首次正式上线，电视剧类直接跳过。
# 注意：这里只匹配「集数」，不匹配「第二季 / 第二部」，因为续作季播属于新的正片内容。
EPISODE_PATTERN = re.compile(
    r"(第\s*\d+\s*集"
    r"|更新至\s*\d+|更新到\s*\d+|至\s*\d+\s*集|更新\s*\d+\s*集"
    r"|更新\s*\d+"
    r"|EP\s*\d+)",
    re.IGNORECASE,
)

# 云盘快照分节日期行（如 2026.10.11 周日更新的）
DATE_LINE_RE = re.compile(r"^20\d{2}\.\d{2}\.\d{2}\s*周.更新的")

# 常见标题字段（用于从 JSON 数据中递归提取条目）
TITLE_KEYS: Tuple[str, ...] = (
    "title", "name", "displayName", "albumName", "tvName", "videoName", "showName",
    "itemName", "playName", "titleCn", "videoTitle", "albumTitle", "subTitle", "titleName",
)

# 常见上线时间字段
DATE_KEYS: Tuple[str, ...] = (
    "publishDate", "onlineDate", "releaseDate", "firstPublishTime", "publishTime",
    "onlineTime", "releaseTime", "publishTimeStamp", "upDate", "updateTime", "showDate",
    "issueDate", "airDate", "launchDate", "date", "time", "datetime", "startTime",
    # 下划线风格：TMDB 与部分开放平台使用
    "release_date", "first_air_date", "online_date", "show_date", "air_date",
    "published", "published_at", "publishedAt", "publish_at", "created_at",
    # 1.3.1 平台权威上线日期：爱奇艺 period / 腾讯 publish_date / 优酷 startDate
    "period", "publish_date", "startDate", "onlineAt", "online_at",
)

# 常见年份字段
YEAR_KEYS: Tuple[str, ...] = ("year", "publishYear", "releaseYear", "showYear", "years")

# 常见类型 / 频道字段
TYPE_KEYS: Tuple[str, ...] = ("type", "channel", "category", "contentType", "albumType", "videoType", "kind")

# 随机 UA 池（伪装成普通浏览器，降低触发反爬的概率）
USER_AGENTS: List[str] = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/124.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/122.0.0.0 Safari/537.36 Edg/122.0.0.0",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/123.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/17.3 Safari/605.1.15",
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/121.0.0.0 Safari/537.36",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_3 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/17.3 Mobile/15E148 Safari/604.1",
]


# ============================================================================
# 三、数据模型
# ============================================================================


@dataclass
class _MediaItem:
    """一条候选上新内容。"""

    platform: str                      # 平台 key：iqiyi / youku / tencent
    platform_label: str                # 平台中文名
    mtype: str                         # 内容类型 key：movie / tv
    mtype_label: str                   # 内容类型中文名
    name: str                          # 内容名称
    year: str                          # 上映 / 首播年份（可能为空字符串）
    online_date: str                   # 上线日期，格式 YYYY-MM-DD
    extra: Dict[str, Any] = field(default_factory=dict)  # 原始数据片段，便于排障

    @property
    def dedup_key(self) -> str:
        """去重标识：平台 + 内容类型 + 内容名称 + 上映年份。"""
        return self.build_key(self.platform, self.mtype, self.name, self.year)

    @staticmethod
    def build_key(platform: str, mtype: str, name: str, year: str) -> str:
        """生成去重标识（名称做归一化，避免空格、标点、全半角差异导致重复推送）。"""
        return f"{platform}|{mtype}|{normalize_name(name)}|{year or ''}"


# ============================================================================
# 四、通用工具函数
# ============================================================================


def normalize_name(name: str) -> str:
    """名称归一化：去除空白、标点、全半角差异与剧集更新标记，用于去重比对。"""
    if not name:
        return ""
    text = str(name).strip()
    # 去掉「更新至xx集」这类后缀，避免同一部剧因集数变化被当成新内容
    text = EPISODE_PATTERN.sub("", text)
    # 全角空格转半角（其余标点会由下方正则统一剔除）
    text = text.replace("　", " ")
    # 只保留中英文、数字
    text = re.sub(r"[^0-9A-Za-z\u4e00-\u9fff]+", "", text)
    return text.lower()


def extract_year(*candidates: Any) -> str:
    """从任意候选值中提取 4 位年份。"""
    for value in candidates:
        if value is None:
            continue
        text = str(value)
        match = re.search(r"(19|20)\d{2}", text)
        if match:
            return match.group(0)
    return ""


def parse_online_date(value: Any) -> Optional[datetime]:
    """
    解析上线日期，支持多种常见格式：
        - 10 位 / 13 位时间戳
        - 2026-10-11 / 2026/10/11 / 2026.10.11 / 2026年10月11日
        - 2026-10-11 10:00:00
        - 10月11日（按当前年份补全）
        - 今天 / 昨天 / 前天 / N天前 / N小时前（相对时间）
    无法解析时返回 None。
    """
    if value is None or value == "":
        return None

    # 时间戳
    if isinstance(value, (int, float)) or (isinstance(value, str) and value.isdigit()):
        try:
            number = float(value)
            if number > 1e12:  # 毫秒
                number = number / 1000
            if number > 1e8:
                return datetime.fromtimestamp(number)
        except Exception:
            return None

    text = str(value).strip()
    now = datetime.now()

    # 相对时间
    if text in ("今天", "今日"):
        return now
    if text in ("昨天", "昨日"):
        return now - timedelta(days=1)
    if text in ("前天",):
        return now - timedelta(days=2)
    match = re.match(r"^(\d+)\s*(分钟|小时|天|周)前$", text)
    if match:
        amount = int(match.group(1))
        unit = match.group(2)
        delta = {
            "分钟": timedelta(minutes=amount),
            "小时": timedelta(hours=amount),
            "天": timedelta(days=amount),
            "周": timedelta(weeks=amount),
        }[unit]
        return now - delta

    # 绝对时间
    formats = [
        "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d",
        "%Y/%m/%d %H:%M:%S", "%Y/%m/%d", "%Y.%m.%d",
        "%Y年%m月%d日", "%Y-%m-%dT%H:%M:%S",
    ]
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt)
        except ValueError:
            continue
    # 只有月日：按当前年份补全（跨年时回退一年）
    match = re.match(r"^(\d{1,2})月(\d{1,2})日$", text)
    if match:
        month, day = int(match.group(1)), int(match.group(2))
        try:
            candidate = now.replace(month=month, day=day, hour=0, minute=0, second=0, microsecond=0)
        except ValueError:
            return None
        if candidate > now + timedelta(days=1):
            candidate = candidate.replace(year=now.year - 1)
        return candidate
    return None


def build_headers(referer: str = "") -> Dict[str, str]:
    """构造随机 UA 的请求头。"""
    headers = {
        "User-Agent": random.choice(USER_AGENTS),
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Connection": "close",
    }
    if referer:
        headers["Referer"] = referer
    return headers


def http_request(
    url: str,
    method: str = "GET",
    json_body: Optional[dict] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: int = 20,
    retries: int = 2,
    retry_interval: int = 3,
) -> Optional[str]:
    """
    统一的 HTTP 请求入口。

    :param url: 请求地址
    :param method: GET / POST
    :param json_body: POST 时的 JSON 体
    :param headers: 自定义请求头
    :param timeout: 单次超时秒数
    :param retries: 失败重试次数（默认 2 次）
    :param retry_interval: 重试间隔秒数（默认 3 秒）
    :return: 响应文本，全部失败返回 None
    """
    headers = headers or build_headers()
    proxies = _build_proxies()

    for attempt in range(retries + 1):
        try:
            if requests is not None:
                if method.upper() == "POST":
                    resp = requests.post(
                        url, json=json_body, headers=headers,
                        timeout=timeout, proxies=proxies,
                    )
                else:
                    resp = requests.get(
                        url, headers=headers, timeout=timeout, proxies=proxies,
                    )
                resp.raise_for_status()
                resp.encoding = resp.apparent_encoding or "utf-8"
                return resp.text
            # requests 不可用时使用标准库兜底
            data = None
            req_headers = dict(headers)
            if json_body is not None:
                data = json.dumps(json_body).encode("utf-8")
                req_headers["Content-Type"] = "application/json"
            req = urllib.request.Request(url, data=data, headers=req_headers, method=method.upper())
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            for encoding in ("utf-8", "gbk", "gb18030"):
                try:
                    return raw.decode(encoding)
                except UnicodeDecodeError:
                    continue
            return raw.decode("utf-8", errors="ignore")
        except Exception as err:
            # 代理失败时自动降级为直连：TMDB 必须走代理，但部分国内站点
            # （实测爱奇艺 pcw-api）经代理会 SSL 握手失败，直连反而 200。
            # 每次调用都会重新构造 proxies，因此这里只影响本次请求链。
            if proxies:
                hint = "系统代理不可用" if _is_proxy_error(err) else \
                       "经代理请求失败（目标站点可能不接受代理）"
                logger.warn(f"[影视上新] {hint}，改用直连重试：{err}")
                proxies = None
                continue
            if attempt >= retries:
                logger.warn(f"[影视上新] 请求失败（已重试 {retries} 次）：{url} -> {err}")
                return None
            logger.warn(f"[影视上新] 请求异常，{retry_interval} 秒后重试（{attempt + 1}/{retries}）：{err}")
            time.sleep(retry_interval)
    return None


def _is_proxy_error(err: Exception) -> bool:
    """判断异常是否由代理配置引起（代理地址非法 / 代理不可达 / 代理握手失败）。"""
    text = str(err).lower()
    keywords = (
        "failed to parse",
        "invalid character",
        "invalid proxy",
        "proxyerror",
        "proxy error",
        "cannot connect to proxy",
        "tunnel connection failed",
        "proxy",
    )
    return any(key in text for key in keywords)


def _build_proxies() -> Optional[Dict[str, str]]:
    """
    读取 MoviePilot 系统代理配置，归一化为 requests 可直接使用的字典。

    settings.PROXY 在不同版本下形态不同，必须分别处理：
      - dict：{"http": "...", "https": "..."}（MoviePilot V3 常见形态，可直接使用）
      - str ："http://host:port"（需自行展开为 http/https 两个键）
      - 空值/空字典/空字符串：未配置，返回 None
    注意：绝不能对 dict 直接 str()，否则会把 "{'http': 'http://...'}" 当成主机名解析而全部请求失败。
    """
    if not settings:
        return None
    proxy = getattr(settings, "PROXY", None)
    if not proxy:
        return None

    # 形态一：已是代理字典（V3 常见）
    if isinstance(proxy, dict):
        result: Dict[str, str] = {}
        for key in ("http", "https", "all"):
            value = proxy.get(key)
            if not value or not isinstance(value, str):
                continue
            value = value.strip()
            if value and _is_valid_proxy_url(value):
                result[key] = value
        return result or None

    # 形态二：单个代理地址字符串
    value = str(proxy).strip()
    if not value or not _is_valid_proxy_url(value):
        return None
    return {"http": value, "https": value}


def _is_valid_proxy_url(value: str) -> bool:
    """校验代理地址是否形如 scheme://host[:port]，排除含空格或字典字符串等非法值。"""
    if not value or any(ch.isspace() for ch in value):
        return False
    lowered = value.lower()
    if not lowered.startswith(("http://", "https://", "socks4://", "socks5://", "socks5h://")):
        return False
    host_part = value.split("://", 1)[1]
    return bool(host_part.split("/", 1)[0])


def strip_jsonp(text: str) -> str:
    """去除 JSONP 回调包装，例如 QZOutputJson={...}; -> {...}。"""
    if not text:
        return ""
    stripped = text.strip()
    # 1.3.1 兼容 window.__INITIAL_DATA__={...} 这类带点号/双下划线的赋值包装
    match = re.match(r"^[A-Za-z_$][\w$.]*\s*=\s*(\{.*\}|\[.*\])\s*;?\s*$", stripped, re.S)
    if match:
        return match.group(1)
    match = re.match(r"^[A-Za-z_$][\w$]*\s*\(\s*(\{.*\}|\[.*\])\s*\)\s*;?\s*$", stripped, re.S)
    if match:
        return match.group(1)
    return stripped


def clean_js_undefined(raw: str) -> str:
    """把 JS 字面量 undefined 清洗成 null（优酷 __INITIAL_DATA__ 必需）。

    优酷 SSR 内嵌 JSON 里混有 `"k":undefined`、`[undefined]` 等非法 JSON 片段，
    直接 json.loads 会失败，这是此前优酷源恒为 0 候选的根因之一。
    """
    raw = re.sub(r":\s*undefined\b", ":null", raw)
    raw = re.sub(r"(?<=[,\[])\s*undefined\b", "null", raw)
    raw = re.sub(r"\bundefined\b(?=\s*[,\]}])", "null", raw)
    return raw


def load_json_or_none(text: str) -> Any:
    """尽量把响应文本解析为 JSON（含 JS undefined 清洗），失败返回 None。"""
    if not text:
        return None
    for candidate in (text, strip_jsonp(text), clean_js_undefined(text),
                      clean_js_undefined(strip_jsonp(text))):
        try:
            return json.loads(candidate)
        except Exception:
            continue
    return None


def extract_youku_items(data: Any) -> List[Dict[str, Any]]:
    """从优酷 __INITIAL_DATA__ 中提取 itemList 条目，并归一上新信号字段。

    优酷把上新信息放在条目自身：
      - updateTips: "新上线" / "有更新"（平台权威上新标记）
      - tags[].text.title: 类型、限免集数、上线时间标签
    """
    out: List[Dict[str, Any]] = []

    def walk(node: Any, depth: int = 0) -> None:
        if depth > 20:
            return
        if isinstance(node, dict):
            item_list = node.get("itemList")
            if isinstance(item_list, list):
                for it in item_list:
                    if not isinstance(it, dict):
                        continue
                    title = it.get("title") or it.get("showTitle")
                    if not isinstance(title, str) or not title.strip():
                        continue
                    tags: List[str] = []
                    for tg in it.get("tags", []) or []:
                        if isinstance(tg, dict):
                            tx = tg.get("text", {})
                            v = tx.get("title") if isinstance(tx, dict) else tx
                            if isinstance(v, str) and v.strip():
                                tags.append(v.strip())
                    enriched = dict(it)
                    enriched["title"] = title.strip()
                    if str(it.get("updateTips") or "") in ("新上线", "有更新"):
                        enriched["_youku_fresh"] = True
                    enriched["_youku_tags"] = " / ".join(tags)
                    # 上线时间标签诸如「今天16:00上线」「12月11日 12:00上线」
                    for tag in tags:
                        if "上线" in tag and not enriched.get("startDate"):
                            enriched["startDate"] = tag
                    out.append(enriched)
            for value in node.values():
                walk(value, depth + 1)
        elif isinstance(node, list):
            for value in node:
                walk(value, depth + 1)

    walk(data)
    # 按标题去重，优先保留带上新标记的条目
    unique: Dict[str, Dict[str, Any]] = {}
    for raw in out:
        key = str(raw.get("title"))
        if key not in unique or raw.get("_youku_fresh"):
            unique[key] = raw
    return list(unique.values())


def walk_json_for_items(data: Any, bucket: List[Dict[str, Any]], depth: int = 0) -> None:
    """
    递归遍历任意 JSON 结构，抽取「像一条影片」的字典节点。

    之所以采用通用遍历：各平台接口字段命名差异极大，且随时可能改版，
    通用遍历可以在平台改版后仍然抽到有效数据，避免插件整体失效。
    """
    if depth > 12:
        return
    if isinstance(data, dict):
        title_value = None
        for key in TITLE_KEYS:
            value = data.get(key)
            if isinstance(value, str) and 1 < len(value.strip()) < 80:
                title_value = value.strip()
                break
        if title_value:
            bucket.append(data)
            # 命中后不再继续下钻，避免把子结构中的同名片段重复收录
            return
        for value in data.values():
            walk_json_for_items(value, bucket, depth + 1)
    elif isinstance(data, list):
        for value in data:
            walk_json_for_items(value, bucket, depth + 1)


def extract_embedded_json(html: str) -> List[Any]:
    """从 HTML 中抽取内嵌的 JSON 数据块（前端渲染站点通常把数据放在这里）。"""
    results: List[Any] = []
    patterns = [
        r"window\.__INITIAL_STATE__\s*=\s*(\{.*?\})\s*;?\s*</script>",
        r"window\.__INITIAL_DATA__\s*=\s*(\{.*?\})\s*;?\s*</script>",
        r"window\.__NUXT__\s*=\s*(\{.*?\})\s*;?\s*</script>",
        r"<script[^>]+type=[\"']application/json[\"'][^>]*>(.*?)</script>",
        r"<script[^>]+id=[\"']__NEXT_DATA__[\"'][^>]*>(.*?)</script>",
    ]
    for pattern in patterns:
        for match in re.finditer(pattern, html, re.S):
            parsed = load_json_or_none(match.group(1))
            if parsed is not None:
                results.append(parsed)
    return results


def extract_html_anchor_items(html: str) -> List[Dict[str, str]]:
    """
    HTML 兜底解析：从带 title / alt 的链接标签中提取标题。

    这是最后一道兜底，只保证「不至于零数据」，无法保证上线日期，
    因此这类条目若拿不到日期会在过滤阶段被丢弃（宁可少推，不可错推）。
    """
    items: List[Dict[str, str]] = []
    seen = set()
    for match in re.finditer(r"<a[^>]+(?:title|alt)=[\"']([^\"']{2,60})[\"'][^>]*>", html):
        title = match.group(1).strip()
        if not title or title in seen:
            continue
        seen.add(title)
        items.append({"title": title})
    return items


def detect_mtype(raw: Dict[str, Any], default: str) -> str:
    """根据原始数据判断内容类型（movie / tv），无法判断时使用抓取通道的默认值。"""
    text = ""
    for key in TYPE_KEYS:
        value = raw.get(key)
        if value is not None:
            text += f" {value}"
    # 名称本身也常带类型线索（例如「XXX 网剧」）
    text += f" {raw.get('title', '') or ''}"
    text = str(text)
    if re.search(r"(电视剧|网剧|剧集|连续剧|tv|teleplay|dianshiju)", text, re.IGNORECASE):
        return "tv"
    if re.search(r"(电影|院线|movie|film|dianying)", text, re.IGNORECASE):
        return "movie"
    return default


def get_first(raw: Dict[str, Any], keys: Tuple[str, ...]) -> Any:
    """按优先级取出第一个非空字段值。"""
    for key in keys:
        value = raw.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def find_list_by_key(data: Any, key: str, depth: int = 0) -> List[Any]:
    """在任意 JSON 结构中查找指定 key 对应的列表（用于按频道裁剪榜单）。"""
    if depth > 10:
        return []
    if isinstance(data, dict):
        value = data.get(key)
        if isinstance(value, list) and value:
            return value
        for sub in data.values():
            found = find_list_by_key(sub, key, depth + 1)
            if found:
                return found
    elif isinstance(data, list):
        for sub in data:
            found = find_list_by_key(sub, key, depth + 1)
            if found:
                return found
    return []


# ============================================================================
# 五、内容过滤器：状态校验与关键词排除
# ============================================================================


class _ContentFilter:
    """负责判断一条候选内容是否属于「已正式上线的正片」。"""

    def __init__(
        self,
        days: int = 7,
        enable_movie: bool = True,
        enable_tv: bool = True,
        strict_dates: bool = False,
    ):
        self._days = max(1, int(days or 7))
        self._enable_movie = bool(enable_movie)
        self._enable_tv = bool(enable_tv)
        # 严格日期模式：必须能解析到「近 N 天内」的上线日期才推送；
        # 宽松模式：平台未公开日期时按本次首见处理（仍受永久去重保护，每条只推一次）
        self._strict_dates = bool(strict_dates)

    def is_type_enabled(self, mtype: str) -> bool:
        """该内容类型是否开启推送。"""
        if mtype == "movie":
            return self._enable_movie
        if mtype == "tv":
            return self._enable_tv
        return False

    @staticmethod
    def hit_exclude_keyword(name: str, raw: Dict[str, Any]) -> Optional[str]:
        """命中排除关键词时返回该关键词，否则返回 None。"""
        corpus = f"{name} {json.dumps(raw, ensure_ascii=False)[:800]}"
        for word in EXCLUDE_KEYWORDS:
            if word and word in corpus:
                return word
        return None

    @staticmethod
    def status_offline(raw: Dict[str, Any]) -> bool:
        """状态字段明确显示「未上线」时返回 True。"""
        # 爱奇艺等接口的 isAdvance 表示超前点映 / 预约，尚未正式上线
        if raw.get("isAdvance") in (1, "1", "true", "True", True):
            return True
        for key in ("status", "state", "tag", "tags", "label", "cornerLabel", "subTitle", "desc"):
            value = raw.get(key)
            if value is None:
                continue
            if isinstance(value, (list, tuple)):
                value = " ".join(str(v) for v in value)
            text = str(value)
            if not text:
                continue
            for word in STATUS_OFFLINE_WORDS:
                if word in text:
                    return True
        return False

    def is_recent(self, online: Optional[datetime]) -> bool:
        """判断上线时间是否落在「近 N 天内」（不含未来时间，未来即视为待播）。"""
        if online is None:
            return False
        now = datetime.now()
        if online > now:
            return False
        return online >= now - timedelta(days=self._days)

    def check(self, item: _MediaItem, raw: Dict[str, Any]) -> Tuple[bool, str]:
        """
        综合校验。

        :return: (是否通过, 未通过原因)；通过时原因为空字符串
        """
        if not self.is_type_enabled(item.mtype):
            return False, "内容类型未开启"

        keyword = self.hit_exclude_keyword(item.name, raw)
        if keyword:
            return False, f"命中排除词「{keyword}」"

        if self.status_offline(raw):
            return False, "状态为预告/待播"

        if item.mtype == "tv" and EPISODE_PATTERN.search(item.name):
            # 电视剧：标题带集数说明是「更新提醒」而非「首次上线」
            return False, "电视剧集数更新，非首次上线"

        online = parse_online_date(item.online_date)
        if online is not None:
            # 能解析到日期：必须落在近 N 天内且不是未来时间
            if not self.is_recent(online):
                return False, "上线日期不在时间范围内"
        elif self._strict_dates:
            # 严格模式：拿不到日期视为无法确认上线时间，直接丢弃
            return False, "上线日期缺失（严格模式）"
        # 宽松模式：平台未公开日期，按「本次首见」处理，配合永久去重只推送一次

        return True, ""


# ============================================================================
# 六、平台数据源
# ============================================================================


class _TmdbSource:
    """
    TMDB 数据源（推荐）。

    TMDB 提供「观看平台（Watch Providers）」数据，可以按
    「地区 CN + 平台（爱奇艺 / 优酷 / 腾讯视频）+ 上线日期区间」精确查询，
    并且每条都有明确的 release_date / first_air_date —— 这正好补上了
    三大平台公开接口「不返回上线日期」的短板。

    实现要点：
        1. provider_id 不硬编码：先调用 /watch/providers 列表按名称匹配，平台改名也不失效；
        2. provider_id 结果做进程内缓存，避免每次任务重复请求；
        3. 电视剧只取 first_air_date（首播日期），天然满足「仅首次上线提醒一次」。
    """

    # 地区：中国大陆
    REGION = "CN"

    # 平台在 TMDB 上的名称别名（小写匹配）
    PROVIDER_ALIASES: Dict[str, Tuple[str, ...]] = {
        "iqiyi": ("iqiyi", "爱奇艺"),
        "youku": ("youku", "优酷"),
        "tencent": ("tencent video", "腾讯视频", "tencent"),
    }

    # 需要排除的 TMDB 类型 ID：99=纪录片、10764=真人秀/综艺、10767=脱口秀
    EXCLUDE_GENRES: Dict[str, set] = {
        "movie": {99},
        "tv": {10764, 10767},
    }

    # 国内网络直连 api.themoviedb.org 普遍超时（实测 http 000），
    # 因此把可达镜像排在官方域名之前，逐个探测直到拿到数据
    DOMAIN_FALLBACKS: Tuple[str, ...] = ("api.tmdb.org", "api.themoviedb.org")

    def __init__(self):
        self._provider_cache: Dict[str, Dict[str, Optional[int]]] = {}
        self._lock = threading.Lock()
        # 上次请求成功的域名，后续请求直接复用，避免每次重新探测
        self._working_domain: str = ""
        # TMDB 是否仍提供中国大陆观看平台数据（None = 尚未探测）
        self._cn_supported: Optional[bool] = None

    # ------------------------------------------------------------------ 基础

    @classmethod
    def _candidate_domains(cls) -> List[str]:
        """按优先级返回待尝试的 API 域名（已去重）。

        顺序：MoviePilot 系统设置的 TMDB_API_DOMAIN → 国内可达镜像 → 官方域名。
        """
        domains: List[str] = []
        configured = ""
        if settings is not None:
            configured = str(getattr(settings, "TMDB_API_DOMAIN", "") or "").strip()
        for raw in (configured, *cls.DOMAIN_FALLBACKS):
            domain = raw.replace("https://", "").replace("http://", "").strip().rstrip("/")
            if domain and domain not in domains:
                domains.append(domain)
        return domains

    def _base_url(self) -> str:
        """当前可用的 API 根地址：优先复用上次成功的域名。"""
        if self._working_domain:
            return f"https://{self._working_domain}/3"
        return f"https://{self._candidate_domains()[0]}/3"

    @staticmethod
    def resolve_api_key(config_key: str = "") -> str:
        """
        解析 TMDB API Key：优先插件配置，其次 MoviePilot 系统设置。

        MoviePilot 本身就依赖 TMDB，绝大多数用户已在系统设置里填过 Key，
        因此这里留空即可自动复用。
        """
        if config_key:
            return str(config_key).strip()
        if settings is not None:
            return str(getattr(settings, "TMDB_API_KEY", "") or "").strip()
        return ""

    # ------------------------------------------------------- 中国大陆可用性

    def check_cn_region(self, api_key: str) -> bool:
        """
        探测 TMDB 是否仍然提供中国大陆（CN）的观看平台数据。

        实测结论（2026-10）：TMDB 的 /watch/providers/regions 已不再包含 CN，
        且带 watch_region=CN 查询观看平台列表会直接返回空数组 —— 即 TMDB
        已下线中国大陆的观看平台数据（其数据提供方 JustWatch 退出中国市场）。

        该方法只探测一次并缓存结果，用于把「数据源下线」与「网络故障 / Key 失效」
        区分开，避免把两者都笼统记成「请求失败」而误导排查方向。

        :param api_key: TMDB API Key
        :return: True 表示 CN 仍在支持地区列表内
        """
        if self._cn_supported is not None:
            return self._cn_supported
        if not api_key:
            return False

        for domain in self._candidate_domains():
            url = f"https://{domain}/3/watch/providers/regions?api_key={api_key}"
            try:
                data = load_json_or_none(http_request(url, headers=build_headers(),
                                                      timeout=15, retries=1) or "")
            except Exception as err:  # noqa: BLE001
                logger.warn(f"[影视上新] TMDB 地区列表请求失败（{domain}）：{err}")
                continue
            regions = (data or {}).get("results") or []
            if not regions:
                continue
            supported = any(
                str(r.get("iso_3166_1") or "").upper() == self.REGION for r in regions
            )
            self._cn_supported = supported
            if supported:
                logger.info(f"[影视上新] TMDB 观看平台支持地区包含 {self.REGION}（{domain}）")
            else:
                logger.warn(
                    f"[影视上新] TMDB 已不支持 {self.REGION} 地区（共 {len(regions)} 个地区，"
                    f"不含 {self.REGION}）。其中国大陆观看平台数据已下线（数据方 JustWatch 退出中国），"
                    f"爱奇艺 / 优酷 / 腾讯视频均无法通过 TMDB 观看平台接口查询，"
                    f"本插件将完全依赖各平台直抓数据源。这不是网络或 API Key 问题，无需排查代理。"
                )
            return supported

        # 全部域名都拿不到地区列表：无法判定，按「仍支持」处理，交由后续查询自然失败
        return True

    # ------------------------------------------------------------------ 平台ID

    def _provider_id(self, kind: str, platform_key: str, api_key: str) -> Optional[int]:
        """查询某平台在 TMDB 上的 provider_id（带缓存）。"""
        cache_key = f"{kind}"
        with self._lock:
            cached = self._provider_cache.get(cache_key)
        if cached is None:
            cached = self._load_providers(kind, api_key)
            # 只有解析到至少一个平台才写入缓存；
            # 否则一次网络抖动会把「全 null」永久缓存，后续任务不再重试
            if any(cached.values()):
                with self._lock:
                    self._provider_cache[cache_key] = cached
        return cached.get(platform_key)

    def _load_providers(self, kind: str, api_key: str) -> Dict[str, Optional[int]]:
        """拉取 watch providers 列表并按别名匹配三大平台。"""
        result: Dict[str, Optional[int]] = {key: None for key in self.PROVIDER_ALIASES}
        if not api_key:
            logger.error("[影视上新] TMDB API Key 为空，无法查询观看平台，"
                         "请在 MoviePilot 系统设置或插件配置中填写 TMDB API Key")
            return result

        last_error = ""
        for domain in self._candidate_domains():
            # 注意：这里不能带 watch_region=CN。
            # 实测带该参数时接口直接返回 {"results":[]}（CN 已从支持地区移除），
            # 不带则返回全球全部 provider（约 820 个）再自行按名称匹配。
            url = f"https://{domain}/3/watch/providers/{kind}?api_key={api_key}"
            data: Optional[Dict[str, Any]] = None
            try:
                text = http_request(url, headers=build_headers(), timeout=15, retries=1)
                data = load_json_or_none(text or "")
            except Exception as err:
                last_error = f"{domain} 请求异常：{err}"
                logger.warn(f"[影视上新] TMDB 观看平台列表请求失败（{domain}）：{err}")
                continue

            providers = (data or {}).get("results") or []
            if not providers:
                last_error = str((data or {}).get("status_message") or "返回空列表")
                logger.warn(f"[影视上新] TMDB 观看平台列表为空（{domain}）：{last_error}"
                            f"（多为 API Key 无效，或该地区数据已下线）")
                continue

            for provider in providers:
                name = str(provider.get("provider_name") or "").lower()
                for key, aliases in self.PROVIDER_ALIASES.items():
                    if result.get(key):
                        continue
                    for alias in aliases:
                        if alias in name:
                            result[key] = provider.get("provider_id")
                            break

            self._working_domain = domain
            if all(result.get(key) for key in self.PROVIDER_ALIASES):
                logger.info(f"[影视上新] TMDB 观看平台解析成功（{domain}）：{result}")
            else:
                sample = "、".join(
                    str(p.get("provider_name")) for p in providers[:30]
                )
                logger.warn(f"[影视上新] TMDB 观看平台部分未匹配（{domain}）：{result}；"
                            f"返回列表前 30 个：{sample}")
            return result

        logger.error(f"[影视上新] TMDB 观看平台列表在所有域名下均失败，"
                     f"最后错误：{last_error}；已尝试域名：{self._candidate_domains()}")
        return result

    # ------------------------------------------------------------------ 查询

    def fetch(
        self,
        platform_key: str,
        platform_label: str,
        mtype: str,
        days: int,
        api_key: str,
    ) -> List[_MediaItem]:
        """
        查询「近 N 天内、在中国大陆该平台上线的」电影 / 剧集。

        :param platform_key: iqiyi / youku / tencent
        :param platform_label: 平台中文名
        :param mtype: movie / tv
        :param days: 近 N 天
        :param api_key: TMDB API Key
        """
        kind = "movie" if mtype == "movie" else "tv"

        # TMDB 已下线 CN 观看平台数据：此时即便解析到 provider_id，
        # discover 带 watch_region=CN 也必然返回 0 条（实测 total_results=0），
        # 不带 watch_region 又会让 with_watch_providers 被忽略（返回全球全量）。
        # 因此直接短路，避免每平台每类型白跑两次请求。
        if not self.check_cn_region(api_key):
            logger.info(
                f"[影视上新] TMDB 无 {self.REGION} 地区观看平台数据，"
                f"{platform_label} 跳过 TMDB 查询，改用平台直抓数据源"
            )
            return []

        provider_id = self._provider_id(kind, platform_key, api_key)
        if not provider_id:
            logger.warn(
                f"[影视上新] TMDB 未找到 {platform_label} 的观看平台 ID，"
                f"该平台本次改用内置数据源"
            )
            return []

        today = datetime.now().date()
        start = today - timedelta(days=max(1, int(days)) - 1)
        date_from, date_to = start.isoformat(), today.isoformat()

        params = {
            "api_key": api_key,
            "language": "zh-CN",
            "sort_by": "release_date.desc" if kind == "movie" else "first_air_date.desc",
            "include_adult": "false",
            "page": 1,
            "watch_region": self.REGION,
            "with_watch_providers": provider_id,
        }
        if kind == "movie":
            params["release_date.gte"] = date_from
            params["release_date.lte"] = date_to
        else:
            params["first_air_date.gte"] = date_from
            params["first_air_date.lte"] = date_to

        url = f"{self._base_url()}/discover/{kind}?{urlencode(params)}"
        text = http_request(url, headers=build_headers())
        data = load_json_or_none(text or "")
        if not isinstance(data, dict):
            return []

        exclude = self.EXCLUDE_GENRES.get(kind, set())
        items: List[_MediaItem] = []
        for raw in data.get("results", []) or []:
            name = (raw.get("title") or raw.get("name")
                    or raw.get("original_title") or raw.get("original_name") or "")
            if not name:
                continue
            # 排除纪录片 / 综艺 / 脱口秀
            if set(raw.get("genre_ids") or []) & exclude:
                continue
            online_date = raw.get("release_date") or raw.get("first_air_date") or ""
            items.append(
                _MediaItem(
                    platform=platform_key,
                    platform_label=platform_label,
                    mtype=mtype,
                    mtype_label=CONTENT_TYPES.get(mtype, "影视"),
                    name=str(name).strip(),
                    year=extract_year(online_date),
                    online_date=str(online_date),
                    extra={"tmdb_id": raw.get("id"), "genre_ids": raw.get("genre_ids")},
                )
            )
        return items


_TMDB_SOURCE: Optional[_TmdbSource] = None
_TMDB_LOCK = threading.Lock()


def get_tmdb_source() -> _TmdbSource:
    """获取 TMDB 数据源单例（provider_id 缓存需要跨任务复用）。"""
    global _TMDB_SOURCE
    with _TMDB_LOCK:
        if _TMDB_SOURCE is None:
            _TMDB_SOURCE = _TmdbSource()
        return _TMDB_SOURCE


# ============================================================================
# 六·二、上线日期核验闸门（保证推送的是「近期真实上线」，而非热度榜老剧）
# ============================================================================


class _ReleaseVerifier:
    """
    用 TMDB 精确同名记录核对每条候选的真实首播 / 上映日期。

    背景：三大平台公开榜单是「热度榜」而非「上新榜」，不返回上线日期，
    且会把多年前的老剧、演员名、导航文字混进候选。旧版在宽松日期模式下
    对无日期条目一律放行，实测 2026-11 的 39 条推送中仅约 15% 是近 7 天上新。

    本类作为统一闸门：
      - TMDB 查不到精确同名的电影 / 剧集记录 -> 丢弃（演员名、广告、导航行、未收录微短剧）
      - 没有 first_air_date / release_date -> 丢弃（无法确认上线时间）
      - 日期在未来 -> 丢弃（仅定档、尚未上线）
      - 日期早于「近 N 天」 -> 丢弃（老剧）
      - 通过后回填真实日期与年份，推送文案即可显示上线时间

    查询结果按标题缓存 7 天，避免每天重复请求 TMDB。
    """

    CACHE_FILE = "tmdb_release_cache.json"
    CACHE_TTL_SECONDS = 7 * 86400

    def __init__(self, api_key: str, days: int, data_path: Optional[Path] = None):
        self._api_key = (api_key or "").strip()
        self._days = max(1, int(days or 7))
        self._cache: Dict[str, Dict[str, Any]] = {}
        self._cache_path: Optional[Path] = (
            Path(data_path) / self.CACHE_FILE if data_path else None
        )
        self._lock = threading.Lock()
        self.stats: Dict[str, int] = {
            "核验": 0, "通过": 0, "无同名作品": 0, "无上线日期": 0,
            "仅定档未上线": 0, "非近期上线": 0, "查询失败": 0,
        }
        self._load_cache()

    def _load_cache(self) -> None:
        if not self._cache_path or not self._cache_path.exists():
            return
        try:
            data = json.loads(self._cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._cache = {k: v for k, v in data.items() if isinstance(v, dict)}
        except Exception as err:
            logger.debug(f"[影视上新] 上线日期缓存读取失败：{err}")

    def _save_cache(self) -> None:
        if not self._cache_path:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(
                json.dumps(self._cache, ensure_ascii=False, indent=1), encoding="utf-8"
            )
        except Exception as err:
            logger.debug(f"[影视上新] 上线日期缓存写入失败：{err}")

    @staticmethod
    def _cache_fresh(info: Dict[str, Any]) -> bool:
        try:
            ts = float(info.get("ts") or 0)
        except (TypeError, ValueError):
            return False
        return ts > 0 and (time.time() - ts) < _ReleaseVerifier.CACHE_TTL_SECONDS

    def _lookup(self, name: str) -> Dict[str, Any]:
        """查 TMDB，返回 {date, name, type, ts}；无精确同名时 date 为空。"""
        empty: Dict[str, Any] = {"date": "", "name": "", "type": "", "ts": time.time()}
        if not self._api_key:
            return empty
        wanted = normalize_name(name)
        for domain in _TmdbSource._candidate_domains():
            url = (
                f"https://{domain}/3/search/multi?api_key={self._api_key}"
                f"&language=zh-CN&query={quote(name)}&page=1"
            )
            try:
                text = http_request(url, timeout=20, retries=1)
                data = load_json_or_none(text or "") or {}
                rows = [
                    x for x in (data.get("results") or [])
                    if isinstance(x, dict) and x.get("media_type") in ("movie", "tv")
                ]
                exact = [
                    x for x in rows
                    if normalize_name(x.get("name") or x.get("title") or "") == wanted
                ]
                if not exact:
                    # 域名可达但无精确同名：换域名结果相同，无需再试
                    return empty
                hit = exact[0]
                return {
                    "date": hit.get("first_air_date") or hit.get("release_date") or "",
                    "name": hit.get("name") or hit.get("title") or "",
                    "type": hit.get("media_type") or "",
                    "ts": time.time(),
                }
            except Exception as err:
                logger.debug(f"[影视上新] TMDB 日期核验失败（{domain}）：{err}")
                continue
        self.stats["查询失败"] += 1
        return empty

    def verify(self, item: _MediaItem) -> Tuple[bool, str]:
        """核验单条候选；通过时回填 online_date / year。

        1.3.1 起优先信任「来源平台自带的精确上线日期」（爱奇艺 period、腾讯 publish_date、
        优酷上线时间标签）：平台自己的日期比 TMDB 更及时准确，且能覆盖 TMDB 未收录的国产新剧。
        只有在没有平台日期时，才退回 TMDB 精确同名核验。
        """
        self.stats["核验"] += 1
        today = datetime.now().date()

        # 1.3.1 平台权威日期通道：日期在近 N 天内且非未来 -> 直接通过
        platform_date = str(item.extra.get("platform_date") or "").strip()
        if platform_date:
            try:
                rel = datetime.strptime(platform_date, "%Y-%m-%d").date()
            except ValueError:
                rel = None
            if rel is not None:
                if rel > today:
                    self.stats["仅定档未上线"] += 1
                    return False, f"平台标注日期为未来（{platform_date}）"
                if (today - rel).days > self._days:
                    self.stats["非近期上线"] += 1
                    return False, f"平台标注日期非近期（{platform_date}）"
                item.online_date = platform_date
                item.year = platform_date[:4]
                item.extra["verify_source"] = "platform_date"
                self.stats["通过"] += 1
                return True, ""

        if not self._api_key:
            self.stats["查询失败"] += 1
            return False, "未配置 TMDB API Key，无法核对上线日期"

        key = normalize_name(item.name)
        if not key:
            self.stats["无同名作品"] += 1
            return False, "标题为空"

        with self._lock:
            info = self._cache.get(key)
            fresh = bool(info) and self._cache_fresh(info)
        if not fresh:
            info = self._lookup(item.name)
            with self._lock:
                self._cache[key] = info
                self._save_cache()

        date_text = str(info.get("date") or "")
        matched_name = str(info.get("name") or "")
        if not date_text or not matched_name or normalize_name(matched_name) != key:
            # 1.3.1 平台明确标记「新上线」但 TMDB 无同名（国产新剧 TMDB 覆盖差）：
            # 信任平台权威信号放行，日期留空，推送文案显示「近期上线」
            if item.extra.get("platform_fresh"):
                item.extra["verify_source"] = "platform_fresh"
                self.stats["通过"] += 1
                return True, ""
            self.stats["无同名作品"] += 1
            return False, "TMDB 无精确同名影视作品（疑似演员名/广告/未收录）"

        try:
            release = datetime.strptime(date_text, "%Y-%m-%d").date()
        except ValueError:
            self.stats["无上线日期"] += 1
            return False, f"上线日期格式异常：{date_text}"

        today = datetime.now().date()
        if release > today:
            self.stats["仅定档未上线"] += 1
            return False, f"仅定档未上线（{date_text}）"
        age = (today - release).days
        if age > self._days:
            self.stats["非近期上线"] += 1
            return False, f"非近期上线（首播 {date_text}，距今 {age} 天）"

        # 通过：回填真实日期与年份，推送文案会显示上线时间
        item.online_date = date_text
        item.year = date_text[:4]
        item.extra["tmdb_release_date"] = date_text
        item.extra["tmdb_media_type"] = str(info.get("type") or "")
        self.stats["通过"] += 1
        return True, ""


class _PlatformFetcher:
    """
    平台抓取器基类。

    每个平台按顺序尝试若干候选数据源（TMDB / 聚合 API 优先，平台内置接口与 HTML 兜底），
    任一条通道成功即可返回数据；全部失败时返回空列表，由上层记录日志。
    """

    platform_key: str = ""
    platform_label: str = ""

    # 候选数据源：{内容类型: [ {url, method, json, referer, kind} ... ]}
    ENDPOINTS: Dict[str, List[Dict[str, Any]]] = {}

    def fetch(
        self,
        mtype: str,
        api_base: str = "",
        api_token: str = "",
        tmdb_key: str = "",
        days: int = 7,
        extra: Optional[Dict[str, Any]] = None,
    ) -> List[_MediaItem]:
        """
        抓取指定内容类型的新上线内容。

        数据源优先级：
            1. TMDB（有精确上线日期，优先）
            2. 用户自定义的第三方影视聚合 API
            3. 平台内置公开接口 / HTML 页面兜底

        :param mtype: movie / tv
        :param api_base: 用户自定义的第三方影视聚合 API 地址，支持 {platform}/{type} 占位符
        :param api_token: 自定义 API 的 Bearer Token（可选）
        :param tmdb_key: TMDB API Key，为空表示不使用 TMDB
        :param days: 只取近 N 天内上线的内容
        :param extra: 平台专属的附加配置（如优酷开放平台的 client_id）
        """
        items: List[_MediaItem] = []

        # 6.0 优先使用 TMDB：按「观看平台 + 地区 + 上线日期区间」精确查询
        if tmdb_key:
            try:
                items = get_tmdb_source().fetch(self.platform_key, self.platform_label,
                                                mtype, days, tmdb_key)
            except Exception as err:
                logger.warn(f"[影视上新] TMDB 查询 {self.platform_label} 失败：{err}")
            if items:
                logger.info(
                    f"[影视上新] {self.platform_label}·{CONTENT_TYPES.get(mtype)} "
                    f"TMDB 返回 {len(items)} 条候选"
                )
                return items

        # 6.1 其次使用用户配置的第三方聚合 API
        if api_base:
            items = self._fetch_from_custom_api(mtype, api_base, api_token)
            if items:
                logger.info(
                    f"[影视上新] {self.platform_label}·{CONTENT_TYPES.get(mtype)} "
                    f"自定义聚合API 返回 {len(items)} 条候选"
                )
                return items

        # 6.2 逐个尝试内置候选数据源
        for endpoint in self.ENDPOINTS.get(mtype, []):
            try:
                text = http_request(
                    url=endpoint["url"],
                    method=endpoint.get("method", "GET"),
                    json_body=endpoint.get("json"),
                    headers=build_headers(endpoint.get("referer", "")),
                )
                if not text:
                    continue
                raw_items = self._parse_response(text, endpoint.get("kind", "auto"), mtype)
                for raw in raw_items:
                    item = self._to_media_item(raw, mtype)
                    if item:
                        items.append(item)
                if items:
                    logger.info(
                        f"[影视上新] {self.platform_label}·{CONTENT_TYPES.get(mtype)} "
                        f"数据源 {endpoint['url']} 解析到 {len(items)} 条候选"
                    )
                    break
            except Exception as err:
                logger.warn(
                    f"[影视上新] {self.platform_label} 数据源 {endpoint.get('url')} 解析失败：{err}"
                )
                logger.debug(traceback.format_exc())
        return items

    # ---------------------------------------------------------------- 内部方法

    def _fetch_from_custom_api(self, mtype: str, api_base: str, api_token: str) -> List[_MediaItem]:
        """调用用户自定义的影视聚合 API（需返回 JSON，字段由通用解析器适配）。"""
        url = str(api_base).replace("{platform}", self.platform_key).replace("{type}", mtype)
        headers = build_headers()
        if api_token:
            headers["Authorization"] = f"Bearer {api_token}"
        try:
            text = http_request(url, headers=headers)
            if not text:
                return []
            raw_items = self._parse_response(text, "json", mtype)
            return [item for item in (self._to_media_item(raw, mtype) for raw in raw_items) if item]
        except Exception as err:
            logger.warn(f"[影视上新] 自定义聚合API 调用失败：{err}")
            return []

    def _select_subtree(self, data: Any, mtype: str) -> Any:
        """
        按内容类型裁剪数据结构（钩子方法，供具体平台重写）。

        默认返回原始数据；腾讯视频等多频道接口需要按频道筛掉综艺、动漫等无关榜单。
        """
        return data

    def _parse_response(self, text: str, kind: str = "auto", mtype: str = "movie") -> List[Dict[str, Any]]:
        """把响应文本解析为原始条目的字典列表。"""
        bucket: List[Dict[str, Any]] = []

        if kind in ("auto", "json"):
            data = load_json_or_none(text)
            if data is not None:
                walk_json_for_items(self._select_subtree(data, mtype), bucket)

        # JSON 解析无结果时，尝试从 HTML 内嵌数据 / 链接标签中提取
        if not bucket and kind in ("auto", "html"):
            for embedded in extract_embedded_json(text):
                walk_json_for_items(self._select_subtree(embedded, mtype), bucket)
        if not bucket:
            bucket.extend(extract_html_anchor_items(text))

        # 去重（同一条数据可能被多个字段重复收录）
        unique: List[Dict[str, Any]] = []
        seen = set()
        for raw in bucket:
            title = str(raw.get("title") or raw.get("name") or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            unique.append(raw)
        return unique

    def _to_media_item(self, raw: Dict[str, Any], default_mtype: str) -> Optional[_MediaItem]:
        """把一条原始数据转换为 _MediaItem（无法识别标题时返回 None）。"""
        name = str(raw.get("title") or raw.get("name") or "").strip()
        if not name:
            return None

        mtype = detect_mtype(raw, default_mtype)
        date_value = get_first(raw, DATE_KEYS)
        online_dt = parse_online_date(date_value)
        year = str(get_first(raw, YEAR_KEYS) or "")
        if not year:
            year = extract_year(name, online_dt.year if online_dt else "")

        extra = {k: raw.get(k) for k in list(raw.keys())[:12]}
        # 1.3.1 平台权威信号：来源自带精确上线日期 / 平台上新标记
        if online_dt is not None:
            extra["platform_date"] = online_dt.strftime("%Y-%m-%d")
        if raw.get("_youku_fresh") or str(raw.get("updateTips") or "") in ("新上线", "有更新"):
            extra["platform_fresh"] = True
        if raw.get("_youku_tags"):
            extra["platform_tags"] = raw.get("_youku_tags")

        return _MediaItem(
            platform=self.platform_key,
            platform_label=self.platform_label,
            mtype=mtype,
            mtype_label=CONTENT_TYPES.get(mtype, "影视"),
            name=name,
            year=year,
            online_date=online_dt.strftime("%Y-%m-%d") if online_dt else "",
            extra=extra,
        )


class _IQiyiFetcher(_PlatformFetcher):
    """爱奇艺数据源。"""

    platform_key = "iqiyi"
    platform_label = "爱奇艺"

    # 说明：爱奇艺公开的「上新榜」接口已下线，这里使用仍可用的片库推荐接口
    # （channel_id=1 电影 / channel_id=2 电视剧）作为主通道，页面作为兜底。
    ENDPOINTS = {
        "movie": [
            {
                "url": "https://pcw-api.iqiyi.com/search/recommend/list?channel_id=1&data_type=1"
                       "&mode=11&page_id=1&ret_num=48&session=1",
                "method": "GET", "kind": "auto", "referer": "https://www.iqiyi.com/dianying/",
            },
            {
                "url": "https://www.iqiyi.com/dianying/",
                "method": "GET", "kind": "html", "referer": "https://www.iqiyi.com/",
            },
        ],
        "tv": [
            {
                "url": "https://pcw-api.iqiyi.com/search/recommend/list?channel_id=2&data_type=1"
                       "&mode=11&page_id=1&ret_num=48&session=1",
                "method": "GET", "kind": "auto", "referer": "https://www.iqiyi.com/dianshiju/",
            },
            {
                "url": "https://www.iqiyi.com/dianshiju/",
                "method": "GET", "kind": "html", "referer": "https://www.iqiyi.com/",
            },
        ],
    }


class _YoukuFetcher(_PlatformFetcher):
    """优酷数据源。

    优酷旧分类页（/category/show/c_96|c_97*.html）已整体下线：实测全部 301/302
    跳转到 /ku/webhome 首页，且内容为前端渲染，HTML 抓取通道不再产出任何数据。
    因此这里补充「优酷开放平台 v2」通道，需用户自行申请 client_id 后填到插件配置。
    未配置 client_id 时，优酷仍可走 TMDB 通道（TMDB 上有 Youku 观看平台）。
    """

    platform_key = "youku"
    platform_label = "优酷"

    # 优酷开放平台 v2：实测端点存活，缺少 client_id 时返回 code 1004
    OPENAPI_URL = "https://openapi.youku.com/v2/shows/by_category.json"
    OPENAPI_CATEGORIES = {"movie": "电影", "tv": "电视剧"}

    ENDPOINTS = {
        "movie": [
            {
                "url": "https://www.youku.com/category/show/c_96_s_1_d_1.html",
                "method": "GET", "kind": "auto", "referer": "https://www.youku.com/",
            },
            {
                "url": "https://www.youku.com/category/show/c_96.html",
                "method": "GET", "kind": "auto", "referer": "https://www.youku.com/",
            },
            {
                "url": "https://list.youku.com/category/show/c_96.html",
                "method": "GET", "kind": "html", "referer": "https://www.youku.com/",
            },
        ],
        "tv": [
            {
                "url": "https://www.youku.com/category/show/c_97_s_1_d_1.html",
                "method": "GET", "kind": "auto", "referer": "https://www.youku.com/",
            },
            {
                "url": "https://www.youku.com/category/show/c_97.html",
                "method": "GET", "kind": "auto", "referer": "https://www.youku.com/",
            },
            {
                "url": "https://list.youku.com/category/show/c_97.html",
                "method": "GET", "kind": "html", "referer": "https://www.youku.com/",
            },
        ],
    }

    # 1.3.1 新增：优酷 SSR 新片 / 频道页（window.__INITIAL_DATA__ 内嵌数据，免鉴权）
    SSR_PAGES = {
        "movie": ["https://www.youku.com/ku/webmovie", "https://www.youku.com/ku/new"],
        "tv": ["https://www.youku.com/ku/webtv", "https://www.youku.com/ku/new"],
    }

    def fetch(
        self,
        mtype: str,
        api_base: str = "",
        api_token: str = "",
        tmdb_key: str = "",
        days: int = 7,
        extra: Optional[Dict[str, Any]] = None,
    ) -> List[_MediaItem]:
        """优先 SSR 内嵌数据（含平台 updateTips），再走通用通道，最后开放平台兜底。"""
        # 1.3.1 SSR 通道：实测 /ku/webtv（热播+即将上线）、/ku/webmovie、/ku/new
        # 均返回 window.__INITIAL_DATA__，含 updateTips 权威上新标记
        items = self._fetch_ssr(mtype)
        if items:
            logger.info(f"[影视上新] 优酷·{CONTENT_TYPES.get(mtype)} "
                        f"SSR 内嵌数据返回 {len(items)} 条候选")
            return items

        items = super().fetch(
            mtype=mtype, api_base=api_base, api_token=api_token,
            tmdb_key=tmdb_key, days=days, extra=extra,
        )
        if items:
            return items

        client_id = str((extra or {}).get("youku_client_id") or "").strip()
        if not client_id:
            logger.warn("[影视上新] 优酷 SSR 与通用通道均无数据，且未配置开放平台 client_id，"
                        "本次无候选")
            return []

        items = self._fetch_openapi(mtype, client_id)
        if items:
            logger.info(f"[影视上新] 优酷·{CONTENT_TYPES.get(mtype)} "
                        f"开放平台返回 {len(items)} 条候选")
        return items

    def _fetch_ssr(self, mtype: str) -> List[_MediaItem]:
        """抓取优酷 SSR 频道页的 __INITIAL_DATA__ 内嵌数据。"""
        items: List[_MediaItem] = []
        for url in self.SSR_PAGES.get(mtype, []):
            try:
                text = http_request(url, headers=build_headers("https://www.youku.com/"))
                if not text:
                    continue
                parsed: List[Dict[str, Any]] = []
                # 直接正则抓取内嵌 JSON，交 load_json_or_none 做 undefined 清洗
                for match in re.finditer(
                    r"window\.__INITIAL_DATA__\s*=\s*(\{.*?\})\s*;?\s*</script>",
                    text, re.S,
                ):
                    data = load_json_or_none(match.group(1))
                    if data is not None:
                        parsed.extend(extract_youku_items(data))
                for raw in parsed:
                    item = self._to_media_item(raw, mtype)
                    if item:
                        items.append(item)
                if items:
                    break
            except Exception as err:
                logger.warn(f"[影视上新] 优酷 SSR 抓取失败 {url}：{err}")
        return items

    def _fetch_openapi(self, mtype: str, client_id: str) -> List[_MediaItem]:
        """通过优酷开放平台 v2 按分类拉取节目列表。"""
        category = self.OPENAPI_CATEGORIES.get(mtype, "")
        if not category:
            return []
        params = {
            "client_id": client_id,
            "category": category,
            "page": 1,
            "count": 50,
            "orderby": "published",
        }
        url = f"{self.OPENAPI_URL}?{urlencode(params)}"
        try:
            text = http_request(url, headers=build_headers("https://www.youku.com/"))
            data = load_json_or_none(text or "")
        except Exception as err:
            logger.warn(f"[影视上新] 优酷开放平台请求失败：{err}")
            return []
        if not isinstance(data, dict):
            return []
        if data.get("error"):
            logger.warn(f"[影视上新] 优酷开放平台返回错误：{data.get('error')}")
            return []

        raw_items = data.get("shows") or data.get("videos") or []
        items: List[_MediaItem] = []
        for raw in raw_items:
            if not isinstance(raw, dict):
                continue
            item = self._to_media_item(raw, mtype)
            if item:
                items.append(item)
        return items


class _TencentFetcher(_PlatformFetcher):
    """腾讯视频数据源。"""

    platform_key = "tencent"
    platform_label = "腾讯视频"

    URL = "https://pbaccess.video.qq.com/trpc.videosearch.hot_rank.HotRankServantHttp/HotRankHttp"

    # 腾讯视频榜单：navItemList 中 tabId=1 电影、tabId=2 电视剧
    TAB_IDS = {"movie": {"1"}, "tv": {"2"}}

    ENDPOINTS = {
        "movie": [
            {
                "url": URL,
                "method": "POST",
                "json": {"pageNum": 0, "pageSize": 50, "hotRankType": 1},
                "kind": "auto",
                "referer": "https://v.qq.com/channel/movie",
            },
            {
                "url": "https://v.qq.com/channel/movie",
                "method": "GET", "kind": "html", "referer": "https://v.qq.com/",
            },
        ],
        "tv": [
            {
                "url": URL,
                "method": "POST",
                "json": {"pageNum": 0, "pageSize": 50, "hotRankType": 1},
                "kind": "auto",
                "referer": "https://v.qq.com/channel/tv",
            },
            {
                "url": "https://v.qq.com/channel/tv",
                "method": "GET", "kind": "html", "referer": "https://v.qq.com/",
            },
        ],
    }

    # 1.3.1 新增：频道页 getPage 接口（HotRank 电影 tab 服务端恒空时的替代通道）
    GETPAGE_URL = ("https://pbaccess.video.qq.com/trpc.vector_layout.page_view."
                   "PageService/getPage")
    CHANNEL_IDS = {"movie": "100173", "tv": "100113"}

    def fetch(
        self,
        mtype: str,
        api_base: str = "",
        api_token: str = "",
        tmdb_key: str = "",
        days: int = 7,
        extra: Optional[Dict[str, Any]] = None,
    ) -> List[_MediaItem]:
        """先走通用通道（HotRank 等），无候选时用频道页 getPage 兜底。"""
        items = super().fetch(
            mtype=mtype, api_base=api_base, api_token=api_token,
            tmdb_key=tmdb_key, days=days, extra=extra,
        )
        if items:
            return items
        items = self._fetch_getpage(mtype)
        if items:
            logger.info(f"[影视上新] 腾讯·{CONTENT_TYPES.get(mtype)} "
                        f"频道页 getPage 返回 {len(items)} 条候选")
        return items

    def _fetch_getpage(self, mtype: str) -> List[_MediaItem]:
        """复现腾讯频道页 __channel_prefetch__ 的 getPage 请求。"""
        channel_id = self.CHANNEL_IDS.get(mtype)
        if not channel_id:
            return []
        guid = "".join(random.choice(string.ascii_lowercase + string.digits)
                       for _ in range(6)) + "-nne1"
        url = (f"{self.GETPAGE_URL}?video_appid=3000010"
               f"&vversion_platform=2&vdevice_guid={guid}")
        params = {
            "page_type": "channel", "page_id": channel_id, "scene": "channel",
            "new_mark_label_enabled": "1", "vl_to_mvl": "", "ad_exp_ids": "",
            "ams_cookies": "",
            "ad_trans_data": json.dumps({"ad_request_id": "wb", "game_sessions": []}),
            "skip_privacy_types": "0", "support_click_scan": "1",
        }
        bp = {
            "params": {
                "platform_id": "2", "caller_id": "3000010", "data_mode": "default",
                "user_mode": "default", "specified_strategy": "",
                "page_type": "channel", "page_id": channel_id, "scene": "channel",
                "new_mark_label_enabled": "1",
            },
            "scene": "channel", "app_version": "", "abtest_bypass_id": guid,
        }
        body = json.dumps({"page_params": params, "page_bypass_params": bp,
                           "page_context": None}).encode("utf-8")
        headers = build_headers("https://v.qq.com/channel/movie")
        headers.update({"Content-Type": "application/json", "Origin": "https://v.qq.com"})
        try:
            text = http_request(url, method="POST", json_body=json.loads(body.decode("utf-8")),
                                headers=headers)
            data = load_json_or_none(text or "")
        except Exception as err:
            logger.warn(f"[影视上新] 腾讯 getPage 请求失败：{err}")
            return []
        if not isinstance(data, dict):
            return []

        raw_items: List[Dict[str, Any]] = []
        seen = set()

        def walk(node: Any, depth: int = 0) -> None:
            if depth > 16:
                return
            if isinstance(node, dict):
                title = (node.get("mz_title") or node.get("title_pc")
                         or node.get("title"))
                if isinstance(title, str) and title.strip() and title not in seen:
                    seen.add(title)
                    enriched = dict(node)
                    enriched["title"] = title.strip()
                    raw_items.append(enriched)
                for value in node.values():
                    walk(value, depth + 1)
            elif isinstance(node, list):
                for value in node[:500]:
                    walk(value, depth + 1)

        walk(data.get("data", {}))
        items: List[_MediaItem] = []
        for raw in raw_items:
            item = self._to_media_item(raw, mtype)
            if item:
                items.append(item)
        return items

    def _select_subtree(self, data: Any, mtype: str) -> Any:
        """只保留指定频道的榜单，避免把综艺、动漫、纪录片榜的内容混进来。"""
        nav = find_list_by_key(data, "navItemList")
        if not nav:
            return data
        wanted = self.TAB_IDS.get(mtype, set())
        selected = [item for item in nav if isinstance(item, dict) and str(item.get("tabId")) in wanted]
        return selected or data


FETCHERS: Dict[str, _PlatformFetcher] = {
    "iqiyi": _IQiyiFetcher(),
    "youku": _YoukuFetcher(),
    "tencent": _TencentFetcher(),
}


# ============================================================================
# 六·五、云盘资源数据源（金山文档每日更新表 → GitHub Actions 生成 JSON → 本插件拉取）
# ============================================================================

# 默认拉取仓库内的快照（由仓库的 GitHub Actions 每天自动从金山文档生成）
DEFAULT_KDOCS_DATA_URL = (
    "https://raw.githubusercontent.com/hmily91/MoviePilot-Plugins/main/data/kdocs_new.json"
)

# 云盘快照里需要剔除的行：网盘链接、推广、时间点、导航说明等
_KDOCS_NOISE_RE = re.compile(
    r"^https?://|pan\.quark|pan\.xunlei|夸克|迅雷|^●|^【?\d{1,2}[:：]\d{2}】?$"
    r"|合集|微博|抖音|QQ|赞赏|防走丢|红包|会员|外卖|进群|搜索方法|注意[:：]|转存"
    r"|^\.\S*更新的?$|拼音更新|\d+\s*(部|个)$|更新的$|未命名|正在协作|个字$"
    r"|^[-—=—-]+$|^&nbsp;$|^创建$|^更新$|^今天\s*\d{1,2}[:：]\d{2}$|^\d{1,2}[:：]\d{2}$"
)


class _KdocsCloudSource:
    """
    云盘资源数据源。

    金山文档分享页需要浏览器渲染，插件端无法直接抓取；
    由插件仓库的 GitHub Actions 每天定时渲染文档并生成 JSON 快照，
    本源只负责下载快照并解析为 _MediaItem。
    """

    platform_key = "clouddisk"
    platform_label = "云盘资源"

    @classmethod
    def fetch(cls, days: int, data_url: str = "") -> List[_MediaItem]:
        """下载快照 JSON 并解析出最近 N 天的条目。"""
        url = (data_url or "").strip() or DEFAULT_KDOCS_DATA_URL
        text = cls._download(url) or cls._download(DEFAULT_KDOCS_DATA_URL)
        if not text:
            logger.warn("[影视上新] 云盘资源快照拉取失败，本次跳过该数据源")
            return []

        try:
            payload = json.loads(strip_jsonp(text))
        except Exception as err:
            logger.warn(f"[影视上新] 云盘资源快照解析失败：{err}")
            return []
        sections = payload.get("sections") or {}
        if not sections:
            logger.info("[影视上新] 云盘资源快照为空")
            return []

        now = datetime.now()
        earliest = now.date() - timedelta(days=max(1, days) - 1)
        items: List[_MediaItem] = []
        for section_date, titles in sections.items():
            online = parse_online_date(str(section_date))
            if not online or online.date() < earliest:
                continue  # 只保留最近 N 天的分节
            online_str = online.strftime("%Y-%m-%d")
            for raw_title in titles or []:
                # 兼容两种条目：纯字符串（旧格式）/ {"name":..., "type":...}（CI 新格式，带分类）
                if isinstance(raw_title, dict):
                    title = str(raw_title.get("name") or "").strip()
                    hint_type = str(raw_title.get("type") or "").strip()
                else:
                    title = str(raw_title or "").strip()
                    hint_type = ""
                if not title or _KDOCS_NOISE_RE.search(title):
                    continue
                if re.match(DATE_LINE_RE, title):
                    continue  # 混入的下一节标题行
                mtype = hint_type if hint_type in ("movie", "tv") else (
                    "movie" if cls._looks_like_movie(title) else "tv"
                )
                name = cls._clean_title(title)
                if not name:
                    continue
                items.append(_MediaItem(
                    platform=cls.platform_key,
                    platform_label=cls.platform_label,
                    mtype=mtype,
                    mtype_label="电影" if mtype == "movie" else "电视剧",
                    name=name,
                    year=extract_year(title),
                    online_date=online_str,
                    extra={"source": "kdocs", "section": str(section_date), "raw": title[:120]},
                ))
        logger.info(f"[影视上新] 云盘资源：解析到 {len(items)} 条候选（快照更新时间 {payload.get('updated_at', '未知')}）")
        return items

    @staticmethod
    def _looks_like_movie(title: str) -> bool:
        """根据片名特征判断是否电影（云盘快照里电影一般带【电影上线】或片名+年份+地区类型）。"""
        if "电影上线" in title or "【电影" in title:
            return True
        # 形如 "名称 (2026)][美国 动作 科幻 4K]" 的电影命名风格
        if re.search(r"[\]］]\s*[\[（(]?\d{4}[\)）]?[\]］]", title):
            return True
        return False

    @staticmethod
    def _clean_title(title: str) -> str:
        """
        清洗片名，去掉画质/集数/来源等附加信息，只留主名。

        例：
            "仙逆 年番 4K 更新至 162"           -> "仙逆 年番"
            "无可替代 4K【超前全 20 集】"        -> "无可替代"
            "蜘蛛侠：崭新之日 (2026)][美国 动作 科幻 4K][IMAX][汤姆·赫兰德、赞达亚]【电影上线】"
                                              -> "蜘蛛侠：崭新之日"
        """
        text = title.strip()
        # 去掉【电影上线】等标记（避免触发内容过滤的「上线」排除词）与【..】说明块
        text = re.sub(r"【[^】]*】", "", text)
        # 去掉 "][...][..." 资源描述块（电影命名风格）
        text = re.sub(r"\]\s*\[[^\]]*\]", "", text)
        # 去掉 "更新至 xx / 第 xx 集 / 全 xx 集" 等集数信息
        text = EPISODE_PATTERN.sub("", text)
        text = re.sub(r"全\s*\d+\s*集|全集|完结", "", text)
        # 去掉画质与来源尾巴：4K / 2160p / HDR / 年番保留（属作品名一部分则不动，仅去掉画质词）
        text = re.sub(r"\b(4K|8K|2160p|1080p|720p|HDR|杜比|IMAX)\b", "", text, flags=re.IGNORECASE)
        text = re.sub(r"(4K|8K|2160p|1080p|720p|HDR)", "", text, flags=re.IGNORECASE)
        # 去掉年份（年份单独存 year 字段，避免重复）
        text = re.sub(r"[\(（\[【]?\s*(19|20)\d{2}\s*[\)）\]】]?", "", text)
        # 收尾清理
        text = re.sub(r"[\]］〕]+$", "", text).strip(" 　:-·、，,")
        return text.strip()

    @staticmethod
    def _download(url: str) -> Optional[str]:
        """下载快照，优先直连，失败时尝试宿主 GITHUB_PROXY 加速。"""
        text = http_request(url, timeout=25, retries=1)
        if text:
            return text
        try:
            proxy = str(getattr(settings, "GITHUB_PROXY", "") or "").strip()
        except Exception:
            proxy = ""
        if proxy and not url.startswith(proxy):
            if not proxy.endswith("/"):
                proxy += "/"
            return http_request(UrlJoin(proxy, url), timeout=25, retries=1)
        return None


def UrlJoin(base: str, url: str) -> str:
    """简单拼接代理前缀与原始 URL。"""
    return base.rstrip("/") + "/" + url.lstrip("/")


# ============================================================================
# 七、去重库（插件数据目录下的 JSON 文件）
# ============================================================================


class _PushHistory:
    """
    已推送记录持久化存储。

    数据落盘在插件数据目录（get_data_path()）下的 pushed_history.json，
    重启插件 / 重启容器均不丢失。
    """

    FILE_NAME = "pushed_history.json"

    def __init__(self, data_path: Path):
        self._file: Path = Path(data_path) / self.FILE_NAME
        self._lock = threading.Lock()
        self._data: Dict[str, Any] = {"version": 1, "updated_at": "", "items": {}}
        self._load()

    # ------------------------------------------------------------------ 读写

    def _load(self) -> None:
        """从磁盘加载记录（文件损坏时自动备份并重建，避免插件不可用）。"""
        try:
            if self._file.exists():
                with open(self._file, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict) and isinstance(loaded.get("items"), dict):
                    self._data = loaded
                    logger.info(
                        f"[影视上新] 已加载去重库：{len(self._data.get('items', {}))} 条记录"
                    )
                    return
                logger.warn("[影视上新] 去重库格式异常，已备份并重建")
                self._file.rename(self._file.with_suffix(".json.bak"))
        except Exception as err:
            logger.warn(f"[影视上新] 读取去重库失败，将重建：{err}")
        self._data = {"version": 1, "updated_at": "", "items": {}}

    def _flush(self) -> None:
        """写入磁盘（先写临时文件再替换，避免写到一半导致文件损坏）。"""
        try:
            self._file.parent.mkdir(parents=True, exist_ok=True)
            tmp_file = self._file.with_suffix(".json.tmp")
            with open(tmp_file, "w", encoding="utf-8") as f:
                json.dump(self._data, f, ensure_ascii=False, indent=2)
            tmp_file.replace(self._file)
        except Exception as err:
            logger.error(f"[影视上新] 写入去重库失败：{err}\n{traceback.format_exc()}")

    # ------------------------------------------------------------------ 接口

    def contains(self, key: str) -> bool:
        """该内容是否已推送过。"""
        with self._lock:
            return key in self._data.get("items", {})

    def add(self, item: _MediaItem) -> None:
        """记录一条已推送内容。"""
        with self._lock:
            self._data.setdefault("items", {})[item.dedup_key] = {
                "platform": item.platform,
                "platform_label": item.platform_label,
                "type": item.mtype,
                "type_label": item.mtype_label,
                "name": item.name,
                "year": item.year,
                "online_date": item.online_date,
                "pushed_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            }
            self._data["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            self._flush()

    def count(self) -> int:
        """已推送记录总数。"""
        with self._lock:
            return len(self._data.get("items", {}))

    def recent(self, limit: int = 30) -> List[Dict[str, Any]]:
        """按推送时间倒序返回最近的记录。"""
        with self._lock:
            items = list(self._data.get("items", {}).values())
        items.sort(key=lambda x: x.get("pushed_at", ""), reverse=True)
        return items[:limit]

    def clear(self) -> int:
        """清空去重库（便于用户重新接收一次全量提醒）。"""
        with self._lock:
            total = len(self._data.get("items", {}))
            self._data = {"version": 1, "updated_at": "", "items": {}}
            self._flush()
        return total


# ============================================================================
# 八、插件主类
# ============================================================================


def _plugin_action(func):
    """条件注册事件装饰器：宿主不支持事件系统时安全跳过。"""
    if eventmanager is None or EventType is None:
        return func
    try:
        return eventmanager.register(getattr(EventType, "PluginAction"))(func)
    except Exception:
        return func


class StreamingNewAlert(_PluginBase):
    """影视平台上新提醒。"""

    # ---------------------------- 插件元信息 ----------------------------
    plugin_name = "影视平台上新提醒"
    plugin_desc = "监控爱奇艺 / 优酷 / 腾讯视频的电影与电视剧上新，用 TMDB 核对真实上线日期，只推送近 N 天内已上线且可在平台播放的正片，按平台分组推送提醒并永久去重。"
    plugin_icon = "Moviepilot_A.png"
    plugin_version = "1.3.1"
    plugin_author = "hmily"
    author_url = "https://github.com/hmily91/MoviePilot-Plugins"
    plugin_config_prefix = "streamingnew_"
    plugin_order = 60
    auth_level = 1

    # ---------------------------- 运行时状态 ----------------------------
    def __init__(self):
        super().__init__()
        self._enabled = False
        self._platforms: Dict[str, bool] = {k: True for k in PLATFORMS}
        self._types: Dict[str, bool] = {k: True for k in CONTENT_TYPES}
        self._cron = "10:00"
        self._days = 7
        self._notify_title = "🎬 影视平台上新提醒"
        self._api_base = ""
        self._api_token = ""
        # 优酷开放平台 client_id（用户自行申请，留空则优酷仅走 TMDB 通道）
        self._youku_client_id = ""
        self._use_tmdb = True
        self._tmdb_key = ""
        self._kdocs_enabled = True
        self._kdocs_data_url = ""
        self._strict_dates = False
        # 1.3.0：强制用 TMDB 核对真实上线日期（老剧/仅定档/无日期一律不推）
        self._verify_release = True
        # 云盘资源不保证「可在视频平台播放」，默认不纳入上新推送
        self._allow_cloud = False
        self._onlyonce = False
        self._history: Optional[_PushHistory] = None
        self._timer: Optional[threading.Timer] = None
        self._last_run: str = ""
        self._last_result: str = ""

    # ---------------------------- 生命周期 ----------------------------

    def init_plugin(self, config: dict = None) -> None:
        """读取配置并建立运行状态（可重复调用）。"""
        config = config or {}
        try:
            self._enabled = bool(config.get("enabled"))
            for key in PLATFORMS:
                self._platforms[key] = bool(config.get(key, True))
            for key in CONTENT_TYPES:
                self._types[key] = bool(config.get(key, True))
            self._cron = self._normalize_cron(config.get("cron") or "10:00")
            self._days = self._safe_int(config.get("days"), 7, 1, 365)
            self._notify_title = str(config.get("notify_title") or "🎬 影视平台上新提醒").strip()
            self._api_base = str(config.get("api_base") or "").strip()
            self._api_token = str(config.get("api_token") or "").strip()
            self._youku_client_id = str(config.get("youku_client_id") or "").strip()
            # TMDB：默认开启，Key 留空则自动复用 MoviePilot 系统设置里的 TMDB API Key
            self._use_tmdb = bool(config.get("use_tmdb", True))
            self._tmdb_key = _TmdbSource.resolve_api_key(config.get("tmdb_api_key") or "")
            # 云盘资源数据源（金山文档每日更新表的 JSON 快照）
            self._kdocs_enabled = bool(config.get("kdocs_enabled", True))
            self._kdocs_data_url = str(config.get("kdocs_data_url") or "").strip()
            # strict / loose：拿不到上线日期时是否仍然推送
            self._strict_dates = str(config.get("date_mode") or "strict").lower() == "strict"
            # 1.3.0 上线日期核验：老配置没有这两个键，默认开启核验、默认不推云盘源
            self._verify_release = bool(config.get("verify_release", True))
            self._allow_cloud = bool(config.get("allow_cloud", False))
            self._onlyonce = bool(config.get("onlyonce"))
            self._last_result = str(config.get("last_result") or "")

            # 去重库：放在插件数据目录，重启不丢失
            if self._history is None:
                self._history = _PushHistory(self.get_data_path())

            if not self._enabled:
                logger.info("[影视上新] 插件未启用，跳过初始化后续步骤")
                return

            logger.info(
                f"[影视上新] 插件已启用：平台={self._enabled_platforms()} "
                f"类型={self._enabled_types()} 时间={self._cron} 范围={self._days} 天 "
                f"TMDB={'已启用' if (self._use_tmdb and self._tmdb_key) else '未启用'} "
                f"云盘={'已启用' if self._kdocs_enabled else '未启用'} "
                f"上线日期核验={'开启' if (self._verify_release and self._tmdb_key) else '关闭'}"
            )
            if self._verify_release and not self._tmdb_key:
                logger.warn("[影视上新] 已开启上线日期核验但未取到 TMDB API Key，"
                            "请在系统设置或插件配置中填入，否则本次不会推送任何内容")

            # 配置页勾选「立即执行一次」：交给宿主调度器延迟 3 秒执行，避免阻塞保存流程
            if self._onlyonce:
                self._schedule_once()
                # 立即复位开关，避免每次保存都重复触发
                config["onlyonce"] = False
                self._onlyonce = False
                self.update_config(config)
        except Exception as err:
            logger.error(f"[影视上新] 初始化失败：{err}\n{traceback.format_exc()}")

    def get_state(self) -> bool:
        """插件是否启用。"""
        return self._enabled

    def stop_service(self) -> None:
        """停止插件：取消未执行的一次性任务与定时器。"""
        try:
            if self._timer:
                self._timer.cancel()
                self._timer = None
            scheduler_sdk = self._get_scheduler_sdk()
            if scheduler_sdk and hasattr(scheduler_sdk, "remove_plugin_once_job"):
                scheduler_sdk.remove_plugin_once_job(self.__class__.__name__, "streamingnew_once")
        except Exception as err:
            logger.warn(f"[影视上新] 停止服务时出现异常：{err}")
        self._enabled = False

    # ---------------------------- 配置页面 ----------------------------

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """插件配置页面（Vuetify JSON）+ 默认值。"""
        return [
            {
                "component": "VForm",
                "content": [
                    {
                        "component": "VRow",
                        "content": [
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {"model": "enabled", "label": "启用插件"},
                                    }
                                ],
                            },
                            {
                                "component": "VCol",
                                "props": {"cols": 12, "md": 6},
                                "content": [
                                    {
                                        "component": "VSwitch",
                                        "props": {
                                            "model": "onlyonce",
                                            "label": "立即执行一次",
                                            "hint": "保存后立即抓取并推送一次（执行后自动复位）",
                                            "persistent-hint": True,
                                        },
                                    }
                                ],
                            },
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "iqiyi", "label": "监控爱奇艺"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "youku", "label": "监控优酷"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "tencent", "label": "监控腾讯视频"}}]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "movie", "label": "推送电影"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {"component": "VSwitch", "props": {"model": "tv", "label": "推送电视剧"}}]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "days",
                                        "label": "上新时间范围",
                                        "type": "number",
                                        "hint": "只推送近 N 天内上线的内容（单位：天）",
                                        "persistent-hint": True,
                                    },
                                }]},
                            {"component": "VCol", "props": {"cols": 12, "md": 8}, "content": [
                                {
                                    "component": "VSelect",
                                    "props": {
                                        "model": "date_mode",
                                        "label": "日期策略",
                                        "items": [
                                            {"title": "严格：必须有近 N 天上线日期才推送（推荐）", "value": "strict"},
                                            {"title": "宽松：日期缺失时按本次首见推送（可能推老剧）", "value": "loose"},
                                        ],
                                        "hint": "开启「上线日期核验」后日期由 TMDB 补全，本项仅影响极少数漏网条目",
                                        "persistent-hint": True,
                                    },
                                }]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "verify_release",
                                        "label": "上线日期核验（推荐开启）",
                                        "hint": "用 TMDB 精确同名记录核对首播/上映日期：老剧、仅定档、无日期、演员名一律不推，并把真实上线日期写进通知",
                                        "persistent-hint": True,
                                    },
                                }]},
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "allow_cloud",
                                        "label": "推送云盘资源条目",
                                        "hint": "云盘快照不保证可在视频平台播放，关闭时仅推送三大平台内容",
                                        "persistent-hint": True,
                                    },
                                }]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "cron",
                                        "label": "每日执行时间",
                                        "placeholder": "10:00",
                                        "hint": "格式 HH:MM，多个时间用英文逗号分隔，如 10:00,22:00",
                                        "persistent-hint": True,
                                    },
                                }]},
                            {"component": "VCol", "props": {"cols": 12, "md": 6}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "notify_title",
                                        "label": "通知标题",
                                        "placeholder": "🎬 影视平台上新提醒",
                                    },
                                }]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 8}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "api_base",
                                        "label": "自定义聚合API（可选）",
                                        "placeholder": "https://your-api.com/new?platform={platform}&type={type}",
                                        "hint": "填写后优先使用该接口；{platform} 会替换为 iqiyi/youku/tencent，{type} 替换为 movie/tv",
                                        "persistent-hint": True,
                                    },
                                }]},
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "api_token",
                                        "label": "API Token（可选）",
                                        "placeholder": "Bearer Token",
                                    },
                                }]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "use_tmdb",
                                        "label": "使用TMDB数据源",
                                        "hint": "按「平台+地区+上线日期」精确查询，推荐开启",
                                        "persistent-hint": True,
                                    },
                                }]},
                            {"component": "VCol", "props": {"cols": 12, "md": 8}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "tmdb_api_key",
                                        "label": "TMDB API Key（可选）",
                                        "placeholder": "留空则复用 MoviePilot 系统设置中的 TMDB API Key",
                                    },
                                }]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "youku_client_id",
                                        "label": "优酷开放平台 Client ID（可选）",
                                        "placeholder": "留空则优酷仅走 TMDB 通道",
                                        "hint": "优酷旧分类页已下线，需到 doc.open.youku.com 申请；"
                                                "未填写时优酷依赖 TMDB 提供数据",
                                        "persistent-hint": True,
                                    },
                                }]},
                        ],
                    },
                    {
                        "component": "VRow",
                        "content": [
                            {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                                {
                                    "component": "VSwitch",
                                    "props": {
                                        "model": "kdocs_enabled",
                                        "label": "云盘资源上新（金山文档）",
                                        "hint": "拉取金山文档每日云盘快照；需同时开启「推送云盘资源条目」才会推送（默认关闭，因其不保证平台可播放）",
                                        "persistent-hint": True,
                                    },
                                }]},
                            {"component": "VCol", "props": {"cols": 12, "md": 8}, "content": [
                                {
                                    "component": "VTextField",
                                    "props": {
                                        "model": "kdocs_data_url",
                                        "label": "快照地址（可选）",
                                        "placeholder": "留空使用插件仓库自动生成的默认快照",
                                    },
                                }]},
                        ],
                    },
                    {
                        "component": "VAlert",
                        "props": {
                            "type": "info",
                            "variant": "tonal",
                            "text": "提示：修改「每日执行时间」后需重载/重启插件生效；"
                                    "已推送内容会永久去重，不会再重复通知。",
                        },
                    },
                ],
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "iqiyi": True,
            "youku": True,
            "tencent": True,
            "movie": True,
            "tv": True,
            "cron": "10:00",
            "days": 7,
            "notify_title": "🎬 影视平台上新提醒",
            "api_base": "",
            "api_token": "",
            "youku_client_id": "",
            "use_tmdb": True,
            "tmdb_api_key": "",
            "kdocs_enabled": True,
            "kdocs_data_url": "",
            "date_mode": "strict",
            "verify_release": True,
            "allow_cloud": False,
        }

    def get_page(self) -> List[dict]:
        """插件详情页面：展示运行状态与最近推送记录。"""
        if not self._history:
            return [{"component": "VAlert", "props": {"type": "info", "variant": "tonal",
                                                      "text": "插件尚未初始化，请先启用并保存配置。"}}]

        records = self._history.recent(50)
        rows = [
            {"平台": r.get("platform_label", ""), "类型": r.get("type_label", ""),
             "名称": r.get("name", ""), "上线日期": r.get("online_date", ""),
             "推送时间": r.get("pushed_at", "")}
            for r in records
        ]
        return [
            {
                "component": "VRow",
                "content": [
                    {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                        {"component": "VAlert", "props": {
                            "type": "success", "variant": "tonal",
                            "text": f"已推送记录：{self._history.count()} 条"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                        {"component": "VAlert", "props": {
                            "type": "info", "variant": "tonal",
                            "text": f"上次运行：{self._last_run or '尚未运行'}"}}]},
                    {"component": "VCol", "props": {"cols": 12, "md": 4}, "content": [
                        {"component": "VAlert", "props": {
                            "type": "info", "variant": "tonal",
                            "text": f"监控范围：{self._enabled_platforms()} / {self._enabled_types()}"}}]},
                ],
            },
            {
                "component": "VRow",
                "content": [
                    {"component": "VCol", "props": {"cols": 12}, "content": [
                        {"component": "VAlert", "props": {
                            "type": "warning", "variant": "tonal",
                            "text": self._last_result or "尚无运行记录"}}]},
                ],
            },
            {
                "component": "VRow",
                "content": [
                    {"component": "VCol", "props": {"cols": 12}, "content": [
                        {"component": "VDataTable", "props": {
                            "headers": [
                                {"title": "平台", "key": "平台"},
                                {"title": "类型", "key": "类型"},
                                {"title": "名称", "key": "名称"},
                                {"title": "上线日期", "key": "上线日期"},
                                {"title": "推送时间", "key": "推送时间"},
                            ],
                            "items": rows,
                            "density": "compact",
                            "items-per-page": 20,
                        }}]},
                ],
            },
        ]

    # ---------------------------- 定时服务 ----------------------------

    def get_service(self) -> List[Dict[str, Any]]:
        """注册定时任务（由 MoviePilot 宿主调度器统一管理）。"""
        if not self.get_state():
            return []
        services: List[Dict[str, Any]] = []
        for index, (hour, minute) in enumerate(self._parse_cron_list(self._cron)):
            if CronTrigger is not None:
                trigger = CronTrigger.from_crontab(f"{minute} {hour} * * *")
            else:
                # 极端兜底：每 24 小时执行一次
                trigger = "interval"
            service = {
                "id": f"{self.__class__.__name__}.Check{index}",
                "name": f"影视平台上新检查 {hour}:{minute:02d}",
                "trigger": trigger,
                "func": self.check_now,
                "kwargs": {},
            }
            if CronTrigger is None:
                service["kwargs"] = {"hours": 24}
            services.append(service)
        return services

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """注册远程命令：在聊天渠道发送 /ptnew 立即执行一次。"""
        if EventType is None:
            return []
        return [
            {
                "cmd": "/ptnew",
                "event": getattr(EventType, "PluginAction"),
                "desc": "立即执行一次影视上新检查",
                "category": "插件命令",
                "data": {"action": "streamingnew_run"},
            }
        ]

    def get_api(self) -> List[Dict[str, Any]]:
        """注册插件 API：立即执行 / 连通性自检 / 清空去重库。"""
        return [
            {
                "path": "/run",
                "endpoint": self.api_run,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "立即执行一次影视上新检查",
            },
            {
                "path": "/selftest",
                "endpoint": self.api_selftest,
                "methods": ["GET"],
                "auth": "bear",
                "summary": "数据源连通性自检",
            },
            {
                "path": "/clear",
                "endpoint": self.api_clear,
                "methods": ["POST"],
                "auth": "bear",
                "summary": "清空去重库",
            },
        ]

    # ---------------------------- API 处理 ----------------------------

    def api_run(self) -> Dict[str, Any]:
        """API：立即执行一次检查。"""
        try:
            result = self.check_now()
            return {"success": True, "message": "执行完成", "data": result}
        except Exception as err:
            logger.error(f"[影视上新] 手动执行失败：{err}\n{traceback.format_exc()}")
            return {"success": False, "message": str(err)}

    def api_selftest(self) -> Dict[str, Any]:
        """API：逐个平台做连通性自检，返回各平台解析到的候选条数。"""
        report: Dict[str, Any] = {}
        for key, label in PLATFORMS.items():
            if not self._platforms.get(key):
                report[label] = "未启用"
                continue
            fetcher = FETCHERS.get(key)
            if not fetcher:
                continue
            counts: Dict[str, int] = {}
            for mtype in CONTENT_TYPES:
                if not self._types.get(mtype):
                    continue
                try:
                    items = fetcher.fetch(
                        mtype=mtype,
                        api_base=self._api_base,
                        api_token=self._api_token,
                        tmdb_key=self._tmdb_key if self._use_tmdb else "",
                        days=self._days,
                        extra=self._plugin_extra(),
                    )
                    counts[CONTENT_TYPES[mtype]] = len(items)
                except Exception as err:
                    counts[CONTENT_TYPES[mtype]] = f"失败：{err}"
                time.sleep(2)
            report[label] = counts

        # TMDB 连通性诊断：是否能拿到三大平台的观看平台 ID
        tmdb_key = self._tmdb_key if self._use_tmdb else ""
        if not tmdb_key:
            report["TMDB"] = "未启用（未配置 TMDB API Key）"
        else:
            tmdb = get_tmdb_source()
            providers = {}
            for kind in ("movie", "tv"):
                try:
                    providers[kind] = tmdb._load_providers(kind, tmdb_key)
                except Exception as err:
                    providers[kind] = f"失败：{err}"
            try:
                cn_ok = tmdb.check_cn_region(tmdb_key)
            except Exception as err:  # noqa: BLE001
                cn_ok = f"失败：{err}"
            report["TMDB"] = providers
            report["TMDB_CN地区可用"] = cn_ok
            if cn_ok is False:
                report["TMDB_说明"] = (
                    "TMDB 已下线中国大陆观看平台数据，优酷/腾讯/爱奇艺均无法通过 TMDB 查询，"
                    "本插件已改用各平台直抓数据源（非网络故障，无需排查代理）"
                )

        # 1.3.0 上线日期核验自检：用一个确定的老剧样本验证闸门确实在拦截
        report["上线日期核验"] = {
            "已启用": bool(self._verify_release),
            "TMDB_Key": "已配置" if tmdb_key else "未配置",
            "时间范围": f"近 {self._days} 天",
            "云盘条目": "推送" if self._allow_cloud else "不推送",
        }
        if self._verify_release and tmdb_key:
            try:
                probe = _MediaItem(
                    platform="iqiyi", platform_label="爱奇艺", mtype="tv",
                    mtype_label="电视剧", name="开端", year="", online_date="",
                )
                ok, reason = _ReleaseVerifier(
                    tmdb_key, self._days, self.get_data_path()
                ).verify(probe)
                report["上线日期核验"]["老剧样本"] = (
                    f"错误放行（请检查）" if ok else f"已拦截：{reason}"
                )
            except Exception as err:
                report["上线日期核验"]["老剧样本"] = f"自检失败：{err}"
        return {"success": True, "data": report}

    def api_clear(self) -> Dict[str, Any]:
        """API：清空去重库。"""
        if not self._history:
            return {"success": False, "message": "插件未初始化"}
        total = self._history.clear()
        return {"success": True, "message": f"已清空 {total} 条去重记录"}

    def _plugin_extra(self) -> Dict[str, Any]:
        """传给抓取器的平台专属附加配置。"""
        return {"youku_client_id": self._youku_client_id}

    # ---------------------------- 事件处理 ----------------------------

    @_plugin_action
    def handle_command(self, event: Any) -> None:
        """处理远程命令 /ptnew。"""
        try:
            if not self.get_state():
                return
            data = getattr(event, "event_data", None) or {}
            if data.get("action") != "streamingnew_run":
                return
            logger.info("[影视上新] 收到远程命令，立即执行一次检查")
            self.check_now()
        except Exception as err:
            logger.error(f"[影视上新] 处理远程命令失败：{err}\n{traceback.format_exc()}")

    # ---------------------------- 核心业务 ----------------------------

    def check_now(self) -> Dict[str, Any]:
        """
        执行一次完整检查：抓取 -> 上线日期核验 -> 过滤 -> 去重 -> 推送。

        1.3.0 起默认对所有候选做 TMDB 上线日期核验，确保推送的是
        「近期真实上线、且可在平台播放」的内容，而不是热度榜老剧。

        :return: 运行统计字典
        """
        if not self.get_state():
            logger.info("[影视上新] 插件未启用，跳过本次检查")
            return {"pushed": 0, "skipped": "插件未启用"}

        if self._history is None:
            self._history = _PushHistory(self.get_data_path())

        started = datetime.now()
        logger.info("[影视上新] ===== 开始检查三大平台上新 =====")
        summary: Dict[str, Any] = {
            "started_at": started.strftime("%Y-%m-%d %H:%M:%S"),
            "platforms": {},
            "pushed": 0,
            "candidates": 0,
            "filtered": 0,
            "duplicated": 0,
        }

        content_filter = _ContentFilter(
            days=self._days,
            enable_movie=self._types.get("movie", True),
            enable_tv=self._types.get("tv", True),
            strict_dates=self._strict_dates,
        )

        # 1.3.0 核心闸门：用 TMDB 精确同名记录核对真实上线日期
        verifier: Optional[_ReleaseVerifier] = None
        if self._verify_release:
            verifier = _ReleaseVerifier(
                api_key=self._tmdb_key,
                days=self._days,
                data_path=self.get_data_path(),
            )
            # stats 是同一字典引用，后续更新会直接反映到 summary
            summary["上线日期核验"] = verifier.stats
        else:
            logger.warn("[影视上新] 上线日期核验已关闭，推送内容可能包含老剧 / 无日期条目")

        new_items: List[_MediaItem] = []
        platform_index = 0

        for platform_key, platform_label in PLATFORMS.items():
            if not self._platforms.get(platform_key):
                continue

            # 平台之间的请求间隔至少 2 秒，避免频繁请求触发反爬
            if platform_index > 0:
                time.sleep(2 + random.uniform(0, 0.8))
            platform_index += 1

            fetcher = FETCHERS.get(platform_key)
            if not fetcher:
                continue

            try:
                platform_candidates: List[_MediaItem] = []
                for mtype in ("movie", "tv"):
                    if not self._types.get(mtype):
                        continue
                    # 同一平台内两类内容之间也做短暂间隔
                    time.sleep(2)
                    platform_candidates.extend(
                        fetcher.fetch(
                            mtype=mtype,
                            api_base=self._api_base,
                            api_token=self._api_token,
                            tmdb_key=self._tmdb_key if self._use_tmdb else "",
                            days=self._days,
                            extra=self._plugin_extra(),
                        )
                    )

                summary["platforms"][platform_label] = {"候选": len(platform_candidates)}
                summary["candidates"] += len(platform_candidates)

                if not platform_candidates:
                    # 静默返回 0 条最难排查（优酷就是这么悄悄失效的），这里强制留痕
                    logger.warn(
                        f"[影视上新] {platform_label} 本次未抓到任何候选，"
                        f"数据源可能已失效或网络不可达，建议执行自检确认"
                    )
                    summary["platforms"][platform_label]["告警"] = "未抓到候选，数据源可能失效"

                if verifier:
                    platform_candidates = self._apply_release_verification(
                        platform_candidates, verifier, summary
                    )
                    summary["platforms"][platform_label]["核验后"] = len(platform_candidates)

                kept: List[_MediaItem] = []
                for item in platform_candidates:
                    ok, reason = content_filter.check(item, item.extra)
                    if not ok:
                        summary["filtered"] += 1
                        logger.debug(f"[影视上新] 过滤《{item.name}》：{reason}")
                        continue
                    if self._history.contains(item.dedup_key):
                        summary["duplicated"] += 1
                        continue
                    kept.append(item)

                # 同一批次内也可能出现重复（多数据源叠加），再做一次批内去重
                batch_seen = set()
                for item in kept:
                    if item.dedup_key in batch_seen:
                        continue
                    batch_seen.add(item.dedup_key)
                    new_items.append(item)
                summary["platforms"][platform_label]["新增"] = len(batch_seen)

            except Exception as err:
                # 单个平台异常不影响其他平台
                logger.error(
                    f"[影视上新] {platform_label} 抓取失败，已跳过：{err}\n{traceback.format_exc()}"
                )
                summary["platforms"][platform_label] = {"error": str(err)}
                continue

        # 云盘资源数据源（金山文档每日更新表的 JSON 快照）
        # 1.3.0：云盘快照不保证「可在视频平台播放」，默认不抓取也不推送
        if self._kdocs_enabled and not self._allow_cloud:
            logger.info("[影视上新] 云盘资源不纳入上新推送（如需推送请开启「推送云盘资源条目」）")
        if self._kdocs_enabled and self._allow_cloud:
            try:
                cloud_candidates = _KdocsCloudSource.fetch(
                    days=self._days, data_url=self._kdocs_data_url
                )
                summary["platforms"]["云盘资源"] = {"候选": len(cloud_candidates)}
                summary["candidates"] += len(cloud_candidates)

                if verifier:
                    cloud_candidates = self._apply_release_verification(
                        cloud_candidates, verifier, summary
                    )
                    summary["platforms"]["云盘资源"]["核验后"] = len(cloud_candidates)

                cloud_kept: List[_MediaItem] = []
                for item in cloud_candidates:
                    ok, reason = content_filter.check(item, item.extra)
                    if not ok:
                        summary["filtered"] += 1
                        logger.debug(f"[影视上新] 过滤《{item.name}》：{reason}")
                        continue
                    if self._history.contains(item.dedup_key):
                        summary["duplicated"] += 1
                        continue
                    cloud_kept.append(item)

                batch_seen = set()
                for item in cloud_kept:
                    if item.dedup_key in batch_seen:
                        continue
                    batch_seen.add(item.dedup_key)
                    new_items.append(item)
                summary["platforms"]["云盘资源"]["新增"] = len(batch_seen)
            except Exception as err:
                # 云盘源异常不影响平台数据源
                logger.error(
                    f"[影视上新] 云盘资源抓取失败，已跳过：{err}\n{traceback.format_exc()}"
                )
                summary["platforms"]["云盘资源"] = {"error": str(err)}

        # 推送
        if not new_items:
            logger.info("[影视上新] 本次未发现新上线内容，不发送通知")
            summary["pushed"] = 0
        else:
            self._push(new_items)
            for item in new_items:
                self._history.add(item)
            summary["pushed"] = len(new_items)

        finished = datetime.now()
        self._last_run = finished.strftime("%Y-%m-%d %H:%M:%S")
        summary["finished_at"] = self._last_run
        summary["seconds"] = round((finished - started).total_seconds(), 1)
        self._last_result = (
            f"上次运行 {self._last_run}：候选 {summary['candidates']} 条，"
            f"过滤 {summary['filtered']} 条，重复 {summary['duplicated']} 条，"
            f"实际推送 {summary['pushed']} 条"
        )
        logger.info(f"[影视上新] ===== 检查结束：{self._last_result} =====")
        return summary

    def _apply_release_verification(
        self,
        items: List[_MediaItem],
        verifier: "_ReleaseVerifier",
        summary: Dict[str, Any],
    ) -> List[_MediaItem]:
        """对一批候选做 TMDB 上线日期核验，只返回「近期真实上线」的条目。"""
        kept: List[_MediaItem] = []
        for item in items:
            try:
                ok, reason = verifier.verify(item)
            except Exception as err:
                summary["filtered"] += 1
                logger.debug(f"[影视上新] 上线日期核验异常《{item.name}》：{err}")
                continue
            if not ok:
                summary["filtered"] += 1
                logger.debug(f"[影视上新] 上线日期核验未通过《{item.name}》：{reason}")
                continue
            kept.append(item)
        return kept

    def _push(self, items: List[_MediaItem]) -> None:
        """按平台分组构造通知内容，并通过系统全局消息通道发送。"""
        try:
            grouped: Dict[str, List[_MediaItem]] = {}
            for item in items:
                grouped.setdefault(item.platform_label, []).append(item)

            lines: List[str] = []
            if self._verify_release and self._tmdb_key:
                lines.append(
                    f"共 {len(items)} 条 · 均为近 {self._days} 天内真实上线"
                    f"（已按 TMDB 首播/上映日期核对，剔除老剧、仅定档与无日期条目）"
                )
                lines.append("")

            # 先按三大平台固定顺序，再附带云盘等自定义分组（避免云盘条目被漏掉）
            ordered = [p for p in PLATFORMS.values() if grouped.get(p)]
            ordered += [p for p in grouped if p not in PLATFORMS.values()]
            for platform_label in ordered:
                group = grouped.get(platform_label)
                if not group:
                    continue
                group.sort(key=lambda x: (x.online_date, x.name), reverse=True)
                lines.append(f"【{platform_label}】")
                for item in group:
                    date_text = (f"{item.online_date} 上线") if item.online_date else "近期上线"
                    year_text = f"（{item.year}）" if item.year else ""
                    lines.append(f"· {item.name}{year_text} —— {item.mtype_label} / {date_text}")
                lines.append("")

            text = "\n".join(lines).strip()
            title = self._notify_title or "🎬 影视平台上新提醒"
            self.post_message(
                channel=None,  # None 表示走用户已配置的全部通知渠道
                mtype=self._notify_mtype(),
                title=title,
                text=text,
            )
            logger.info(f"[影视上新] 已推送 {len(items)} 条上新提醒")
        except Exception as err:
            logger.error(f"[影视上新] 推送通知失败：{err}\n{traceback.format_exc()}")

    # ---------------------------- 辅助方法 ----------------------------

    @staticmethod
    def _notify_mtype():
        """获取插件消息类型（兼容缺少 Plugin 成员的旧版本）。"""
        if NotificationType is None:
            return None
        return getattr(NotificationType, "Plugin", None) or getattr(NotificationType, "Manual", None)

    @staticmethod
    def _get_scheduler_sdk():
        """获取宿主一次性任务调度器 SDK（不存在时返回 None）。"""
        try:
            from app.sdk import scheduler as scheduler_sdk  # type: ignore
            return scheduler_sdk
        except Exception:
            return None

    def _schedule_once(self) -> None:
        """安排一次「立即执行」：优先使用宿主调度器，否则用线程兜底。"""
        scheduler_sdk = self._get_scheduler_sdk()
        adder = getattr(scheduler_sdk, "add_plugin_once_job", None) if scheduler_sdk else None
        if callable(adder):
            try:
                ok = adder(
                    self.__class__.__name__,
                    "streamingnew_once",
                    self.check_now,
                    "影视上新立即执行一次",
                    3,
                )
                if ok is not False:
                    logger.info("[影视上新] 已向宿主调度器登记一次性执行任务（3 秒后执行）")
                    return
            except Exception as err:
                logger.warn(f"[影视上新] 登记宿主一次性任务失败，改用线程兜底：{err}")
        # 兜底：延迟 3 秒后台执行，避免阻塞配置保存
        self._timer = threading.Timer(3, self._safe_run)
        self._timer.daemon = True
        self._timer.start()
        logger.info("[影视上新] 已安排 3 秒后执行一次（线程兜底）")

    def _safe_run(self) -> None:
        """线程兜底执行入口（吞掉所有异常，绝不崩主程序）。"""
        try:
            self.check_now()
        except Exception as err:
            logger.error(f"[影视上新] 立即执行失败：{err}\n{traceback.format_exc()}")

    def _enabled_platforms(self) -> str:
        """已启用平台的中文描述。"""
        labels = [label for key, label in PLATFORMS.items() if self._platforms.get(key)]
        return "、".join(labels) or "无"

    def _enabled_types(self) -> str:
        """已启用内容类型的中文描述。"""
        labels = [label for key, label in CONTENT_TYPES.items() if self._types.get(key)]
        return "、".join(labels) or "无"

    @staticmethod
    def _safe_int(value: Any, default: int, min_value: int, max_value: int) -> int:
        """安全的整数转换。"""
        try:
            number = int(float(value))
        except (TypeError, ValueError):
            return default
        return max(min_value, min(max_value, number))

    @staticmethod
    def _normalize_cron(value: str) -> str:
        """规范化时间配置：仅保留合法 HH:MM，非法时回退 10:00。"""
        parts = [p.strip() for p in str(value or "").split(",") if p.strip()]
        valid = [p for p in parts if re.match(r"^([01]?\d|2[0-3]):([0-5]?\d)$", p)]
        if not valid:
            return "10:00"
        normalized = []
        for p in valid:
            hour, minute = p.split(":")
            normalized.append(f"{int(hour):02d}:{int(minute):02d}")
        return ",".join(dict.fromkeys(normalized))

    @staticmethod
    def _parse_cron_list(value: str) -> List[Tuple[int, int]]:
        """把 '10:00,22:00' 解析为 [(10, 0), (22, 0)]。"""
        result: List[Tuple[int, int]] = []
        for part in str(value or "").split(","):
            part = part.strip()
            match = re.match(r"^([01]?\d|2[0-3]):([0-5]?\d)$", part)
            if match:
                result.append((int(match.group(1)), int(match.group(2))))
        return result or [(10, 0)]

# ============================================================================
# 加载自检：模块执行到这里说明完整落盘且可解析。若宿主日志中看不到本行，
# 说明安装到运行目录的 __init__.py 不完整（下载被截断/污染），请改用
# GitHub Release 渠道重新安装（Release 资产带 ZIP 校验，不会静默损坏）。
# ============================================================================
try:
    logger.info(
        "[影视上新] 插件模块加载完成 v%s：插件类 StreamingNewAlert 已定义，等待宿主实例化",
        StreamingNewAlert.plugin_version,
    )
except Exception:  # noqa: BLE001  诊断日志绝不影响加载
    pass
