"""LumenBridge 插件市场与更新客户端。

不信任网络下载：所有市场插件必须先核对发布记录中的 SHA-256，再交给
SubPluginManager 已有的 ZIP 路径穿越防护流程。

除 pip 依赖外，这里还负责子插件声明的插件级依赖（``requires``）：
Endstone 插件缺失时收集进结果提示用户安装；子插件缺失且市场在售时，
像 pip 依赖那样自动下载安装（递归处理依赖自身的依赖）。
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import socket
import tempfile
import zipfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable

from ..subplugin.requires import (
    PluginRequirement,
    RequiresDeclaration,
    check_endstone_requirements,
    parse_requires_from_manifest,
    version_cmp,
)

if TYPE_CHECKING:
    from ..plugin import LumenBridgePlugin

# requires 递归解析的最大层级：超过视为循环依赖（A→B→A）或恶意嵌套
_MAX_REQUIREMENT_DEPTH = 8
# 市场更新检查默认间隔（6 小时）
_DEFAULT_CHECK_INTERVAL = 21600

_MARKET_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,63}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z.+-]{3,80}$")
# 市场站点的 API 版本前缀；配置里只填站点根地址时会自动补全
_API_PREFIX_RE = re.compile(r"/api/v\d+$", re.IGNORECASE)
_DEFAULT_API_PREFIX = "/api/v1"
# 匿名写操作（点赞/举报）的市场会话：PHP 端按会话 Cookie 校验 CSRF
_SESSION_COOKIE_NAME = "LBMARKETSESSID"
_CSRF_ATTR_RE = re.compile(r'data-csrf="([0-9a-fA-F]{16,128})"')


def _normalize_distribution_name(value: str) -> str:
    """按 Python 包名比较规则规范化发行区名。"""
    return re.sub(r"[-_.]+", "_", str(value).strip().lower())


def _version_tuple(value: str) -> tuple[int, ...]:
    parts: list[int] = []
    for segment in str(value or "0").lstrip("vV").split("."):
        match = re.match(r"(\d+)", segment)
        parts.append(int(match.group(1)) if match else 0)
    return tuple(parts or [0])


def _is_newer(remote: str, local: str) -> bool:
    # 补 0 对齐（1.2 == 1.2.0）；与 requires 的 version_cmp 是两套语义
    ta, tb = _version_tuple(remote), _version_tuple(local)
    n = max(len(ta), len(tb))
    pa = ta + (0,) * (n - len(ta))
    pb = tb + (0,) * (n - len(tb))
    return pa > pb


class MarketplaceError(RuntimeError):
    """市场端点、下载或完整性校验失败。

    ``code`` 保存服务端错误码（如 csrf_failed），供调用方做针对性重试。
    """

    def __init__(self, message: str, *, code: str = "") -> None:
        super().__init__(message)
        self.code = code


class _RouteNotFoundError(MarketplaceError):
    """HTTP 404 且无业务错误信息：触发 pretty→query 路由形式回退（内部信号）。"""

    def __init__(self) -> None:
        super().__init__("市场服务返回 HTTP 404")


def network_failure_kind(exc: BaseException) -> str:
    """沿 __cause__ 链识别网络失败类别，供命令层给出简洁提示。

    返回 "timeout"（连接/读取超时）、"network"（其它网络故障）或 ""（非网络错误）。
    """
    cur: BaseException | None = exc
    for _ in range(8):
        if cur is None:
            break
        if isinstance(cur, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(cur, urllib.error.URLError):
            reason = getattr(cur, "reason", None)
            if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason or "").lower():
                return "timeout"
            return "network"
        cur = cur.__cause__
    if isinstance(exc, OSError) and not isinstance(exc, urllib.error.URLError):
        return ""
    text = str(exc).lower()
    if "timed out" in text or "timeout" in text:
        return "timeout"
    if isinstance(exc, MarketplaceError) and ("无法连接" in str(exc) or "无法访问" in str(exc)):
        return "network"
    return ""


class MarketplaceClient:
    """市场浏览、安装、版本检查和依赖更新的服务层。"""

    def __init__(self, plugin: "LumenBridgePlugin") -> None:
        self.plugin = plugin
        self.logger = getattr(plugin, "_tee_logger", None) or plugin.logger
        self._check_lock = threading.RLock()
        # 防并发框架更新任务导致 wheel 互相覆盖、备份错乱
        self._framework_update_lock = threading.Lock()
        self._last_checked: dict[str, dict[str, Any]] = {}
        # 单飞合并：并发更新检查复用同一次在途结果
        self._check_flight_lock = threading.Lock()
        self._check_flight: dict[str, Any] | None = None
        # 访客身份须持久化：每次换新身份会让点赞无法取消
        self._visitor_token: str = ""
        self._visitor_lock = threading.Lock()
        self._market_session: dict[str, str] = {}
        self._market_session_lock = threading.Lock()
        # 路由形式探测："pretty"=直接路径（需 rewrite），"query"=index.php?lb_route=；""=未探测
        self._route_style: str = ""
        self._route_style_site: str = ""

    @property
    def config(self) -> dict[str, Any]:
        source = self.plugin.config_manager.data.get("marketplace", {})
        return source if isinstance(source, dict) else {}

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("enable", False)) and bool(self.api_url)

    @property
    def api_url(self) -> str:
        return str(self.config.get("api_url") or "").rstrip("/")

    @property
    def timeout(self) -> int:
        try:
            return max(5, min(120, int(self.config.get("timeout", 30))))
        except (TypeError, ValueError):
            return 30

    @property
    def max_download_bytes(self) -> int:
        try:
            return max(1024 * 1024, min(128 * 1024 * 1024, int(self.config.get("max_download_bytes", 64 * 1024 * 1024))))
        except (TypeError, ValueError):
            return 64 * 1024 * 1024

    def _open(self, request: urllib.request.Request):
        """统一 URL 打开入口（尊重环境代理，兼容内网自建源与代理环境）。"""
        return urllib.request.urlopen(request, timeout=self.timeout)

    def _validate_endpoint(self, url: str) -> str:
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"https", "http"} or not parsed.netloc:
            raise MarketplaceError("市场 API 必须是有效的 http(s) 地址")
        return url

    def _api_url(self, path: str) -> str:
        if not self.enabled:
            raise MarketplaceError("插件市场未配置或未启用")
        return self._validate_endpoint(self._api_base() + "/" + path.lstrip("/"))

    def _api_base(self, base: str = "") -> str:
        """返回带 /api/v1 前缀的 API 根地址。

        配置里只需填站点根地址（如 https://market.mxcraft.vip），
        后台调用时自动补全版本前缀；显式填了 /api/v2 之类的地址也兼容。
        """
        url = (base or self.api_url).rstrip("/")
        if not _API_PREFIX_RE.search(url):
            url += _DEFAULT_API_PREFIX
        return url

    def _site_root(self, base: str = "") -> str:
        """返回市场站点根地址（去掉 /api/v1 后缀），用于拼接封面等静态资源。"""
        url = (base or self.api_url).rstrip("/")
        return _API_PREFIX_RE.sub("", url).rstrip("/")

    def _resolve_cover_url(self, cover_url: Any, base: str = "") -> str:
        """把市场返回的相对封面路径解析为绝对 URL。

        兼容两代服务端格式：
        - 旧版：media/images/xx.png（裸相对路径，需按路由风格补前缀）
        - v3 修复版：/index.php?lb_route=%2Fmedia%2Fimages%2Fxx.png
          （已自带 query 入口前缀，任何主机都能直接输出，不能再包装）
        """
        value = str(cover_url or "").strip()
        if not value:
            return ""
        parsed = urllib.parse.urlparse(value)
        if parsed.scheme in {"http", "https"} and parsed.netloc:
            return value
        if not value.startswith("/"):
            value = "/" + value
        root = self._site_root(base)
        # 已自带 index.php?lb_route= 前缀：直接挂站点根，再包装会双重编码 404
        if "index.php?lb_route=" in value.lower():
            return root + value
        if "index.php?lb_route=" in root.lower():
            # 用户显式配置 query 形式地址：root 已带 ?lb_route= 尾巴
            return root + value
        # query 形式站点的媒体文件同样要走 index.php 入口，否则 404
        if base == "" and self._route_style == "query" and self._route_style_site == root:
            return root + "/index.php?lb_route=" + urllib.parse.quote(value, safe="/")
        return root + value

    def fetch_cover(self, url: str) -> tuple[str, bytes]:
        """服务端代取市场封面图（附访客 Cookie），供 WebUI 图片代理使用。

        浏览器直连市场站点加载封面会因混合内容（WebUI 走 https 而市场为
        http）/防盗链校验（需 LBMARKETVISITOR Cookie）等场景失败；改为
        WebUI 后端代理获取。仅允许访问配置的市场站点主机，防止该接口
        被当成开放代理（SSRF）。
        """
        url = str(url or "").strip()
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise MarketplaceError("封面地址无效")
        site = urllib.parse.urlparse(self._site_root())
        if not site.netloc or parsed.netloc.lower() != site.netloc.lower():
            raise MarketplaceError("封面地址不在配置的市场站点内")
        headers = {"User-Agent": "LumenBridge-Market/1", "Accept": "image/*"}
        try:
            headers["Cookie"] = f"LBMARKETVISITOR={self._get_visitor_token()}"
        except Exception:  # noqa: BLE001 - data_folder 不可用时退化为无 Cookie
            pass
        request = urllib.request.Request(url, headers=headers)
        limit = 8 * 1024 * 1024
        try:
            # SSRF 防护：同主机白名单 + 重定向主机固定 + 大小/类型限制
            with self._open(request) as response:
                final_host = (urllib.parse.urlsplit(response.geturl()).hostname or "").lower()
                if final_host != (site.hostname or "").lower():
                    raise RuntimeError("封面重定向到其它主机")
                if response.status < 200 or response.status >= 300:
                    raise RuntimeError(f"市场服务返回 HTTP {response.status}")
                ctype = str(response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                raw = response.read(limit + 1)
        except Exception as exc:  # noqa: BLE001
            # 对外统一"下载失败"，不回显连接错误细节
            self.logger.warning(f"[Market] 封面下载失败 url={url} error={exc!r}")
            raise MarketplaceError("下载失败") from exc
        if len(raw) > limit:
            raise MarketplaceError("封面图片超过大小限制")
        # SVG 可内嵌脚本构成 XSS，白名单只允许位图格式
        if ctype not in {"image/png", "image/jpeg", "image/gif", "image/webp"}:
            raise MarketplaceError("封面内容不是允许的图片类型")
        return ctype, raw

    def _get_visitor_token(self) -> str:
        """加载或生成市场匿名访客身份（与 PHP 端 LBMARKETVISITOR Cookie 对齐）。

        PHP 端校验规则为 ^[A-Za-z0-9_-]{32,128}$；token_urlsafe(32) 恰好是
        43 个 base64url 字符。持久化在插件数据目录；进程内加锁 + O_EXCL
        原子创建 + 空文件重试，保证并发首调不会分裂出多个身份。
        """
        if self._visitor_token:
            return self._visitor_token
        with self._visitor_lock:
            if self._visitor_token:
                return self._visitor_token
            token_file = Path(self.plugin.data_folder) / "market_visitor.txt"
            try:
                token = token_file.read_text(encoding="utf-8").strip()
            except OSError:
                token = ""
            if not re.fullmatch(r"[A-Za-z0-9_-]{32,128}", token):
                token = secrets.token_urlsafe(32)
                try:
                    token_file.parent.mkdir(parents=True, exist_ok=True)
                    # O_CREAT|O_EXCL：多进程并发时保留先创建者的 token
                    fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        handle.write(token)
                except FileExistsError:
                    existing = self._read_token_with_retry(token_file)
                    if re.fullmatch(r"[A-Za-z0-9_-]{32,128}", existing):
                        token = existing
                    else:
                        try:
                            with open(token_file, "w", encoding="utf-8") as handle:
                                handle.write(token)
                        except OSError:
                            pass
                except OSError:
                    pass  # 持久化失败时退化为内存身份（本次运行内仍一致）
            self._visitor_token = token
            return token

    @staticmethod
    def _read_token_with_retry(token_file: Path, *, attempts: int = 10, delay: float = 0.05) -> str:
        for _ in range(attempts):
            try:
                value = token_file.read_text(encoding="utf-8").strip()
            except OSError:
                value = ""
            if value:
                return value
            time.sleep(delay)
        return ""

    def _api_prefix(self) -> str:
        """返回配置地址中的 API 版本前缀（默认 /api/v1）。"""
        match = _API_PREFIX_RE.search(self.api_url.rstrip("/"))
        return match.group(0) if match else _DEFAULT_API_PREFIX

    @staticmethod
    def _with_query(url: str, query: dict[str, str] | None) -> str:
        """把查询参数合并进 URL（保留已有 query，如 index.php?lb_route=...）。"""
        if not query:
            return url
        parts = urllib.parse.urlsplit(url)
        extra = urllib.parse.urlencode(query)
        merged = "&".join(x for x in (parts.query, extra) if x)
        return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, merged, parts.fragment))

    def _query_route_url(self, path: str) -> str:
        """构造 index.php?lb_route=/api/v1/... 形式的兼容 URL。

        LumenMarket 生成的所有链接都是这种形式：许多托管 nginx 不解析
        .htaccess，pretty 路径（/api/v1/...）会 404，必须走入口查询参数。
        """
        route = self._api_prefix() + "/" + path.lstrip("/")
        return self._site_root() + "/index.php?lb_route=" + urllib.parse.quote(route, safe="/")

    def _remember_route_style(self, style: str) -> None:
        self._route_style = style
        self._route_style_site = self._site_root()

    def _build_request_urls(self, path: str, query: dict[str, str] | None) -> list[str]:
        """返回请求候选 URL（首选在前，404 时依次回退）。"""
        if not self.enabled:
            raise MarketplaceError("插件市场未配置或未启用")
        base = self._api_base()
        root = self._site_root()
        explicit_query = "index.php?lb_route=" in base.lower()
        style = self._route_style if self._route_style_site == root else ""
        if explicit_query:
            return [self._validate_endpoint(self._with_query(base + "/" + path.lstrip("/"), query))]
        if style == "query":
            return [self._validate_endpoint(self._with_query(self._query_route_url(path), query))]
        pretty = self._validate_endpoint(self._with_query(base + "/" + path.lstrip("/"), query))
        if style == "pretty":
            return [pretty]
        # 未探测：pretty 优先，query 兜底（不支持 rewrite 的主机）
        return [pretty, self._validate_endpoint(self._with_query(self._query_route_url(path), query))]

    def _request_json(self, path: str, *, query: dict[str, str] | None = None, method: str = "GET", body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
        candidates = self._build_request_urls(path, query)
        for index, url in enumerate(candidates):
            try:
                result = self._request_json_at(url, method=method, body=body, headers=headers)
            except _RouteNotFoundError:
                if index + 1 >= len(candidates):
                    raise MarketplaceError("市场服务返回 HTTP 404") from None
                continue
            self._remember_route_style("query" if "index.php?lb_route=" in url.lower() else "pretty")
            return result
        raise MarketplaceError("市场服务返回 HTTP 404")

    def _request_json_at(self, url: str, *, method: str = "GET", body: dict[str, Any] | None = None, headers: dict[str, str] | None = None) -> dict[str, Any]:
        request_headers = {"Accept": "application/json", "User-Agent": "LumenBridge-Market/1"}
        try:
            request_headers["Cookie"] = f"LBMARKETVISITOR={self._get_visitor_token()}"
        except Exception:  # noqa: BLE001 - data_folder 不可用时退化为无 Cookie
            pass
        if headers:
            request_headers.update(headers)
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request_headers["Content-Type"] = "application/json"
        request = urllib.request.Request(url, data=data, method=method, headers=request_headers)
        try:
            with self._open(request) as response:
                # 接受所有 2xx：举报接口返回 201 Created
                if response.status < 200 or response.status >= 300:
                    raise MarketplaceError(f"市场服务返回 HTTP {response.status}")
                raw = response.read(2 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            message = ""
            error_code = ""
            try:
                err_raw = exc.read(2048)
                err_payload = json.loads(err_raw.decode("utf-8", errors="replace"))
                if isinstance(err_payload, dict) and isinstance(err_payload.get("error"), dict):
                    message = str(err_payload["error"].get("message") or "")
                    error_code = str(err_payload["error"].get("code") or "")
            except (ValueError, AttributeError):
                pass
            # 404 且无业务错误：可能不支持 rewrite，触发 query 形式回退
            if exc.code == 404 and not message:
                raise _RouteNotFoundError() from exc
            raise MarketplaceError(message or f"市场服务返回 HTTP {exc.code}", code=error_code) from exc
        except (urllib.error.URLError, OSError, TimeoutError) as exc:
            raise MarketplaceError(f"无法连接插件市场：{exc}") from exc
        if len(raw) > 2 * 1024 * 1024:
            raise MarketplaceError("市场响应超过大小限制")
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MarketplaceError("市场返回了无效 JSON") from exc
        if not isinstance(payload, dict) or payload.get("ok") is not True or not isinstance(payload.get("data"), dict):
            message = ""
            error_code = ""
            if isinstance(payload, dict) and isinstance(payload.get("error"), dict):
                message = str(payload["error"].get("message") or "")
                error_code = str(payload["error"].get("code") or "")
            raise MarketplaceError(message or "市场请求失败", code=error_code)
        return payload["data"]

    def _market_page_url(self) -> str:
        """市场社区页地址：任何请求都会建立会话并渲染 data-csrf 属性。"""
        root = self._site_root()
        if "index.php?lb_route=" in root.lower():
            return root
        return root + "/"

    def _ensure_market_session(self, *, force: bool = False) -> dict[str, str]:
        """获取匿名市场会话（LBMARKETSESSID Cookie + CSRF token）。

        先 GET 一次社区页，从 Set-Cookie 取会话、从 data-csrf 属性取令牌，
        即可无密钥通过写操作的 CSRF 校验。
        """
        with self._market_session_lock:
            session = self._market_session
            if not force and session.get("cookie") and session.get("csrf"):
                return dict(session)
            url = self._validate_endpoint(self._market_page_url())
            headers = {"User-Agent": "LumenBridge-Market/1", "Accept": "text/html,*/*"}
            try:
                headers["Cookie"] = f"LBMARKETVISITOR={self._get_visitor_token()}"
            except Exception:  # noqa: BLE001 - data_folder 不可用时退化为无 Cookie
                pass
            request = urllib.request.Request(url, headers=headers)
            try:
                with self._open(request) as response:
                    raw = response.read(512 * 1024 + 1)
                    set_cookies = response.headers.get_all("Set-Cookie") or []
            except urllib.error.HTTPError as exc:
                raise MarketplaceError(f"无法访问市场页面（HTTP {exc.code}）") from exc
            except (urllib.error.URLError, OSError, TimeoutError) as exc:
                raise MarketplaceError(f"无法访问市场页面：{exc}") from exc
            if len(raw) > 512 * 1024:
                raise MarketplaceError("市场页面超过大小限制")
            cookie_value = ""
            for item in set_cookies:
                match = re.match(rf"\s*{re.escape(_SESSION_COOKIE_NAME)}=([^;\s]+)", str(item))
                if match:
                    cookie_value = match.group(1)
                    break
            token_match = _CSRF_ATTR_RE.search(raw.decode("utf-8", "replace"))
            csrf = token_match.group(1) if token_match else ""
            if not cookie_value or not csrf:
                raise MarketplaceError("无法建立市场匿名会话（缺少会话 Cookie 或 CSRF 令牌）")
            fresh = {"cookie": cookie_value, "csrf": csrf}
            self._market_session = fresh
            return dict(fresh)

    def _anon_market_write(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """以匿名会话执行市场写操作（点赞/举报）。

        会话在服务端过期时返回 csrf_failed，此时强制刷新会话重试一次。
        """
        last_error: MarketplaceError | None = None
        for attempt in range(2):
            session = self._ensure_market_session(force=attempt > 0)
            cookie = f"{_SESSION_COOKIE_NAME}={session['cookie']}"
            try:
                cookie = f"LBMARKETVISITOR={self._get_visitor_token()}; {cookie}"
            except Exception:  # noqa: BLE001
                pass
            headers = {"X-CSRF-Token": session["csrf"], "Cookie": cookie}
            try:
                return self._request_json(path, method="POST", body=body, headers=headers)
            except MarketplaceError as exc:
                last_error = exc
                if exc.code == "csrf_failed":
                    continue
                raise
        raise last_error or MarketplaceError("市场写操作失败")

    def browse(self, *, search: str = "", category: str = "", sort: str = "score", page: int = 1, limit: int = 24) -> dict[str, Any]:
        safe_sort = sort if sort in {"time", "likes", "downloads", "score"} else "score"
        query = {"page": str(max(1, page)), "limit": str(max(1, min(100, limit))), "sort": safe_sort}
        if search.strip():
            query["q"] = search.strip()[:100]
        if category.strip():
            query["category"] = category.strip()[:32]
        data = self._request_json("market/plugins", query=query)
        items = data.get("items")
        if isinstance(items, list):
            for item in items:
                if isinstance(item, dict) and item.get("cover_url"):
                    item["cover_url"] = self._resolve_cover_url(item.get("cover_url"))
        return data

    def plugin_detail(self, market_id: str) -> dict[str, Any]:
        if not _MARKET_ID_RE.fullmatch(market_id):
            raise MarketplaceError("市场插件 ID 非法")
        data = self._request_json(f"market/plugins/{market_id}")
        if isinstance(data, dict) and data.get("cover_url"):
            data["cover_url"] = self._resolve_cover_url(data.get("cover_url"))
        return data

    def report_plugin(self, market_id: str, reason: str, contact: str = "") -> dict[str, Any]:
        """完全匿名举报：只需匿名会话 + CSRF，服务端以随机访客 Cookie 标识。"""
        if not _MARKET_ID_RE.fullmatch(market_id):
            raise MarketplaceError("市场插件 ID 非法")
        reason = str(reason).strip()[:4000]
        contact = str(contact).strip()[:254]
        if not reason:
            raise MarketplaceError("请填写举报内容")
        return self._anon_market_write(
            f"market/plugins/{market_id}/report", body={"reason": reason, "contact": contact}
        )

    def like_plugin(self, market_id: str, liked: bool) -> dict[str, Any]:
        """点赞/取消点赞市场插件（完全匿名，无需任何密钥）。

        访客身份由持久化的 LBMARKETVISITOR 随机 Cookie 承担，服务端只看到
        该 Cookie 的 HMAC——不涉及 QQ/管理员身份，也无法反推。
        """
        if not _MARKET_ID_RE.fullmatch(market_id):
            raise MarketplaceError("市场插件 ID 非法")
        return self._anon_market_write(
            f"market/plugins/{market_id}/like",
            body={"liked": bool(liked)},
        )

    @staticmethod
    def _select_release(detail: dict[str, Any], requested_version: str = "") -> dict[str, Any]:
        versions = detail.get("versions", [])
        if not isinstance(versions, list):
            raise MarketplaceError("市场版本信息格式无效")
        release = None
        release_version = ""
        for item in versions:
            if not isinstance(item, dict):
                continue
            if requested_version and str(item.get("version")) != requested_version:
                continue
            version = str(item.get("version") or "")
            if not _VERSION_RE.fullmatch(version):
                continue
            if not isinstance(item.get("download_url"), str) or not isinstance(item.get("sha256"), str):
                continue
            if release is None or version_cmp(version, release_version) > 0:
                release, release_version = item, version
        if release is None:
            raise MarketplaceError("未找到可安装的插件版本")
        digest = str(release.get("sha256") or "").lower()
        if not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise MarketplaceError("市场未提供有效 SHA-256")
        return release

    def _download_verified(self, url: str, sha256: str, *, expected_base: str = "", log=None, progress=None) -> str:
        """下载并校验 SHA-256；expected_base 用于指定主机 pin 的基准地址。

        默认 pin 到市场 api_url（scheme+host 必须一致），市场端被篡改也
        无法把下载指向任意主机；其它 API 来源可显式传入自身 base。
        log / progress 可选回调用于前端进度展示。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        self._validate_endpoint(url)
        parsed = urllib.parse.urlparse(url)
        base_parsed = urllib.parse.urlparse(self._validate_endpoint(expected_base or self._api_base()))
        url_pair = (parsed.scheme.lower(), (parsed.hostname or "").lower())
        base_pair = (base_parsed.scheme.lower(), (base_parsed.hostname or "").lower())
        if url_pair != base_pair:
            self.logger.warning(f"[Market] 插件下载地址与市场 API 主机不一致，已拒绝：{url}")
            raise MarketplaceError("插件下载地址必须与市场 API 同一主机")
        # 下载文件未校验 hash 前不进插件目录；HTTP 仅允许管理员显式开启
        allow_http = bool(self.config.get("allow_http", False))
        if parsed.scheme == "http" and not allow_http:
            raise MarketplaceError("插件下载地址必须使用 HTTPS")
        log(f"开始下载: {url}")
        temporary = tempfile.NamedTemporaryFile(prefix="lumen_market_", suffix=".zip", delete=False)
        path = temporary.name
        digest = hashlib.sha256()
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "LumenBridge-Market/1"})
            with self._open(request) as response:
                # 重定向后仍须满足 allow_http 且不得离开 pinned 主机（防 30x 降级绕过）
                final = urllib.parse.urlparse(response.geturl())
                if (final.hostname or "").lower() != (parsed.hostname or "").lower():
                    self.logger.warning(f"[Market] 插件下载重定向到其它主机，已拒绝：{response.geturl()}")
                    raise MarketplaceError("插件下载重定向地址非法")
                if final.scheme == "http" and not allow_http:
                    raise MarketplaceError("插件下载地址必须使用 HTTPS")
                # 部分 CDN/代理对下载返回 206 Partial Content
                if response.status < 200 or response.status >= 300:
                    raise MarketplaceError(f"插件下载返回 HTTP {response.status}")
                content_type = str(response.headers.get("Content-Type") or "").lower()
                if "zip" not in content_type and "octet-stream" not in content_type:
                    raise MarketplaceError("插件下载响应不是 ZIP 文件")
                content_length = response.headers.get("Content-Length")
                expected_size = int(content_length) if content_length and content_length.isdigit() else 0
                total = 0
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > self.max_download_bytes:
                        raise MarketplaceError("插件下载超过配置大小限制")
                    temporary.write(chunk)
                    digest.update(chunk)
                    if expected_size > 0:
                        pct = min(90, int(total / expected_size * 80) + 10)
                        progress(pct, f"下载中 {total // 1024}KB / {expected_size // 1024}KB")
                    elif total % (512 * 1024) < 64 * 1024:
                        progress(50, f"下载中 {total // 1024}KB")
            temporary.close()
            actual = digest.hexdigest()
            # 常量时间比较防时序侧信道
            if not hmac.compare_digest(actual, sha256.lower()):
                raise MarketplaceError("插件 SHA-256 校验失败，已拒绝安装")
            log(f"下载完成，SHA-256 校验通过 ({total // 1024}KB)")
            progress(90, "校验完成")
            return path
        except Exception:
            temporary.close()
            try:
                os.unlink(path)
            except OSError:
                pass
            raise

    def _run_on_main_wait(self, fn, timeout: int = 45):
        done = threading.Event()
        result: dict[str, Any] = {}
        cancelled = threading.Event()

        def wrapped() -> None:
            # 超时后排队中的任务不再执行，避免不可取消的副作用
            if cancelled.is_set():
                done.set()
                return
            try:
                result["value"] = fn()
            except Exception as exc:  # noqa: BLE001
                result["error"] = exc
            finally:
                done.set()

        # 主线程上直接同步执行防自死锁；getattr 兼容测试桩
        _on_main = getattr(self.plugin, "is_on_main_thread", None)
        if callable(_on_main) and _on_main():
            wrapped()
        else:
            self.plugin.run_on_main(wrapped)
        if not done.wait(timeout=timeout):
            cancelled.set()
            raise MarketplaceError("服务器主线程处理插件安装超时")
        if "error" in result:
            raise MarketplaceError(f"插件安装失败：{result['error']}")
        return result.get("value")

    def _stamp_origin(self, plugin_name: str, market_id: str, release: dict[str, Any]) -> None:
        manager = self.plugin.subplugin_manager
        if manager is None:
            raise MarketplaceError("子插件管理器不可用")
        with manager._lock:
            subplugin = manager.subplugins.get(plugin_name)
            folder = subplugin.folder if subplugin else manager.plugins_dir / plugin_name
            manifest_path = folder / "lumen.json"
            if not manifest_path.is_file():
                raise MarketplaceError("插件已安装但找不到 lumen.json")
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise MarketplaceError(f"无法写入市场来源记录：{exc}") from exc
            if not isinstance(manifest, dict):
                raise MarketplaceError("lumen.json 内容不是 JSON 对象，无法写入市场来源记录")
            manifest["_market"] = {
                "id": market_id,
                "source": "marketplace",
                "installed_version": str(release["version"]),
                "sha256": str(release["sha256"]).lower(),
                "download_url": str(release["download_url"]),
                "last_checked_at": int(time.time()),
            }
            # tmp + 原子替换，防进程中断留下半个 lumen.json
            tmp_manifest = manifest_path.with_name(manifest_path.name + ".tmp")
            tmp_manifest.write_text(json.dumps(manifest, ensure_ascii=False, indent=4), encoding="utf-8")
            tmp_manifest.replace(manifest_path)
            if subplugin:
                subplugin.manifest = manifest

    def _install_declared_dependencies(self, plugin_name: str, dependencies: list[str], *, upgrade: bool = False, log=None, progress=None) -> tuple[bool, str]:
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        if not dependencies:
            return True, ""
        manager = self.plugin.subplugin_manager
        pip_manager = self.plugin._get_pip_manager()
        if manager is None or pip_manager is None:
            return False, "pip 管理器不可用"
        log(f"检测到声明的依赖: {' '.join(dependencies)}")
        progress(96, "正在安装依赖")
        # 必须持 _pip_serial_lock，否则与 WebUI 安装任务并发会损坏 site-packages
        with self.plugin._pip_serial_lock:
            ok, message = pip_manager.install(dependencies, on_log=log, upgrade=upgrade)
        if not ok:
            return False, message
        progress(98, "正在热重载子插件")
        loaded = bool(self._run_on_main_wait(lambda: manager.reload_one(plugin_name), timeout=20))
        if not loaded:
            return False, "依赖已安装，但子插件热重载失败；请在子插件页面查看错误详情"
        log("依赖安装完成，子插件已重载")
        return True, message

    def _read_installed_requires(self, plugin_name: str) -> RequiresDeclaration:
        """读取已安装子插件的 requires 声明（优先运行记录，退回磁盘清单）。"""
        manager = self.plugin.subplugin_manager
        if manager is None:
            return RequiresDeclaration()
        with manager._lock:
            sp = manager.subplugins.get(plugin_name)
            if sp is not None:
                return parse_requires_from_manifest(sp.manifest)
        try:
            from ..subplugin.loader import _read_manifest_dict

            manifest = _read_manifest_dict(manager.plugins_dir / plugin_name / "lumen.json")
        except OSError:
            manifest = None
        return parse_requires_from_manifest(manifest)

    def _local_name_for_market_id(self, market_id: str) -> str:
        """按市场 ID 反查本地已装子插件名；无匹配时回退 market_id 本身。

        清单缺 name 字段时安装器需调用方提供兜底名：升级取现有目录名保持
        连续，全新安装取 market_id。
        """
        manager = self.plugin.subplugin_manager
        if manager is not None:
            with manager._lock:
                for subplugin in manager.subplugins.values():
                    origin = subplugin.manifest.get("_market") if isinstance(subplugin.manifest, dict) else None
                    if isinstance(origin, dict) and str(origin.get("id") or "") == market_id:
                        return subplugin.name
        return market_id

    def _find_market_plugin_by_manifest_name(self, name: str) -> dict[str, Any] | None:
        """按子插件名（lumen.json 的 name）在市场精确匹配插件。

        旧版服务端会忽略 manifest_name 参数返回未过滤列表，客户端必须
        逐项核对字段，防止装错插件。
        """
        try:
            data = self._request_json("market/plugins", query={"manifest_name": name, "limit": "20"})
        except MarketplaceError as exc:
            self.logger.warning(f"[Market] 按子插件名搜索市场失败: {name} ({exc})")
            return None
        items = data.get("items") if isinstance(data, dict) else None
        if not isinstance(items, list):
            return None
        for item in items:
            if not isinstance(item, dict) or str(item.get("manifest_name") or "") != name:
                continue
            market_id = str(item.get("id") or "")
            if not _MARKET_ID_RE.fullmatch(market_id):
                continue
            try:
                return self.plugin_detail(market_id)
            except MarketplaceError as exc:
                self.logger.warning(f"[Market] 获取依赖插件详情失败: {market_id} ({exc})")
                return None
        return None

    @staticmethod
    def _select_release_for_requirement(detail: dict[str, Any], req: PluginRequirement) -> dict[str, Any] | None:
        """从详情版本列表中选出满足约束的最高版本（不依赖列表顺序）。"""
        versions = detail.get("versions", [])
        if not isinstance(versions, list):
            return None
        best: dict[str, Any] | None = None
        best_version = ""
        for item in versions:
            if not isinstance(item, dict):
                continue
            if not isinstance(item.get("download_url"), str) or not isinstance(item.get("sha256"), str):
                continue
            version = str(item.get("version") or "")
            if not _VERSION_RE.fullmatch(version):
                continue
            if req.op and not req.satisfied_by(version):
                continue
            if best is None or version_cmp(version, best_version) > 0:
                best, best_version = item, version
        return best

    def _ensure_subplugin_requirement(
        self,
        req: PluginRequirement,
        *,
        plugin_name: str,
        log=None,
        progress=None,
        _dep_depth: int = 0,
        _dep_chain: tuple[str, ...] = (),
    ) -> tuple[bool, str]:
        """确保一条子插件依赖已满足；缺失时从市场自动安装（递归处理其依赖）。

        返回 (是否满足, 说明)：满足且本次未安装时说明为空；本次新装时说明
        为依赖名；无法满足时说明为原因（含提示安装/升级的完整信息）。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        if req.name in _dep_chain:
            chain = " → ".join(_dep_chain + (req.name,))
            return False, f"循环依赖: {chain}，请修正相关子插件的 requires 声明"
        manager = self.plugin.subplugin_manager
        if manager is None:
            return False, "子插件管理器不可用"
        with manager._lock:
            dep = manager.subplugins.get(req.name)
            local_version = str(dep.manifest.get("version") or "") if dep is not None else ""
        if dep is not None and dep.loaded and req.satisfied_by(local_version):
            return True, ""
        if dep is not None and not dep.loaded and req.satisfied_by(local_version):
            return False, (
                f"依赖 {req.display()} 已安装（v{local_version}）但未加载，"
                "可能被禁用或自身加载失败，请到子插件页面查看其错误信息"
            )

        detail = self._find_market_plugin_by_manifest_name(req.name)
        if detail is None:
            return False, f"缺少子插件依赖 {req.display()}：插件市场中没有找到，请手动安装后再试"
        release = self._select_release_for_requirement(detail, req)
        if release is None:
            return False, f"缺少子插件依赖 {req.display()}：市场中所有版本均不满足该约束"
        version = str(release.get("version") or "")
        if dep is not None and not _is_newer(version, local_version):
            # 上限型约束（如 <3.0）且市场无更高满足版本时无解
            return False, (
                f"依赖 {req.display()} 不满足：本地 v{local_version}，"
                f"市场可提供的最高满足版本为 v{version}，无法升级"
            )
        market_id = str(detail.get("id") or "")
        log(f"正在安装子插件依赖 {req.display()}（来自插件市场 {market_id}）")
        try:
            self.install(market_id, version, log=log, progress=progress, _dep_depth=_dep_depth, _dep_chain=_dep_chain)
        except MarketplaceError as exc:
            return False, f"自动安装依赖 {req.display()} 失败：{exc}"
        with manager._lock:
            dep = manager.subplugins.get(req.name)
            if dep is not None and dep.loaded and req.satisfied_by(str(dep.manifest.get("version") or "")):
                return True, req.name
        return False, f"依赖 {req.display()} 已安装但仍未成功加载，请查看子插件页面错误信息"

    def install_plugin_requirements(
        self,
        plugin_name: str,
        *,
        log=None,
        progress=None,
        _dep_depth: int = 1,
        _dep_chain: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """补齐已安装子插件的插件级依赖（requires），像 pip 依赖那样自动安装。

        - 子插件依赖：缺失时到市场按 manifest_name 精确匹配自动安装（递归）
        - Endstone 插件依赖：无法代装，缺失时收集进 missing 提示用户安装

        ``ok=False`` 只代表依赖未能全部满足，不代表目标插件安装失败。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        empty = {"ok": True, "message": "", "installed": [], "missing": [], "endstone_missing": []}
        if _dep_depth > _MAX_REQUIREMENT_DEPTH:
            chain = " → ".join(_dep_chain)
            return {
                "ok": False,
                "message": f"依赖层级过深（可能存在循环依赖）：{chain}",
                "installed": [], "missing": [], "endstone_missing": [],
            }
        declaration = self._read_installed_requires(plugin_name)
        if declaration.empty:
            return dict(empty)
        manager = self.plugin.subplugin_manager
        if manager is None:
            return dict(empty)
        if declaration.invalid:
            log(f"注意：{plugin_name} 的 requires 声明存在无法解析的项: {', '.join(declaration.invalid)}")

        installed: list[str] = []
        missing: list[str] = []

        # Endstone 依赖只能提示安装；server 不可用时按无法核实处理
        endstone_missing: list[str] = []
        if declaration.endstone:
            try:
                installed_endstone = manager._installed_endstone_plugins()
            except Exception:  # noqa: BLE001 - 服务器 API 不可用时按无法核实处理
                installed_endstone = None
            if installed_endstone is None:
                log(f"注意：无法获取服务器插件列表，跳过 {plugin_name} 的 Endstone 插件依赖核实")
            else:
                for req, _actual in check_endstone_requirements(declaration.endstone, installed_endstone):
                    endstone_missing.append(req.display())

        for req in declaration.subplugins:
            if req.name == plugin_name:
                continue
            ok, note = self._ensure_subplugin_requirement(
                req, plugin_name=plugin_name, log=log, progress=progress,
                _dep_depth=_dep_depth, _dep_chain=_dep_chain,
            )
            if ok:
                if note:
                    installed.append(note)
            else:
                missing.append(note)

        # 本次装了新依赖 → 热重载目标插件使 requires 检查重新通过
        if installed:
            progress(98, "正在热重载子插件")
            try:
                self._run_on_main_wait(lambda: manager.reload_one(plugin_name), timeout=30)
            except MarketplaceError as exc:
                log(f"依赖安装完成，但热重载 {plugin_name} 失败：{exc}")

        ok = not missing and not endstone_missing
        parts: list[str] = []
        if installed:
            parts.append(f"已自动安装依赖: {', '.join(installed)}")
        if endstone_missing:
            parts.append(
                "缺少 Endstone 插件 " + ", ".join(endstone_missing)
                + "，请安装对应插件并重启服务器后重试"
            )
        if missing:
            parts.append("; ".join(missing))
        return {
            "ok": ok,
            "message": "；".join(parts),
            "installed": installed,
            "missing": missing,
            "endstone_missing": endstone_missing,
        }

    def install(self, market_id: str, requested_version: str = "", *, upgrade_dependencies: bool = False, log=None, progress=None, _dep_depth: int = 0, _dep_chain: tuple[str, ...] = ()) -> dict[str, Any]:
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        log(f"正在获取插件详情: {market_id}")
        detail = self.plugin_detail(market_id)
        if str(detail.get("id") or "") != market_id:
            raise MarketplaceError("市场响应的插件 ID 不匹配")
        release = self._select_release(detail, requested_version)
        log(f"选中版本 v{release['version']}")
        path = self._download_verified(str(release["download_url"]), str(release["sha256"]), log=log, progress=progress)
        # 临时 zip 由主线程任务结束时删除；调用方仅兜底清理不会执行的任务
        cleaned = threading.Event()
        fallback_name = self._local_name_for_market_id(market_id)

        def _install_zip() -> Any:
            try:
                return manager.install_from_zip(path, fallback_name=fallback_name)
            finally:
                try:
                    os.unlink(path)
                except OSError:
                    pass
                cleaned.set()

        try:
            manager = self.plugin.subplugin_manager
            if manager is None:
                raise MarketplaceError("子插件管理器不可用")
            log("正在安装子插件...")
            progress(95, "正在安装")
            outcome = self._run_on_main_wait(_install_zip)
            if not isinstance(outcome, tuple) or len(outcome) != 3:
                raise MarketplaceError("子插件安装器返回无效结果")
            ok, message, name = bool(outcome[0]), str(outcome[1]), str(outcome[2])
            if not ok:
                raise MarketplaceError(message)
            log(f"子插件 {name} 安装成功")
            self._stamp_origin(name, market_id, release)
            dependencies = release.get("dependencies", [])
            if not isinstance(dependencies, list):
                dependencies = []
            result = self._complete_install(
                name, message,
                dependencies=[str(x) for x in dependencies],
                upgrade_dependencies=upgrade_dependencies, log=log, progress=progress,
                _dep_depth=_dep_depth, _dep_chain=_dep_chain,
            )
            result["market_id"] = market_id
            result["version"] = release["version"]
            # 分发到集群成员用：成员各自按同一 URL 下载并校验 sha256
            # （不重传字节，绕开 rpc 256KB 载荷上限）
            result["download_url"] = str(release.get("download_url") or "")
            result["sha256"] = str(release.get("sha256") or "")
            return result
        finally:
            if not cleaned.is_set():
                try:
                    os.unlink(path)
                except OSError:
                    pass

    def _complete_install(
        self, name: str, message: str, *, dependencies: list[str],
        upgrade_dependencies: bool = False, log=None, progress=None,
        _dep_depth: int = 0, _dep_chain: tuple[str, ...] = (),
    ) -> dict[str, Any]:
        """安装落盘后的公共收尾：pip 依赖 → 插件级依赖 → 结果汇总。

        ``_dep_depth`` 传调用方所在层级（内部再 +1），与递归安装的层级
        计数保持一致。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        manager = self.plugin.subplugin_manager
        dep_ok, dep_message = self._install_declared_dependencies(
            name, dependencies, upgrade=upgrade_dependencies, log=log, progress=progress
        )
        requirements = self.install_plugin_requirements(
            name, log=log, progress=progress,
            _dep_depth=_dep_depth + 1, _dep_chain=_dep_chain + (name,),
        )
        loaded = False
        version = ""
        if manager is not None:
            with manager._lock:
                installed = manager.subplugins.get(name)
                loaded = bool(installed and installed.loaded)
                if installed is not None:
                    version = str(installed.manifest.get("version") or "")
        return {
            "name": name,
            "version": version,
            "installed": True,
            "loaded": loaded,
            "message": message,
            "dependencies_ok": dep_ok,
            "dependencies_message": dep_message,
            "requirements_ok": bool(requirements.get("ok")),
            "requirements_message": str(requirements.get("message") or ""),
            "requirements_installed": list(requirements.get("installed") or []),
            "missing_requirements": list(requirements.get("missing") or []) + list(requirements.get("endstone_missing") or []),
            "endstone_missing": list(requirements.get("endstone_missing") or []),
            "restart_required": not loaded,
        }

    def install_subplugin_zip(self, zip_path: str | Path, *, log=None, progress=None) -> dict[str, Any]:
        """从本地 ZIP 安装子插件并补齐声明的依赖（URL / 上传安装共用管线）。

        与 :meth:`install` 共用依赖补全与结果结构；ZIP 落盘与可运行是
        两个状态，``loaded=False`` 时结果带 ``restart_required``。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        manager = self.plugin.subplugin_manager
        if manager is None:
            raise MarketplaceError("子插件管理器不可用")
        path = str(zip_path)

        def _install_zip() -> Any:
            return manager.install_from_zip(path)

        log("正在安装子插件...")
        progress(60, "正在安装子插件")
        outcome = self._run_on_main_wait(_install_zip)
        if not isinstance(outcome, tuple) or len(outcome) != 3:
            raise MarketplaceError("子插件安装器返回无效结果")
        ok, message, name = bool(outcome[0]), str(outcome[1]), str(outcome[2])
        if not ok:
            raise MarketplaceError(message)
        log(f"子插件 {name} 安装成功")
        dependencies: list[str] = []
        with manager._lock:
            installed = manager.subplugins.get(name)
            if installed is not None and isinstance(installed.manifest.get("dependencies"), list):
                dependencies = [str(x) for x in installed.manifest["dependencies"] if x]
        return self._complete_install(
            name, message, dependencies=dependencies, log=log, progress=progress,
        )

    def cached_updates(self) -> dict[str, dict[str, Any]]:
        """返回 WebUI 可安全读取的最近更新检查快照。"""
        with self._check_lock:
            return {name: dict(info) for name, info in self._last_checked.items()}

    def check_subplugin_updates(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """检查所有市场来源子插件的可用更新（单飞合并并发请求）。

        在途检查未完成时，后来者等待并复用其结果，避免重复请求与清单写入；
        在途结果是新鲜数据，对 force 调用方语义等价。
        """
        while True:
            with self._check_flight_lock:
                flight = self._check_flight
                if flight is None:
                    flight = {"event": threading.Event(), "result": None, "error": None}
                    self._check_flight = flight
                    break
            flight["event"].wait()
            if flight["error"] is not None:
                raise flight["error"]
            return flight["result"]
        try:
            result = self._do_check_subplugin_updates(force=force)
        except BaseException as exc:
            flight["error"] = exc
            raise
        else:
            flight["result"] = result
            return result
        finally:
            with self._check_flight_lock:
                self._check_flight = None
            flight["event"].set()

    def _do_check_subplugin_updates(self, *, force: bool = False) -> dict[str, dict[str, Any]]:
        """检查所有市场来源子插件；网络失败只记录错误，不影响运行中的子插件。

        网络请求在锁外执行，避免长时间持 _check_lock 阻塞 cached_updates()。
        """
        if not self.enabled:
            return {}
        manager = self.plugin.subplugin_manager
        if manager is None:
            return {}
        now = int(time.time())
        try:
            interval = max(60, min(7 * 86400, int(self.config.get("check_interval_seconds", _DEFAULT_CHECK_INTERVAL))))
        except (TypeError, ValueError):
            interval = _DEFAULT_CHECK_INTERVAL

        to_check: list[tuple[str, str, str]] = []  # (name, market_id, local_version)
        cached_results: dict[str, dict[str, Any]] = {}
        with self._check_lock:
            with manager._lock:
                plugins = list(manager.subplugins.values())
            for subplugin in plugins:
                origin = subplugin.manifest.get("_market", {}) if isinstance(subplugin.manifest, dict) else {}
                if not isinstance(origin, dict) or origin.get("source") != "marketplace":
                    continue
                market_id = str(origin.get("id") or "")
                local_version = str(subplugin.manifest.get("version") or origin.get("installed_version") or "0")
                if not _MARKET_ID_RE.fullmatch(market_id):
                    continue
                cached = self._last_checked.get(subplugin.name)
                if not force and cached and now - int(cached.get("checked_at", 0)) < interval:
                    cached_results[subplugin.name] = dict(cached)
                else:
                    to_check.append((subplugin.name, market_id, local_version))

        fresh_results: dict[str, dict[str, Any]] = {}
        for name, market_id, local_version in to_check:
            try:
                response = self._request_json(f"updates/plugin/{market_id}")
                latest = response.get("latest", {})
                if not isinstance(latest, dict):
                    raise MarketplaceError("市场更新数据格式无效")
                remote_version = str(latest.get("version") or "")
                available = bool(_VERSION_RE.fullmatch(remote_version) and _is_newer(remote_version, local_version))
                # 市场端字段类型不可信，逐项过滤转换
                deps_raw = latest.get("dependencies", [])
                deps_list = [str(d) for d in deps_raw if d] if isinstance(deps_raw, list) else []
                snapshot = {
                    "market_id": market_id,
                    "local_version": local_version,
                    "latest_version": remote_version,
                    "available": available,
                    "checked_at": now,
                    "error": "",
                    "dependencies": deps_list,
                }
                fresh_results[name] = snapshot
            except MarketplaceError as exc:
                fresh_results[name] = {
                    "market_id": market_id, "local_version": local_version,
                    "latest_version": "", "available": False, "checked_at": now,
                    "error": str(exc), "dependencies": [],
                }

        with self._check_lock:
            for name, snapshot in fresh_results.items():
                self._last_checked[name] = snapshot
                self._update_manifest_check_time(name, now)
        result: dict[str, dict[str, Any]] = {}
        with self._check_lock:
            for name, snapshot in fresh_results.items():
                result[name] = dict(snapshot)
        result.update(cached_results)
        return result

    def _update_manifest_check_time(self, plugin_name: str, timestamp: int) -> None:
        manager = self.plugin.subplugin_manager
        if manager is None:
            return
        with manager._lock:
            subplugin = manager.subplugins.get(plugin_name)
            if subplugin is None:
                return
            origin = subplugin.manifest.get("_market")
            if not isinstance(origin, dict):
                return
            origin["last_checked_at"] = timestamp
            manifest_path = subplugin.folder / "lumen.json"
            try:
                tmp_path = manifest_path.with_name(manifest_path.name + ".tmp")
                tmp_path.write_text(json.dumps(subplugin.manifest, ensure_ascii=False, indent=4), encoding="utf-8")
                os.replace(tmp_path, manifest_path)
            except OSError:
                pass

    def update(self, plugin_name: str, requested_version: str = "", *, update_dependencies: bool = True, log=None, progress=None) -> dict[str, Any]:
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        log(f"正在查找子插件 {plugin_name} 的市场来源...")
        manager = self.plugin.subplugin_manager
        if manager is None:
            raise MarketplaceError("子插件管理器不可用")
        with manager._lock:
            subplugin = manager.subplugins.get(plugin_name)
            if subplugin is None:
                raise MarketplaceError("未找到子插件")
            origin = subplugin.manifest.get("_market", {})
            if not isinstance(origin, dict) or origin.get("source") != "marketplace":
                raise MarketplaceError("该插件不是通过插件市场安装，仍可使用上传或下载链接手动升级")
            market_id = str(origin.get("id") or "")
            local_version = str(subplugin.manifest.get("version") or "")
        if not _MARKET_ID_RE.fullmatch(market_id):
            raise MarketplaceError("市场来源记录无效")
        if requested_version:
            # 后端兜底防降级：防直接调 API 用旧版本覆盖本地
            if not _VERSION_RE.fullmatch(requested_version):
                raise MarketplaceError("请求更新的版本号非法")
            if not _is_newer(requested_version, local_version):
                raise MarketplaceError(f"目标版本 v{requested_version} 不高于当前版本 v{local_version}，已拒绝降级更新")
            log(f"目标更新版本: v{requested_version}")
        return self.install(market_id, requested_version, upgrade_dependencies=update_dependencies, log=log, progress=progress)

    def update_all(self, *, log=None, progress=None) -> dict[str, Any]:
        """一键更新全部有新版本的市场子插件到最新版。

        单个插件失败不中断其余更新（逐个隔离）；进度按插件数量均分，
        每个插件内部再由 install 的下载/安装阶段细分。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        log("正在检查所有子插件的可用更新...")
        updates = self.check_subplugin_updates(force=True)
        pending = [
            (name, info) for name, info in sorted(updates.items())
            if info.get("available") and info.get("market_id")
        ]
        total = len(pending)
        results: list[dict[str, Any]] = []
        if not total:
            return {"total": 0, "updated": [], "failed": [], "message": "没有需要更新的子插件"}

        for idx, (name, info) in enumerate(pending):
            base = idx * 90 // total
            span = max(1, (idx + 1) * 90 // total - base)
            label = f"[{idx + 1}/{total}] {name}"
            log(f"开始更新 {label}: v{info.get('local_version', '?')} → v{info.get('latest_version', '?')}")
            entry = {
                "name": name,
                "market_id": str(info.get("market_id") or ""),
                "from_version": str(info.get("local_version") or ""),
                "to_version": "",
                "ok": False,
                "error": "",
            }
            try:
                # 默认参数在 def 时求值，防闭包读到后续迭代的循环变量
                def _sub_progress(
                    pct: float,
                    _label: str = "",
                    *,
                    _base: int = base,
                    _span: int = span,
                    _fallback_label: str = label,
                ) -> None:
                    progress(_base + int(pct * _span / 100), _label or _fallback_label)

                result = self.update(name, "", update_dependencies=True, log=log, progress=_sub_progress)
                entry["ok"] = True
                entry["to_version"] = str(result.get("version") or info.get("latest_version") or "")
                log(f"{label} 更新成功")
            except Exception as exc:  # noqa: BLE001
                entry["error"] = str(exc)
                self.logger.warning(f"[Market] 批量更新 {name} 失败: {exc}")
                log(f"{label} 更新失败: {exc}")
            results.append(entry)

        ok_count = sum(1 for r in results if r["ok"])
        fail_count = total - ok_count
        progress(100, "完成")
        return {
            "total": total,
            "updated": [r for r in results if r["ok"]],
            "failed": [r for r in results if not r["ok"]],
            "message": f"批量更新完成: 成功 {ok_count} 个, 失败 {fail_count} 个",
        }

    def update_dependencies(self, plugin_name: str, *, log=None, progress=None) -> dict[str, Any]:
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        manager = self.plugin.subplugin_manager
        if manager is None:
            raise MarketplaceError("子插件管理器不可用")
        with manager._lock:
            subplugin = manager.subplugins.get(plugin_name)
            if subplugin is None:
                raise MarketplaceError("未找到子插件")
            # 字符串 dependencies 会被逐字符拆分（pip install o p e n a i）
            deps_raw = subplugin.manifest.get("dependencies", [])
            dependencies = [str(x) for x in deps_raw if x] if isinstance(deps_raw, list) else []
        ok, message = self._install_declared_dependencies(plugin_name, dependencies, upgrade=True, log=log, progress=progress)
        return {"name": plugin_name, "dependencies_ok": ok, "message": message, "restart_required": not ok}

    def framework_update_info(self) -> dict[str, Any]:
        base = str(self.plugin.config_manager.data.get("updates", {}).get("api_url") or "").strip()
        if not base:
            return {"configured": False, "available": False}
        root = self._site_root(base)
        prefix_match = _API_PREFIX_RE.search(base.rstrip("/"))
        prefix = prefix_match.group(0) if prefix_match else _DEFAULT_API_PREFIX
        query_url = root + "/index.php?lb_route=" + urllib.parse.quote(prefix + "/updates/lumenbridge", safe="/")
        if base.rstrip("/").endswith("/updates/lumenbridge"):
            candidates = [base] if "index.php?lb_route=" in base.lower() else [base, query_url]
        else:
            pretty = self._api_base(base).rstrip("/") + "/updates/lumenbridge"
            candidates = [pretty, query_url]
        # 与市场同站时复用路由形式探测缓存，避免每次先吃一次 404
        if root == self._site_root() and self._route_style:
            wanted = "index.php?lb_route=" if self._route_style == "query" else ""
            filtered = [u for u in candidates if ("index.php?lb_route=" in u.lower()) == bool(wanted)]
            candidates = filtered or candidates
        headers = {"User-Agent": "LumenBridge-Update/1"}
        for url in candidates:
            self._validate_endpoint(url)
            try:
                data = self._request_json_at(url, headers=headers)
            except _RouteNotFoundError:
                continue
            if root == self._site_root():
                self._remember_route_style("query" if "index.php?lb_route=" in url.lower() else "pretty")
            latest = data.get("latest", {}) if data.get("available") else {}
            latest_version = str(latest.get("version") or "") if isinstance(latest, dict) else ""
            current = str(getattr(self.plugin, "VERSION", "0"))
            return {"configured": True, "available": bool(latest_version and _is_newer(latest_version, current)), "current_version": current, "latest": latest}
        raise MarketplaceError("框架更新服务返回 HTTP 404")

    def stage_framework_update(self, *, log=None, progress=None) -> dict[str, Any]:
        """验证并原子暂存新 wheel（下载校验 + 新旧 wheel 原子替换 + 旧版备份）。

        Endstone 未暴露将运行中同名 wheel 卸载并替换的安全 API，禁用自身会留下半初始化
        管理面板，因此只做可逆的文件级原子暂存。暂存后需在命令上下文执行
        /lumen update framework -y（等同 /reload）或重启服务器生效；子插件仍可热重载。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        with self._framework_update_lock:
            return self._do_stage_framework_update(log=log, progress=progress)

    def _do_stage_framework_update(self, *, log=None, progress=None) -> dict[str, Any]:
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        info = self.framework_update_info()
        if not info.get("configured"):
            raise MarketplaceError("未配置版本更新 API")
        if not info.get("available"):
            raise MarketplaceError("当前没有可用的 LumenBridge 新版本")
        latest = info.get("latest")
        if not isinstance(latest, dict):
            raise MarketplaceError("版本更新数据格式无效")
        version = str(latest.get("version") or "")
        download_url = str(latest.get("download_url") or "")
        sha256 = str(latest.get("sha256") or "").lower()
        if not _VERSION_RE.fullmatch(version) or not download_url or not re.fullmatch(r"[a-f0-9]{64}", sha256):
            raise MarketplaceError("版本更新记录缺少有效版本、下载地址或 SHA-256")
        # 幂等复用：同版本同哈希已暂存时跳过重复下载
        receipt_path = Path(self.plugin.data_folder) / "data" / "framework_update.json"
        plugins_dir = Path(self.plugin.data_folder).parent
        if not plugins_dir.is_dir():
            raise MarketplaceError(f"无法确定 Endstone plugins 目录：{plugins_dir}")
        target = plugins_dir / f"endstone_lumenbridge-{version}-py3-none-any.whl"
        if receipt_path.is_file() and target.is_file():
            try:
                receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, UnicodeDecodeError):
                receipt = None
            if (
                isinstance(receipt, dict)
                and receipt.get("to_version") == version
                and str(receipt.get("sha256") or "").lower() == sha256
                and receipt.get("wheel") == target.name
                and self._file_sha256(target) == sha256
            ):
                return receipt
        # 框架更新的 pin 基准是 updates.api_url（未配置时退回市场 api_url）
        updates_base = str(self.plugin.config_manager.data.get("updates", {}).get("api_url") or "").strip()
        log(f"开始下载 LumenBridge v{version}")
        download = self._download_verified(
            download_url, sha256,
            expected_base=self._api_base(updates_base) if updates_base else "",
            log=log, progress=progress,
        )
        try:
            log("正在校验 wheel 元数据...")
            try:
                with zipfile.ZipFile(download) as wheel:
                    metadata_name = next(name for name in wheel.namelist() if name.endswith(".dist-info/METADATA"))
                    metadata = wheel.read(metadata_name).decode("utf-8", "replace")
            except (OSError, zipfile.BadZipFile, StopIteration) as exc:
                raise MarketplaceError("更新下载不是有效的 Python wheel") from exc
            name_match = re.search(r"^Name:\s*(.+)$", metadata, re.MULTILINE | re.IGNORECASE)
            version_match = re.search(r"^Version:\s*(.+)$", metadata, re.MULTILINE | re.IGNORECASE)
            dist_name = _normalize_distribution_name(name_match.group(1).strip()) if name_match else ""
            wheel_version = version_match.group(1).strip() if version_match else ""
            if dist_name != "endstone_lumenbridge" or wheel_version != version:
                raise MarketplaceError("wheel 元数据与市场发布版本不匹配")

            stage = plugins_dir / f".{target.name}.download"
            backup_dir = plugins_dir / ".lumenbridge_update_backups" / time.strftime("%Y%m%d-%H%M%S")
            try:
                shutil.copyfile(download, stage)
                # 先放新 wheel 再移旧的（防目录短暂无 wheel）；移出失败须回滚
                os.replace(stage, target)
                moved: list[Path] = []
                try:
                    for old in plugins_dir.glob("endstone_lumenbridge-*.whl"):
                        if old.resolve() == target.resolve():
                            continue
                        backup_dir.mkdir(parents=True, exist_ok=True)
                        shutil.move(str(old), str(backup_dir / old.name))
                        moved.append(old)
                except OSError:
                    try:
                        target.unlink(missing_ok=True)
                        for old in moved:
                            shutil.move(str(backup_dir / old.name), str(old))
                    except OSError:
                        pass
                    raise
            except OSError as exc:
                try:
                    stage.unlink(missing_ok=True)
                except OSError:
                    pass
                raise MarketplaceError(f"无法原子暂存更新 wheel：{exc}") from exc
            receipt = {
                "from_version": str(info.get("current_version") or ""),
                "to_version": version,
                "sha256": sha256,
                "wheel": target.name,
                "backup_directory": str(backup_dir) if backup_dir.exists() else "",
                "staged_at": int(time.time()),
                "restart_required": False,
            }
            receipt_dir = Path(self.plugin.data_folder) / "data"
            receipt_dir.mkdir(parents=True, exist_ok=True)
            (receipt_dir / "framework_update.json").write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            self._cleanup_framework_backups(keep=3)
            log(f"新版本 v{version} 已暂存就绪，执行 /lumen update framework -y 热重载生效")
            return receipt
        finally:
            try:
                os.unlink(download)
            except OSError:
                pass

    def _cleanup_framework_backups(self, keep: int = 3) -> None:
        """清理过旧的框架更新备份目录，仅保留最近 keep 份。

        目录名为定长时间戳，字典序即时间序；最新一份（回滚所用）不会被清理。
        """
        root = Path(self.plugin.data_folder).parent / ".lumenbridge_update_backups"
        if not root.is_dir():
            return
        try:
            entries = sorted(d for d in root.iterdir() if d.is_dir())
            for old in (entries[:-keep] if keep > 0 else entries):
                shutil.rmtree(old, ignore_errors=True)
        except OSError:
            pass

    @staticmethod
    def _file_sha256(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def staged_framework_update(self) -> dict[str, Any] | None:
        """返回当前有效且待应用的暂存回执；无则返回 None（仅本地校验，不触网）。

        版本不高于当前运行版本或 wheel 哈希不一致的回执视为无效。
        """
        receipt_path = Path(self.plugin.data_folder) / "data" / "framework_update.json"
        if not receipt_path.is_file():
            return None
        try:
            receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError):
            return None
        if not isinstance(receipt, dict):
            return None
        version = str(receipt.get("to_version") or "")
        wheel = str(receipt.get("wheel") or "")
        sha256 = str(receipt.get("sha256") or "").lower()
        if not _VERSION_RE.fullmatch(version) or not wheel or not re.fullmatch(r"[a-f0-9]{64}", sha256):
            return None
        if not _is_newer(version, str(getattr(self.plugin, "VERSION", "0"))):
            return None
        target = Path(self.plugin.data_folder).parent / wheel
        if not target.is_file() or self._file_sha256(target) != sha256:
            return None
        return receipt

    def apply_framework_update(self, *, log=None, progress=None) -> dict[str, Any]:
        """暂存新 wheel 并返回热重载指引（本方法绝不触发重载）。

        ⚠ 在调度器任务内执行 reload 会导致崩服：cancelTasks →
        removeCancelledTasks 会改动 mainThreadHeartbeat 正在迭代的队列，
        悬垂引用 → SIGSEGV。热重载必须由管理员在命令上下文触发
        （/lumen update framework -y），见 :meth:`execute_framework_reload`。
        """
        log = log or (lambda _msg: None)
        progress = progress or (lambda _pct, _label="": None)
        with self._framework_update_lock:
            receipt = self._do_stage_framework_update(log=log, progress=progress)
        return {
            "staged": True,
            "from_version": str(receipt.get("from_version") or ""),
            "to_version": str(receipt.get("to_version") or ""),
            "wheel": str(receipt.get("wheel") or ""),
            "restart_required": False,
            # 热重载须由管理员在命令上下文触发，不能在后台线程/调度器任务内执行
            "reload_required": True,
        }

    def execute_framework_reload(self, *, log=None) -> dict[str, Any]:
        """同步执行框架热重载（等同 /reload）并校验新实例，失败自动回滚。

        ⚠ 只允许在主线程命令/事件上下文调用：调度器任务内 reload 会因
        removeCancelledTasks 改动正在迭代的队列而 SIGSEGV；后台线程会在
        错误线程触碰 Level 与 PluginManager。命令执行阶段不在调度器心跳内，
        是唯一安全的进程内触发点。

        走官方 ``Server.reload()``，会重载服务器内全部 Endstone 插件。
        不能用 disable_plugin + load_plugin 手工替换：旧插件名仍留在
        PluginManager 的 lookup_names_ 里，同名加载会被拒绝。
        """
        receipt = self.staged_framework_update()
        if receipt is None:
            raise MarketplaceError("没有已就绪的框架更新，请先执行 /lumen update framework 暂存新版本")
        version = str(receipt.get("to_version") or "")
        plugins_dir = Path(self.plugin.data_folder).parent
        target = plugins_dir / str(receipt.get("wheel") or "")
        backup_directory = str(receipt.get("backup_directory") or "")
        log = log or (lambda _msg: None)
        old_plugin = self.plugin
        logger = self.logger
        old_plugin.logger.info(f"[Update] 开始热重载至 v{version}（等同 /reload，服务器插件将全部重载）")
        log(f"正在热重载至 v{version}（等同 /reload，服务器插件将全部重载）...")
        # server.reload() 不经过命令系统，须显式标记 reload 意图
        try:
            old_plugin.note_reload_intent()
        except Exception:  # noqa: BLE001
            pass

        def _restore_backup(reason: str) -> bool:
            logger.error(f"[Update] {reason}")
            return self._restore_backup_wheel(target, backup_directory, plugins_dir)

        def _trigger_reload(server: Any) -> None:
            reload_api = getattr(server, "reload", None)
            if callable(reload_api):
                reload_api()
            else:  # 旧版 Endstone 无 Server.reload 绑定，回退命令派发
                server.dispatch_command(server.command_sender, "reload")

        # reload 后只触碰局部引用与新实例，不再访问旧插件服务
        server = old_plugin.server
        manager = server.plugin_manager
        try:
            _trigger_reload(server)
            new_plugin = manager.get_plugin("lumenbridge")
            if new_plugin is None or not manager.is_plugin_enabled(new_plugin):
                raise RuntimeError("热重载后未检测到已启用的 LumenBridge 插件")
            log(f"热重载完成，当前版本 v{new_plugin.version}")
            new_plugin.logger.info(f"[Update] 热重载完成，当前版本 v{new_plugin.version}")
            return {"ok": True, "to_version": str(new_plugin.version)}
        except Exception as exc:  # noqa: BLE001
            logger.error(f"[Update] 热重载失败：{exc}")
            if _restore_backup("已回滚旧 wheel，正在再次热重载以恢复旧版本"):
                try:
                    _trigger_reload(server)
                    recovered = manager.get_plugin("lumenbridge")
                    if recovered is not None and manager.is_plugin_enabled(recovered):
                        logger.error(
                            f"[Update] 已恢复旧版本 v{recovered.version} 运行；"
                            "新版本更新失败，请检查服务器日志或联系开发者"
                        )
                        return {"ok": False, "error": str(exc), "recovered_version": str(recovered.version)}
                except Exception as exc2:  # noqa: BLE001
                    logger.error(f"[Update] 恢复旧版本时出错：{exc2}")
            logger.error("[Update] 自动恢复未完成，请重启服务器以恢复 LumenBridge 运行")
            return {"ok": False, "error": str(exc)}

    @staticmethod
    def _restore_backup_wheel(target: Path, backup_directory: str, plugins_dir: Path) -> bool:
        """移除失败的新 wheel 并放回备份中最高版本的旧 wheel，返回是否放回成功。"""
        try:
            target.unlink(missing_ok=True)
            if backup_directory:
                backup_dir = Path(backup_directory)
                # 按语义版本挑最高（字典序下 "1.0.9" > "1.0.10"）
                wheels = list(backup_dir.glob("endstone_lumenbridge-*.whl"))
                if wheels:
                    def _wheel_version(p: Path) -> tuple[int, ...]:
                        parts = p.stem.split("-")
                        return _version_tuple(parts[1]) if len(parts) > 1 else (0,)
                    wheel = max(wheels, key=_wheel_version)
                    shutil.copyfile(wheel, plugins_dir / wheel.name)
                    return True
        except OSError:
            pass
        return False

    def _make_reload_ghost(self):
        """构造"幽灵所有者"插件：已初始化、已启用、但未注册到 PluginManager。

        直接 new 的 Plugin 实例无法通过 pybind 类型检查且内部指针未初始化。
        唯一可行路径：临时替换 load_plugin 返回幽灵实例，走 C++ initPlugin
        完成初始化，再借与运行中插件同名被重名拒绝而不注册——其调度任务
        不会在热重载中被取消。

        副作用：日志出现重名 ERROR 与 "Enabling lumenbridge v0.0.0"，均预期。
        """
        import endstone.plugin.plugin_loader as plm
        from endstone.plugin import Plugin, PluginDescription

        class _ReloadGhost(Plugin):
            """生命周期全 no-op 的幽灵：只作为热重载任务的 owner 存在。"""

            version = "0.0.0"
            api_version = "0.11"

            def on_load(self) -> None:
                pass

            def on_enable(self) -> None:
                pass

            def on_disable(self) -> None:
                pass

        plugins_dir = Path(self.plugin.data_folder).parent
        wheel = next(plugins_dir.glob("endstone_lumenbridge-*.whl"), None)
        if wheel is None:
            raise MarketplaceError("plugins 目录中未找到 LumenBridge wheel，无法构造热重载通道")

        captured: list = []
        orig_load = plm.PythonPluginLoader.load_plugin

        def _ghost_loader(_loader, _file):
            ghost = _ReloadGhost()
            # 同名：initPlugin 初始化后被重名拒绝 → 不注册
            ghost._description = PluginDescription(name="lumenbridge", version="0.0.0")
            captured.append(ghost)
            return ghost

        plm.PythonPluginLoader.load_plugin = _ghost_loader
        try:
            # 返回 None 属预期（重名被拒），幽灵已被 C++ initPlugin 初始化
            self.plugin.server.plugin_manager.load_plugin(str(wheel))
        finally:
            plm.PythonPluginLoader.load_plugin = orig_load

        if not captured:
            raise MarketplaceError("构造热重载幽灵所有者失败")
        ghost = captured[0]
        if not ghost.is_enabled:
            # 调度器 validate() 只认 is_enabled，经 loader 正规启用
            ghost.plugin_loader.enable_plugin(ghost)
        return ghost

    def _ghost_two_phase_reload(
        self,
        *,
        channel: str,
        timeout: float,
        on_reload: "Callable[[Any, Any, Callable[..., None]], None]",
        on_error: "Callable[[Exception, Any, Any, Callable[..., None]], None]",
    ) -> dict[str, Any]:
        """经幽灵所有者执行两阶段热重载的公共骨架。

        phase1（tick T）disable_plugins() 禁用全部插件，cancelTasks 只置
        标志不动队列；tick T+1 心跳开头 removeCancelledTasks 在任务迭代
        之外安全清理；phase2（tick T+1）执行 on_reload 里的 server.reload()
        ——无已取消任务，不会改写正在迭代的队列 → 无悬垂引用。

        on_reload / on_error 接收 (ghost, glog, finish)；on_error 内的恢复
        动作同样不得直接 reload，须经 ghost 再走两阶段调度。
        """
        try:
            self.plugin.note_reload_intent()
        except Exception:  # noqa: BLE001
            pass

        ghost = self._make_reload_ghost()
        glog = ghost.logger
        pm = self.plugin.server.plugin_manager
        scheduler = self.plugin.server.scheduler
        glog.info(f"[{channel}] 热重载通道就绪")

        done = threading.Event()
        outcome: dict[str, Any] = {}

        def _finish(**kv) -> None:
            outcome.update(kv)
            done.set()

        def phase1() -> None:
            glog.info(f"[{channel}] phase1: 禁用全部插件（任务取消仅置标志）")
            try:
                pm.disable_plugins()
                glog.info(f"[{channel}] phase1: 插件已全部禁用")
            except Exception as exc:  # noqa: BLE001
                glog.error(f"[{channel}] phase1 失败：{exc!r}")
                _finish(ok=False, error=f"禁用插件阶段失败：{exc}")

        def phase2() -> None:
            glog.info(f"[{channel}] phase2: 执行 server.reload()")
            try:
                on_reload(ghost, glog, _finish)
            except Exception as exc:  # noqa: BLE001
                glog.error(f"[{channel}] phase2 失败：{exc!r}")
                on_error(exc, ghost, glog, _finish)

        scheduler.run_task(ghost, phase1, delay=5)
        scheduler.run_task(ghost, phase2, delay=6)

        if not done.wait(timeout=timeout):
            return {"ok": False, "error": f"热重载超时（{timeout:g} 秒）未完成，请检查服务器日志确认结果"}
        return outcome

    def safe_framework_reload(self, *, log=None, timeout: float = 180.0) -> dict[str, Any]:
        """在任意线程（如 WebUI 后台任务线程）安全触发框架热重载。

        两阶段调度见 :meth:`_ghost_two_phase_reload`；失败回滚同样必须
        两阶段（先 disable 再 restore+reload）。阻塞到完成或超时；期间
        WebUI 面板短暂不可访问，前端应轮询健康检查。
        """
        receipt = self.staged_framework_update()
        if receipt is None:
            raise MarketplaceError("没有已就绪的框架更新，请先下载暂存新版本")
        version = str(receipt.get("to_version") or "")
        log = log or (lambda _msg: None)
        server = self.plugin.server
        pm = server.plugin_manager
        scheduler = server.scheduler
        plugins_dir = Path(self.plugin.data_folder).parent
        target = plugins_dir / str(receipt.get("wheel") or "")
        backup_directory = str(receipt.get("backup_directory") or "")
        log(f"正在通过安全通道热重载至 v{version}...")

        def on_reload(ghost, glog, finish) -> None:
            server.reload()
            new_plugin = pm.get_plugin("lumenbridge")
            if new_plugin is None or not pm.is_plugin_enabled(new_plugin):
                raise RuntimeError("热重载后未检测到已启用的 LumenBridge 插件")
            glog.info(f"[Update] 热重载完成，当前版本 v{new_plugin.version}")
            finish(ok=True, to_version=str(new_plugin.version))

        def on_error(exc, ghost, glog, finish) -> None:
            glog.error("[Update] 开始两阶段回滚")

            def phase3() -> None:
                glog.info("[Update] phase3: 回滚前禁用全部插件")
                try:
                    pm.disable_plugins()
                except Exception as inner:  # noqa: BLE001
                    glog.error(f"[Update] phase3 失败：{inner!r}")

            def phase4() -> None:
                try:
                    if not self._restore_backup_wheel(target, backup_directory, plugins_dir):
                        glog.error("[Update] 回滚失败：未能放回旧 wheel，请重启服务器恢复运行")
                        finish(ok=False, error="回滚失败，请重启服务器恢复 LumenBridge 运行")
                        return
                    server.reload()
                    recovered = pm.get_plugin("lumenbridge")
                    if recovered is not None and pm.is_plugin_enabled(recovered):
                        glog.error(
                            f"[Update] 已恢复旧版本 v{recovered.version} 运行；"
                            "新版本更新失败，请检查服务器日志或联系开发者"
                        )
                        finish(ok=False, error="新版本启动失败，已自动回滚旧版本", recovered_version=str(recovered.version))
                    else:
                        glog.error("[Update] 回滚后仍未检测到已启用的 LumenBridge，请重启服务器")
                        finish(ok=False, error="回滚后仍未恢复，请重启服务器")
                except Exception as inner:  # noqa: BLE001
                    glog.error(f"[Update] 回滚阶段出错：{inner!r}")
                    finish(ok=False, error=f"回滚阶段出错：{inner}")

            # 任务内直接二次 reload 会改写迭代队列，须再走两阶段回滚
            scheduler.run_task(ghost, phase3, delay=2)
            scheduler.run_task(ghost, phase4, delay=4)

        outcome = self._ghost_two_phase_reload(
            channel="Update", timeout=timeout, on_reload=on_reload, on_error=on_error,
        )
        if outcome.get("ok"):
            log(f"热重载完成，当前版本 v{outcome.get('to_version')}")
        return outcome

    def safe_server_reload(self, *, log=None, timeout: float = 120.0) -> dict[str, Any]:
        """全服热重载（等同 /reload）：不替换任何文件，仅重启全部插件。

        与 :meth:`safe_framework_reload` 共用两阶段 ghost 调度，但无暂存
        更新前置与 wheel 回滚。期间 WebUI 短暂下线，前端应轮询健康检查
        自动刷新。
        """
        log = log or (lambda _msg: None)
        server = self.plugin.server
        pm = server.plugin_manager

        def on_reload(ghost, glog, finish) -> None:
            server.reload()
            new_plugin = pm.get_plugin("lumenbridge")
            if new_plugin is None or not pm.is_plugin_enabled(new_plugin):
                raise RuntimeError("热重载后未检测到已启用的 LumenBridge 插件")
            glog.info(f"[WebUI] 全服热重载完成，LumenBridge v{new_plugin.version} 已恢复")
            finish(ok=True, version=str(new_plugin.version))

        def on_error(exc, ghost, glog, finish) -> None:
            finish(ok=False, error=f"热重载失败：{exc}，请查看服务器日志")

        log("正在通过安全通道执行全服热重载...")
        outcome = self._ghost_two_phase_reload(
            channel="WebUI", timeout=timeout, on_reload=on_reload, on_error=on_error,
        )
        if outcome.get("ok"):
            log("全服热重载完成")
        return outcome
