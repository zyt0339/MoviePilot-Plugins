import hashlib
import os
import re
from random import randrange
from pathlib import Path
from threading import Event, RLock
from urllib.parse import urlsplit
from typing import Any, Dict, List, Optional, Tuple, Union

import requests
from apscheduler.triggers.cron import CronTrigger

try:
    from bencode import bdecode, bencode
except ImportError:
    # MoviePilot Lite 不再预装 fast-bencode，复用宿主保留的 torrentool 编解码实现
    from torrentool.bencode import Bencode

    def bdecode(data):
        return Bencode.decode(data)

    def bencode(data):
        return Bencode.encode(data)

from app.chain.download import DownloadChain
from app.db.oper.site import SiteOper
from app.schemas import ServiceInfo
from app.schemas.types import MessageType
from app.sdk.config import settings
from app.sdk.logging import logger
from app.sdk.media import TorrentInfo as DownloadCandidate
from app.sdk.network import SitesHelper
from app.sdk.plugin import _PluginBase
from app.sdk.scheduler import add_plugin_once_job, remove_plugin_once_job
from app.sdk.services import DownloaderHelper
from app.sdk.string import StringUtils


PORCELAIN_SITE_NAME = "瓷器"
PORCELAIN_QUERY_URL = "https://api.hdwing.org/v1/comp/pieces-hash"
PORCELAIN_DOMAIN = "hdwing.org"
PORCELAIN_SITE_ALIASES = (PORCELAIN_SITE_NAME, "hdchina", "hdwing")
DEFAULT_QUERY_GAP_SECONDS = 6
BATCH_QUERY_RETRIES = 3
BATCH_QUERY_RETRY_GAP = 10
TORRENT_DOWNLOAD_COOLDOWN = 30 * 60


class CSSiteConfig(object):
    """瓷器站点的辅种配置。"""

    def __init__(
            self,
            name: str = None,
            url: str = None,
            passkey: str = None,
            id: int = None,
            cookie: str = None,
            ua: str = None,
            proxy: bool = None,
            query_gap: int = DEFAULT_QUERY_GAP_SECONDS,
    ) -> None:
        """保存站点查询凭据、代理与请求间隔。"""
        self.name = name
        self.url = url
        self.passkey = passkey
        self.id = id
        self.cookie = cookie
        self.ua = ua
        self.proxy = proxy
        self.query_gap = query_gap

    @property
    def is_supported(self) -> bool:
        """识别瓷器的中英文站点名。"""
        return (self.name or "").strip().casefold() in PORCELAIN_SITE_ALIASES

    def get_torrent_url(self, torrent_id: str):
        """按站点协议生成普通种子或开放 API 下载地址。"""
        return f"{self.url.rstrip('/')}/download.php?id={torrent_id}&passkey={self.passkey}"


class TorInfo:
    """保存本地种子身份或远端命中结果及下载直链。"""

    def __init__(
            self,
            site_name: str = None,
            info_hash: str = None,
            pieces_hash: str = None,
            torrent_id: str = None,
            download_url: Optional[str] = None,
    ) -> None:
        """初始化站点种子标识与指纹。"""
        self.site_name = site_name
        self.info_hash = info_hash
        self.pieces_hash = pieces_hash
        self.torrent_id = torrent_id
        self.download_url = download_url
        self.torrent_announce = None
        self.info = None

    @staticmethod
    def remote(site_name: str, pieces_hash: str, torrent_id: str, download_url: Optional[str] = None):
        """构造保留原始指纹的远端辅种命中结果。"""
        return TorInfo(
            site_name=site_name, pieces_hash=pieces_hash, torrent_id=torrent_id, download_url=download_url
        )

    @staticmethod
    def from_data(data: bytes) -> Tuple[Optional[Any], Optional[str]]:
        """解析种子元数据并计算内容身份与分片指纹。"""
        try:
            torrent = bdecode(data)
            info = torrent["info"]
            pieces = info["pieces"]
            # bdecode 会把合法 UTF-8 分片解为字符串，计算 SHA1 前恢复原始字节。
            if isinstance(pieces, str):
                pieces = pieces.encode("utf-8")
            info_hash = hashlib.sha1(bencode(info)).hexdigest()
            pieces_hash = hashlib.sha1(pieces).hexdigest()
            local_tor = TorInfo(info_hash=info_hash, pieces_hash=pieces_hash)
            local_tor.info = info
            # 从种子中获取 announce, qb可能存在获取不到的情况，会存在于fastresume文件中
            if "announce" in torrent:
                local_tor.torrent_announce = torrent["announce"]
            return local_tor, None
        except Exception as err:
            return None, str(err)

    def get_name_id_tag(self):
        """生成按站点和种子编号隔离的去重标识。"""
        return f"{self.site_name}:{self.torrent_id}"

    def get_name_pieces_tag(self):
        """生成按站点和分片指纹隔离的匹配标识。"""
        return f"{self.site_name}:{self.pieces_hash}"


class CrossSeedHelper(object):
    """读取本地种子并按站点协议查询辅种目标。"""

    @staticmethod
    def get_local_torrent_info(torrent_path: Path) -> Optional[TorInfo]:
        """读取 MoviePilot 可访问的本地种子文件。"""
        try:
            info, _ = TorInfo.from_data(torrent_path.read_bytes())
            return info
        except OSError:
            return None

    @staticmethod
    def get_target_torrent(
            site: CSSiteConfig,
            pieces_hash_set: List[str],
            stop_event: Event,
    ) -> Tuple[Optional[List[TorInfo]], Optional[str]]:
        """查询同一批指纹，失败时等待并重试，保留站点配置的最小间隔。"""
        query_gap = site.query_gap
        retry_gap = max(query_gap, BATCH_QUERY_RETRY_GAP)
        for attempt in range(BATCH_QUERY_RETRIES + 1):
            if stop_event.is_set():
                return [], None
            torrents, error = CrossSeedHelper._query_torrent_batch(site, pieces_hash_set)
            if error and attempt < BATCH_QUERY_RETRIES:
                logger.warning(
                    f"{error}，{retry_gap} 秒后重试本批查询，重试次数 {attempt + 1}/{BATCH_QUERY_RETRIES}"
                )
                if stop_event.wait(retry_gap):
                    return [], None
                continue
            if error:
                error = f"{error}，已重试 {BATCH_QUERY_RETRIES} 次，跳过本批"
            stop_event.wait(query_gap)
            return torrents, error

    @staticmethod
    def _query_torrent_batch(
            site: CSSiteConfig,
            pieces_hash_set: List[str],
    ) -> Tuple[Optional[List[TorInfo]], Optional[str]]:
        """发送一次站点指纹查询并解析响应。"""
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": "CrossSeedHelper",
            "Authorization": f"Bearer {site.passkey}",
        }
        data = {"pieces_hash": pieces_hash_set, "return_download_url": True}
        remote_torrent_infos = []
        try:
            response = requests.post(
                PORCELAIN_QUERY_URL,
                headers=headers,
                json=data,
                timeout=10,
                proxies=settings.PROXY if site.proxy else None,
            )
            response.raise_for_status()
            rsp_body = response.json()
            if not isinstance(rsp_body, dict) or rsp_body.get("ret") != 0:
                return None, f"站点{site.name}辅种接口返回异常"
            matches = rsp_body.get("data")
            if isinstance(matches, dict):
                for pieces_hash, match in matches.items():
                    torrent_id = match.get("torrent_id") if isinstance(match, dict) else match
                    if not isinstance(torrent_id, (str, int)) or not re.fullmatch(r"[0-9]+", str(torrent_id)):
                        continue
                    if pieces_hash not in pieces_hash_set:
                        continue
                    url = match.get("download_url") if isinstance(match, dict) else None
                    remote_torrent_infos.append(
                        TorInfo.remote(site.name, pieces_hash, str(torrent_id), CrossSeedHelper._signed_download_url(url))
                    )
        except requests.exceptions.HTTPError as error:
            if error.response is not None:
                return None, f"站点{site.name}请求失败（HTTP {error.response.status_code}）"
            return None, f"站点{site.name}请求失败"
        except (requests.exceptions.RequestException, ValueError, KeyError, TypeError, AttributeError):
            return None, f"站点{site.name}请求失败"
        return remote_torrent_infos, None

    @staticmethod
    def _signed_download_url(url: Any) -> Optional[str]:
        """仅使用瓷器官方域名签发的 HTTPS 下载地址。"""
        if not isinstance(url, str):
            return None
        try:
            parsed = urlsplit(url)
            host = parsed.hostname or ""
            if (parsed.scheme == "https" and not parsed.username and not parsed.password
                    and (host == PORCELAIN_DOMAIN or host.endswith(f".{PORCELAIN_DOMAIN}"))):
                return url
        except ValueError:
            return None
        return None


class HDChinaPiecesHashSeed(_PluginBase):
    """按种子内容指纹查询站点并添加可校验的辅种任务。"""

    # 插件名称
    plugin_name = "瓷器辅种"
    # 插件描述
    plugin_desc = "调用pieces-hash 辅种api自动辅种，支持延时取种,成功失败缓存,失败重试"
    # 插件图标
    plugin_icon = "hdchina.jpg"
    # 插件版本
    plugin_version = "1.0.0"
    # 插件作者
    plugin_author = "zyt0339"
    # 作者主页
    author_url = "https://github.com/zyt0339/MoviePilot-Plugins/"
    # 插件配置项ID前缀
    plugin_config_prefix = "hdchina_pieces_hash_seed_"
    # 加载顺序
    plugin_order = 17
    # 可使用的用户级别
    auth_level = 2

    # 私有属性
    cross_helper = CrossSeedHelper
    # 开关
    _enabled = False
    _onlyonce = False
    _token = None
    _query_gap = DEFAULT_QUERY_GAP_SECONDS
    _downloaders = []
    _torrentpath = ''
    _skip_qb_verify = False
    _auto_start_skipped = False
    _notify = False
    _nolabels = None
    _nopaths = None
    # 辅种缓存，出错的种子不再重复辅种，可清除
    _error_caches = []
    # 辅种缓存，辅种成功的种子，可清除
    _success_caches = []
    # 辅种缓存，出错的种子不再重复辅种，且无法清除。种子被删除404等情况
    _permanent_error_caches = []
    # 辅种缓存最大保存条数，避免长期运行时配置缓存无限增长
    _seed_cache_max_items = 10000
    _site_cs_infos = []
    # 辅种计数
    total = 0
    realtotal = 0
    success = 0
    exist = 0
    fail = 0
    cached = 0

    def __init__(self):
        """为每个实例隔离停止信号和待校验任务。"""
        super().__init__()
        hour, minute = divmod(randrange(24 * 60), 60)
        self._default_cron = f"{minute} {hour} * * *"
        self._cron = self._default_cron
        self._event = Event()
        self._stop_reason = ""
        self._round_progress = ""
        self._run_lock = RLock()
        self._recheck_torrents: dict[str, set[str]] = {}
        self._torrentpaths: dict[str, str] = {}

    def init_plugin(self, config: dict = None):
        """重置运行状态，读取配置并启动选定下载器的辅种服务。"""
        config = config or {}
        run_once = bool(config.get("onlyonce"))
        if run_once:
            logger.info("已收到立即运行一次请求，正在检查是否有旧任务需要停止")
        self.stop_service(reason="插件重新初始化（配置保存或变更）")
        self._enabled = bool(config.get("enabled"))
        self._cron = (config.get("cron") or "").strip() or self._default_cron
        self._onlyonce = run_once
        query_gap = str(config.get("query_gap", "")).strip()
        self._query_gap = int(query_gap) if re.fullmatch(r"[1-9][0-9]{0,8}", query_gap) else DEFAULT_QUERY_GAP_SECONDS
        self._skip_qb_verify = config.get("skip_qb_verify") is True
        self._auto_start_skipped = config.get("auto_start_skipped") is True
        self._error_caches = []
        self._success_caches = []
        self._permanent_error_caches = []
        self._torrentpaths = {}
        self._site_cs_infos = []

        # 读取配置
        if config:
            self._token = self._read_passkey(config.get("token") or "")

            self._downloaders = config.get("downloaders") or []
            self._torrentpath = config.get("torrentpath") or ""
            self._torrentpaths = dict(zip(
                self._downloaders, (path.strip() for path in self._torrentpath.split(","))
            ))
            self._notify = config.get("notify")
            self._nolabels = config.get("nolabels")
            self._nopaths = config.get("nopaths")
            clear_all = config.get("clear_all_caches") is True or config.get("clearcache") is True
            clear_failures = clear_all or config.get("clear_failure_caches") is True
            self._permanent_error_caches = (
                [] if clear_failures else list(config.get("permanent_error_caches") or [])
            )
            self._error_caches = [] if clear_failures else list(config.get("error_caches") or [])
            self._success_caches = [] if clear_all else list(config.get("success_caches") or [])
            self.__trim_seed_cache(self._permanent_error_caches)
            self.__trim_seed_cache(self._error_caches)
            self.__trim_seed_cache(self._success_caches)

            sites = self._supported_sites()
            if sites and self._token:
                site = next((site for site in sites if site.name.strip() == PORCELAIN_SITE_NAME), sites[0])
                site.passkey = self._token
                site.query_gap = self._query_gap
                self._site_cs_infos.append(site)
            elif self._enabled or self._onlyonce:
                logger.warning("未找到启用的瓷器站点或未配置 Passkey，跳过辅种")

        self._recheck_torrents = {}
        self._stop_reason = ""
        self._event.clear()
        if self._onlyonce:
            if add_plugin_once_job(
                    self.__class__.__name__, "auto_seed_once", self.auto_seed,
                    "辅种任务", delay_seconds=3):
                self._onlyonce = False
            else:
                logger.error("立即运行一次未能注册：MoviePilot 调度器未接受任务")
        if config:
            self.__update_config()

    @staticmethod
    def _read_passkey(value: str) -> str:
        """读取单个 Passkey，并将旧站点配置迁移成纯值。"""
        value = value.strip()
        if re.fullmatch(r"[^\s:：]+", value):
            return value
        for line in value.splitlines():
            line = line.strip().replace("：", ":")
            fields = [part.strip() for part in line.split(":")] if ":" in line else line.split()
            if len(fields) in (2, 3) and fields[0].casefold() in PORCELAIN_SITE_ALIASES:
                return fields[1]
        return ""

    def _supported_sites(self) -> list[CSSiteConfig]:
        """收集已启用的瓷器站点及其别名。"""
        candidates = [
            CSSiteConfig(name=site.name, url=site.url, id=site.id, cookie=site.cookie,
                         ua=site.ua, proxy=bool(site.proxy))
            for site in SiteOper().list_order_by_pri() if site.is_active
        ]
        candidates.extend(
            CSSiteConfig(name=site.get("name"), url=site.get("url"), id=site.get("id"),
                         cookie=site.get("cookie"), ua=site.get("ua"), proxy=site.get("proxy"))
            for site in self.__custom_sites()
        )
        return list({site.id: site for site in candidates if site.id is not None and site.is_supported}.values())

    @property
    def service_infos(self) -> Optional[Dict[str, ServiceInfo]]:
        """
        服务信息
        """
        if not self._downloaders:
            logger.warning("尚未配置下载器，请检查配置")
            return None

        services = DownloaderHelper().get_services(name_filters=self._downloaders)
        if not services:
            logger.warning("获取下载器实例失败，请检查配置")
            return None

        active_services = {}
        for service_name, service_info in services.items():
            if service_info.type not in ("qbittorrent", "transmission"):
                continue
            if service_info.instance.is_inactive():
                logger.warning(f"下载器 {service_name} 未连接，请检查配置")
            else:
                active_services[service_name] = service_info

        if not active_services:
            logger.warning("没有已连接的下载器，请检查配置")
            return None

        return active_services

    def get_state(self) -> bool:
        """返回插件启用状态。"""
        return bool(self._enabled and self._site_cs_infos and self._downloaders)

    @staticmethod
    def get_command() -> List[Dict[str, Any]]:
        """返回插件注册的命令。"""
        return []

    def get_api(self) -> List[Dict[str, Any]]:
        """返回插件注册的 API。"""
        return []

    def get_service(self) -> List[Dict[str, Any]]:
        """
        注册插件公共服务
        [{
            "id": "服务ID",
            "name": "服务名称",
            "trigger": "触发器：cron/interval/date/CronTrigger.from_crontab()",
            "func": self.xxx,
            "kwargs": {} # 定时器参数
        }]
        """
        if self.get_state():
            return [{
                "id": self.__class__.__name__,
                "name": self.plugin_name,
                "trigger": CronTrigger.from_crontab(self._cron),
                "func": self.auto_seed,
                "kwargs": {},
            }]
        elif self._enabled:
            logger.warning("瓷器辅种插件参数不全，定时任务未正常启动")
        return []

    def get_form(self) -> Tuple[List[dict], Dict[str, Any]]:
        """
        拼装插件配置页面，需要返回两块数据：1、页面配置；2、数据结构
        """
        return [
            {
                'component': 'VForm',
                'content': [
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'sm': 6, 'md': 3},
                                'content': [field]
                            }
                            for field in (
                                {'component': 'VSwitch', 'props': {'model': 'enabled', 'label': '启用插件'}},
                                {'component': 'VSwitch', 'props': {'model': 'notify', 'label': '发送通知'}},
                                {
                                    'component': 'VTextField',
                                    'props': {
                                        'model': 'query_gap', 'label': '站点查询间隔',
                                        'type': 'number', 'min': 1, 'step': 1, 'suffix': '秒'
                                    }
                                },
                                {'component': 'VSwitch', 'props': {'model': 'onlyonce', 'label': '立即运行一次'}},
                            )
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'token',
                                            'label': 'Passkey(控制面板-密钥)',
                                            'placeholder': '仅填写 Passkey'
                                        }
                                    }
                                ]
                            },

                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VSelect',
                                        'props': {
                                            'chips': True,
                                            'multiple': True,
                                            'model': 'downloaders',
                                            'label': '辅种下载器',
                                            'items': [{"title": config.name, "value": config.name}
                                                      for config in DownloaderHelper().get_configs().values()
                                                      if config.type in ("qbittorrent", "transmission")]
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 6
                                },
                                'content': [
                                    {
                                        'component': 'VCronField',
                                        'props': {
                                            'model': 'cron',
                                            'label': '执行周期',
                                            'placeholder': self._default_cron
                                        }
                                    }
                                ]
                            },

                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                    'md': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'torrentpath',
                                            'label': '种子文件目录',
                                            'placeholder': '按下载器顺序填写 MoviePilot 可读的目录，用逗号分隔'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextField',
                                        'props': {
                                            'model': 'nolabels',
                                            'label': '不辅种标签',
                                            'placeholder': '使用,分隔多个标签'
                                        }
                                    }
                                ]
                            },
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12
                                },
                                'content': [
                                    {
                                        'component': 'VTextarea',
                                        'props': {
                                            'model': 'nopaths',
                                            'label': '不辅种数据文件目录',
                                            'rows': 3,
                                            'placeholder': '每一行一个目录'
                                        }
                                    }
                                ]
                            }
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {'cols': 12, 'sm': 6, 'md': width},
                                'content': [{
                                    'component': 'VSwitch',
                                    'props': {
                                        'model': model, 'label': label, 'hide-details': True,
                                        **({'disabled': disabled} if disabled else {})
                                    }
                                }]
                            }
                            for model, label, width, disabled in (
                                ('skip_qb_verify', 'qBittorrent 跳过校验', 3, None),
                                ('auto_start_skipped', '跳过校验后自动开始', 3, None),
                                ('clear_all_caches', '清理所有缓存', 3, '{{ clear_failure_caches }}'),
                                ('clear_failure_caches', '清理失败缓存', 3, '{{ clear_all_caches }}'),
                            )
                        ]
                    },
                    {
                        'component': 'VRow',
                        'content': [
                            {
                                'component': 'VCol',
                                'props': {
                                    'cols': 12,
                                },
                                'content': [
                                    {
                                        'component': 'VAlert',
                                        'props': {
                                            'type': 'info',
                                            'variant': 'tonal',
                                            'text': '只支持瓷器（HDChina / hdwing）。仅填写 Passkey，'
                                                    f'站点查询间隔默认 {DEFAULT_QUERY_GAP_SECONDS} 秒减少频控。'
                                                    '首次配置会随机生成一个每日执行时间，保存后按保存的执行周期运行。'
                                        }
                                    }
                                ]
                            }
                        ]
                    }
                ]
            }
        ], {
            "enabled": False,
            "onlyonce": False,
            "notify": False,
            "clear_all_caches": False,
            "clear_failure_caches": False,
            "cron": self._default_cron,
            "token": "",
            "query_gap": DEFAULT_QUERY_GAP_SECONDS,
            "downloaders": [],
            "torrentpath": "",
            "skip_qb_verify": False,
            "auto_start_skipped": False,
            "nopaths": "",
            "nolabels": ""
        }

    def get_page(self) -> List[dict]:
        """返回插件详情；当前无独立详情页。"""
        pass

    def __update_config(self):
        """持久化当前插件选项与辅种缓存。"""
        self.update_config({
            "enabled": self._enabled,
            "onlyonce": self._onlyonce,
            "clear_all_caches": False,
            "clear_failure_caches": False,
            "cron": self._cron,
            "token": self._token,
            "query_gap": self._query_gap,
            "downloaders": self._downloaders,
            "torrentpath": self._torrentpath,
            "skip_qb_verify": self._skip_qb_verify,
            "auto_start_skipped": self._auto_start_skipped,
            "notify": self._notify,
            "nolabels": self._nolabels,
            "nopaths": self._nopaths,
            "success_caches": self._success_caches,
            "error_caches": self._error_caches,
            "permanent_error_caches": self._permanent_error_caches
        })

    def __trim_seed_cache(self, cache: list):
        """
        去重并限制辅种缓存大小，避免长期任务把配置缓存无限撑大。
        """
        if not cache:
            return
        unique_cache = []
        seen = set()
        for item in reversed(cache):
            if not item or item in seen:
                continue
            seen.add(item)
            unique_cache.append(item)
        unique_cache.reverse()
        cache[:] = unique_cache[-self._seed_cache_max_items:]

    def __append_seed_cache(self, cache: list, value: str):
        """
        写入辅种缓存并保持上限，重复值只保留一份。
        """
        if not value:
            return
        if value not in cache:
            cache.append(value)
        self.__trim_seed_cache(cache)

    def auto_seed(self):
        """串行执行一轮辅种，并安排余下任务的校验检查。"""
        if self._event.is_set():
            logger.info("辅种任务未启动：插件已收到停止信号")
            return
        if not self._run_lock.acquire(blocking=False):
            logger.info("本次辅种未启动：已有辅种或校验任务正在运行")
            return
        try:
            self._round_progress = "准备扫描下载器"
            self.total = self.realtotal = self.success = self.exist = self.fail = self.cached = 0
            completed = self._scan_downloaders()
            if self._event.is_set():
                logger.info(
                    f"辅种任务提前停止，原因：{self._stop_reason}，进度：{self._round_progress}，"
                    f"已尝试辅种 {self.realtotal} 个，成功添加 {self.success} 个，"
                    f"已存在 {self.exist} 个，失败 {self.fail} 个"
                )
            elif completed:
                logger.info("辅种任务执行完成")
        finally:
            try:
                self.check_recheck()
            finally:
                self._run_lock.release()

    def _scan_downloaders(self) -> bool:
        """扫描所选下载器，返回本轮是否已完成。"""
        if not self._site_cs_infos:
            logger.warning("辅种任务未启动：未找到启用的瓷器站点或未配置 Passkey")
            return False
        services = self.service_infos
        if not services:
            return False

        logger.info("开始辅种任务 ...")

        # 扫描下载器辅种
        for index, service in enumerate(services.values(), start=1):
            if self._event.is_set():
                break
            self._round_progress = f"扫描下载器 {index}/{len(services)}，获取已完成任务"
            downloader = service.name
            if not self._torrentpaths.get(downloader):
                logger.warning(f"下载器 {downloader} 未配置种子文件目录，跳过本轮扫描")
                continue
            downloader_obj = service.instance
            logger.info(f"开始扫描下载器 {downloader} ...")
            # 获取下载器中已完成的种子
            torrents = downloader_obj.get_completed_torrents()
            if torrents:
                logger.info(f"下载器 {downloader} 已完成种子数：{len(torrents)}")
            else:
                logger.info(f"下载器 {downloader} 没有已完成种子")
                continue
            hash_strs = []
            skipped_labels: dict[str, int] = {}
            for position, torrent in enumerate(torrents, start=1):
                if self._event.is_set():
                    break
                self._round_progress = (
                    f"扫描下载器 {index}/{len(services)}，源种子 {position}/{len(torrents)}"
                )
                # 获取种子hash
                hash_str = self.__get_hash(torrent, service.type)
                if hash_str in self._error_caches or hash_str in self._permanent_error_caches:
                    logger.info(f"种子 {hash_str} 辅种失败且已缓存，跳过 ...")
                    continue
                save_path = self.__get_save_path(torrent, service.type)
                if not save_path:
                    continue

                if self._nopaths and save_path:
                    # 过滤不需要转移的路径
                    nopath_skip = False
                    for nopath in self._nopaths.split('\n'):
                        if os.path.normpath(save_path).startswith(os.path.normpath(nopath)):
                            logger.info(f"种子 {hash_str} 命中保存路径排除规则，跳过")
                            nopath_skip = True
                            break
                    if nopath_skip:
                        continue

                # 获取种子标签
                torrent_labels = self.__get_label(torrent, service.type)
                if torrent_labels and self._nolabels:
                    is_skip = False
                    for label in self._nolabels.split(','):
                        if label in torrent_labels:
                            skipped_labels[label] = skipped_labels.get(label, 0) + 1
                            logger.debug(f"种子 {hash_str} 含有不辅种标签 {label}，跳过")
                            is_skip = True
                            break
                    if is_skip:
                        continue
                torrent_info = self._read_source_torrent(service, hash_str)
                if torrent_info is None:
                    continue

                # 用站点+pieces_hash记录该站点是否已经在该下载器中,需要从tracker补充站点名字
                tracker_urls = set()
                try:
                    if service.type == "qbittorrent":
                        for i in torrent.trackers:
                            if (i.get("url") or "").startswith(("http://", "https://")):
                                tracker_urls.add(i.get("url"))
                    elif service.type == "transmission":
                        if torrent_info and torrent_info.torrent_announce:
                            if torrent_info.torrent_announce.startswith(("http://", "https://")):
                                tracker_urls.add(torrent_info.torrent_announce)
                except Exception:
                    logger.warning("读取源种子的 Tracker 失败")
                # 根据tracker补充站点信息
                for tracker in tracker_urls:
                    # 优先通过passkey获取站点名
                    for site_config in self._site_cs_infos:
                        if site_config.passkey in tracker:
                            torrent_info.site_name = site_config.name
                            break
                    if not torrent_info.site_name:
                        # 尝试通过域名获取站点信息
                        tracker_domain = StringUtils.get_url_domain(tracker)
                        site_info = SitesHelper().get_indexer(tracker_domain)
                        if site_info:
                            torrent_info.site_name = site_info.get("name")

                hash_strs.append({
                    "hash": hash_str,
                    "save_path": save_path,
                    "torrent_info": torrent_info,
                    "source_torrent": torrent
                })
            if skipped_labels:
                logger.info("；".join(
                    f"共 {count} 个种子含有不辅种标签[{label}]，跳过"
                    for label, count in skipped_labels.items()
                ))
            if self._event.is_set():
                break
            if hash_strs:
                self.__seed_torrents(hash_strs=hash_strs, service=service)
            else:
                logger.info("没有需要辅种的种子")
        # 保存缓存
        self.__update_config()
        if self._event.is_set():
            return False
        # 发送消息
        if self._notify:
            if self.success or self.fail:
                self.post_message(
                    mtype=MessageType.SiteMessage,
                    title="【瓷器辅种任务完成】",
                    text=f"服务器返回可辅种总数：{self.total}\n"
                         f"实际可辅种数：{self.realtotal}\n"
                         f"已存在：{self.exist}\n"
                         f"成功：{self.success}\n"
                         f"失败：{self.fail}\n"
                         f"{self.cached} 条失败记录已加入缓存"
                )
        return True

    def _read_source_torrent(self, service: ServiceInfo, torrent_hash: str) -> Optional[TorInfo]:
        """从下载器对应的目录读取源种子的元数据。"""
        if not torrent_hash or re.fullmatch(r"[0-9a-fA-F]{40}", torrent_hash) is None:
            return None
        directory = self._torrentpaths.get(service.name)
        if directory:
            info = self.cross_helper.get_local_torrent_info(Path(directory) / f"{torrent_hash}.torrent")
            if info and info.info_hash == torrent_hash.lower():
                return info
        logger.warning("无法读取源种子元数据，请检查种子目录和读取权限")
        return None

    def check_recheck(self):
        """轮询待校验任务，尚未完成时交给宿主调度器重试。"""
        with self._run_lock:
            if self._event.is_set() or not any(self._recheck_torrents.values()):
                return
            try:
                for service in (self.service_infos or {}).values():
                    if self._event.is_set():
                        break
                    self.check_recheck_service(service)
            finally:
                if not self._event.is_set() and any(self._recheck_torrents.values()):
                    if not add_plugin_once_job(
                            self.__class__.__name__, "check_recheck", self.check_recheck,
                            "待校验任务", delay_seconds=180):
                        logger.warning("未能调度辅种校验检查，待校验任务保持暂停")

    def check_recheck_service(self, service: ServiceInfo):
        """
        按下载器的启动条件检查待校验队列
        """
        # 需要检查的种子
        downloader = service.name
        downloader_obj = service.instance
        pending = self._recheck_torrents.get(downloader)
        if not pending:
            return
        logger.info(f"开始检查下载器 {downloader} 的校验任务 ...")
        # 只处理本轮查询的任务，保留查询期间新加入的种子。
        queried = pending.copy()
        if service.type == "transmission":
            try:
                # 只给本次查询指定字段，避免改动下载器的共享查询配置。
                torrents = downloader_obj.trc.get_torrents(
                    ids=list(queried),
                    arguments=["id", "hashString", "status", "totalSize", "fileStats", "desiredAvailable"],
                )
                error = False
            except Exception as exc:
                logger.warning(f"Transmission 校验查询失败：{type(exc).__name__}")
                torrents, error = None, True
        else:
            torrents, error = downloader_obj.get_torrents(ids=list(queried))
        if error or torrents is None:
            logger.info(f"下载器 {downloader} 查询校验任务失败，将在下次继续查询 ...")
            return
        found = set()
        finished_verifying = set()
        can_seeding_torrents = []
        for torrent in torrents:
            hash_str = self.__get_hash(torrent=torrent, dl_type=service.type)
            if hash_str not in queried:
                continue
            found.add(hash_str)
            if self.__can_seeding(torrent=torrent, dl_type=service.type):
                can_seeding_torrents.append(hash_str)
            elif service.type == "transmission" and not (
                    torrent.status.checking or torrent.status.check_pending):
                finished_verifying.add(hash_str)
        missing = queried - found
        if missing:
            pending.difference_update(missing)
            logger.info(f"下载器 {downloader} 中有 {len(missing)} 个待校验任务已不存在，移出轮询队列")
        if can_seeding_torrents and not self._event.is_set():
            condition = "已停止且分片可用率为 100%" if service.type == "transmission" else "校验完成且文件完整"
            logger.info(f"共 {len(can_seeding_torrents)} 个待校验任务{condition}，开始任务 ...")
            if downloader_obj.start_torrents(ids=can_seeding_torrents) is False:
                logger.warning(f"下载器 {downloader} 启动辅种失败，将在下次重试")
            else:
                pending.difference_update(can_seeding_torrents)
        if finished_verifying:
            pending.difference_update(finished_verifying)
            logger.info(
                f"下载器 {downloader} 有 {len(finished_verifying)} 个任务未达到启动条件且不在校验队列中，"
                "移出轮询队列"
            )

    def __seed_torrents(self, hash_strs: list, service: ServiceInfo):
        """
        执行所有种子的辅种
        """
        if not hash_strs:
            return
        logger.info(f"下载器 {service.name} 开始查询辅种，种子总数量：{len(hash_strs)} ...")

        # 按分片指纹记录源任务与保存路径。
        sources = {}
        pieces_hash_set = set()
        site_pieces_hash_set = set()
        for item in hash_strs:
            tor_info: TorInfo = item.get("torrent_info")
            sources[tor_info.pieces_hash] = item
            pieces_hash_set.add(tor_info.pieces_hash)
            if tor_info.site_name:
                site_pieces_hash_set.add(tor_info.get_name_pieces_tag())

        logger.info(f"去重后，总共需要辅种查询的种子数：{len(pieces_hash_set)}")
        pieces_hashes = list(pieces_hash_set)

        # 分站点逐个批次辅种
        # 逐个站点查询可辅种数据
        chunk_size = 100
        for site_config in self._site_cs_infos:
            # 检查站点是否已经停用
            db_site = SiteOper().get(site_config.id)
            if db_site and not db_site.is_active:
                logger.info(f"站点{site_config.name}已停用，跳过辅种")
                continue
            remote_tors: List[TorInfo] = []
            total_size = len(pieces_hashes)
            for i in range(0, total_size, chunk_size):
                if self._event.is_set():
                    return
                # 切片操作
                chunk = pieces_hashes[i:i + chunk_size]
                self._round_progress = f"查询站点 {site_config.name}，指纹 {i + 1}–{i + len(chunk)}/{total_size}"
                # 处理分组
                chunk_tors, err_msg = self.cross_helper.get_target_torrent(site_config, chunk, self._event)
                if self._event.is_set():
                    return
                if err_msg:
                    logger.info(
                        f"查询站点{site_config.name}可辅种的信息出错 {err_msg},进度={i + 1}/{total_size}"
                    )
                else:
                    logger.info(
                        f"站点{site_config.name}本批次的可辅种/查询数={len(chunk_tors)}/{len(chunk)},进度={i + 1}/{total_size}"
                    )
                    remote_tors = remote_tors + chunk_tors

            logger.info(f"站点{site_config.name}返回可以辅种的种子总数为{len(remote_tors)}")

            # 去除已经下载过的种子
            local_cnt = 0
            not_local_tors = []
            for tor_info in remote_tors:
                if (
                        tor_info
                        and tor_info.site_name
                        and tor_info.pieces_hash
                        and tor_info.get_name_pieces_tag() in site_pieces_hash_set
                ):
                    local_cnt = local_cnt + 1
                else:
                    not_local_tors.append(tor_info)
            logger.info(f"站点{site_config.name}正在做种或已经辅种过的种子数为{local_cnt}")

            for position, tor_info in enumerate(not_local_tors, start=1):
                if self._event.is_set():
                    return
                self._round_progress = f"处理站点 {site_config.name}，候选 {position}/{len(not_local_tors)}"
                if not tor_info:
                    continue
                if not tor_info.torrent_id or not tor_info.pieces_hash:
                    continue
                if tor_info.get_name_id_tag() in self._success_caches:
                    logger.info(f"{tor_info.get_name_id_tag()} 辅种成功且已缓存，跳过...")
                    continue
                if tor_info.get_name_id_tag() in self._error_caches or tor_info.get_name_id_tag() in self._permanent_error_caches:
                    logger.info(f"种子 {tor_info.get_name_id_tag()} 辅种失败且已缓存，跳过 ...")
                    continue
                # 添加任务
                source = sources.get(tor_info.pieces_hash)
                if source and source["save_path"]:
                    while not self._event.is_set():
                        logger.info(
                            f"{site_config.name}，开始从候选取种 "
                            f"{position}/{len(not_local_tors)} {tor_info.get_name_id_tag()}"
                        )
                        result = self.__download_torrent(
                            tor=tor_info, site_config=site_config, service=service, source=source
                        )
                        if result is not None:
                            break
                        self._round_progress += "，等待取种冷却"
                        if self._event.wait(TORRENT_DOWNLOAD_COOLDOWN):
                            return
                        self._round_progress = (
                            f"处理站点 {site_config.name}，候选 {position}/{len(not_local_tors)}"
                        )

        if not self._event.is_set():
            logger.info(f"下载器 {service.name} 辅种完成")

    @staticmethod
    def __download(service: ServiceInfo, content: Union[str, bytes],
                   save_path: str, skip_verify: bool, site_name: str) -> tuple[Optional[str], bool]:
        """
        添加下载任务
        """
        if service.type == "qbittorrent":
            # 生成随机Tag
            tag = StringUtils.generate_random_str(10)

            ok, _ = service.instance.add_torrent(
                content=content, download_dir=save_path, is_paused=True,
                tag=["已整理", "辅种", tag], ignore_category_check=False,
                **(
                    {"is_skip_checking": True, "content_layout": "Original", "use_download_path": False}
                    if skip_verify else {}
                ),
            )
            if not ok:
                return None, False
            return service.instance.get_torrent_id_by_tag(tags=tag), False
        if service.type == "transmission":
            torrent, duplicate = service.instance.add_torrent_with_status(
                content=content, download_dir=save_path, is_paused=True,
                labels=list(dict.fromkeys(["辅种", site_name])),
            )
            return torrent.hashString if torrent else None, duplicate

        return None, False

    @staticmethod
    def _matches_qb_source(source: dict, target: TorInfo) -> bool:
        """确认源任务已完成且客户端文件路径与目标元数据布局一致。"""
        source_info = source["torrent_info"].info
        target_info = target.info
        keys = ("name", "name.utf-8", "piece length", "files", "length")
        if any(source_info.get(key) != target_info.get(key) for key in keys):
            return False

        try:
            root = target_info.get("name.utf-8") or target_info["name"]
            entries = target_info.get("files")
            expected = (
                sorted(("/".join([root, *(entry.get("path.utf-8") or entry["path"])]),
                        entry["length"]) for entry in entries)
                if entries is not None else [(root, target_info["length"])]
            )
            torrent = source["source_torrent"]
            if torrent.get("save_path") != source["save_path"] or torrent.get("progress") != 1:
                return False
            files = torrent.files
            actual = sorted((item["name"], item["size"]) for item in files if item["progress"] == 1)
            return actual == expected and len(files) == len(expected)
        except Exception:
            return False

    def __download_torrent(
            self,
            tor: TorInfo,
            site_config: CSSiteConfig,
            service: ServiceInfo,
            source: dict,
    ) -> Optional[bool]:
        """处理一个候选，返回 None 时由本轮任务冷却后重试。"""
        self.total += 1
        self.realtotal += 1

        errors: list[str] = []
        content, _, _ = DownloadChain().download_torrent(
            DownloadCandidate(
                site=site_config.id, site_name=site_config.name,
                site_cookie=None if tor.download_url else site_config.cookie, site_ua=site_config.ua,
                site_proxy=bool(site_config.proxy),
                enclosure=tor.download_url or site_config.get_torrent_url(tor.torrent_id),
                title=tor.get_name_id_tag(),
            ),
            on_failure=errors.append, retry=False, notify=False,
        )

        if self._event.is_set():
            return False
        tmp_tor_info = None
        if isinstance(content, bytes) and content and "你没有该权限".encode("utf-8") not in content:
            tmp_tor_info, _ = TorInfo.from_data(content)
        if tmp_tor_info is None:
            self.fail += 1
            if any("触发站点流控" in error or "站点限流" in error for error in errors):
                logger.error(f"下载种子文件失败：{tor.get_name_id_tag()}，触发站点流控，延迟30分钟后继续当前任务...")
            else:
                logger.error(
                    "下载种子文件失败：异常未知，可手动在站点下载种子查看提示。"
                    "暂且按触发站点频控处理，延迟30分钟后继续当前任务..."
                )
            return None

        candidate = tor.get_name_id_tag()
        downloader_obj = service.instance
        if tmp_tor_info.pieces_hash != tor.pieces_hash:
            self.fail += 1
            self.cached += 1
            self.__append_seed_cache(self._error_caches, candidate)
            logger.error(f"取种校验失败：{candidate}，原因：种子分片指纹不匹配")
            return False
        tors, query_error = downloader_obj.get_torrents(ids=[tmp_tor_info.info_hash])
        if self._event.is_set():
            return False
        if query_error:
            reason = (
                "下载器未连接" if downloader_obj.is_inactive()
                else "宿主查询接口返回失败，RPC 错误详情见同一时间的下载器日志"
            )
            logger.error(f"查询下载器任务失败：{candidate}，下载器 {service.name}，原因：{reason}，跳过添加")
            return False
        if tors:
            self.exist += 1
            self.__append_seed_cache(self._success_caches, candidate)
            logger.info(f"{candidate} 取种成功，下载器 {service.name} 已存在，跳过并记录到缓存...")
            return True

        skip_verify = (
            service.type == "qbittorrent" and self._skip_qb_verify
            and self._matches_qb_source(source, tmp_tor_info)
        )
        download_id, duplicate = self.__download(
            service, content, source["save_path"], skip_verify, site_config.name
        )
        if duplicate:
            self.exist += 1
            self.__append_seed_cache(self._success_caches, candidate)
            logger.info(f"{candidate} 取种成功，下载器 {service.name} 已存在，跳过并记录到缓存...")
            return True
        if not download_id:
            self.fail += 1
            self.cached += 1
            self.__append_seed_cache(self._error_caches, candidate)
            logger.error(
                f"添加辅种任务失败：{candidate}，下载器 {service.name} 未返回新任务标识，"
                "详情见同一时间的下载器日志"
            )
            return False

        self.success += 1
        logger.info(f"{candidate} 取种成功，已添加到下载器 {service.name}")
        if not self._event.is_set():
            self._finish_added_torrent(service, download_id, skip_verify)
        self.__append_seed_cache(self._success_caches, candidate)
        return True

    def _finish_added_torrent(self, service: ServiceInfo, download_id: str, skip_verify: bool):
        """按校验策略处理本次新增的暂停任务。"""
        if skip_verify and not self._auto_start_skipped:
            logger.info("qBittorrent 辅种任务已暂停添加，等待手动开始")
            return
        if service.type == "qbittorrent":
            if skip_verify:
                torrents, error = service.instance.get_torrents(ids=[download_id])
                if not error and any(
                    self.__get_hash(torrent, service.type) == download_id
                    and self.__can_seeding(torrent, service.type) for torrent in torrents or []
                ):
                    self.__add_recheck_torrents(service, download_id)
                    return
                logger.info("qBittorrent 未确认任务完整，回退到校验后自动开始")
            if not service.instance.recheck_torrents(ids=[download_id]):
                logger.warning("无法发起 qBittorrent 校验，辅种任务保持暂停")
                return
        self.__add_recheck_torrents(service, download_id)

    def __add_recheck_torrents(self, service: ServiceInfo, download_id: str):
        """将新任务追加到对应下载器的校验队列。"""
        logger.info(f"添加校验检查任务：{download_id} ...")
        self._recheck_torrents.setdefault(service.name, set()).add(download_id)

    @staticmethod
    def __get_hash(torrent: Any, dl_type: str):
        """
        获取种子hash
        """
        try:
            return torrent.get("hash") if dl_type == "qbittorrent" else torrent.hashString
        except (AttributeError, KeyError, TypeError):
            return ""

    @staticmethod
    def __get_label(torrent: Any, dl_type: str):
        """
        获取种子标签
        """
        try:
            return [str(tag).strip() for tag in torrent.get("tags").split(',')] \
                if dl_type == "qbittorrent" else torrent.labels or []
        except (AttributeError, KeyError, TypeError):
            return []

    @staticmethod
    def __can_seeding(torrent: Any, dl_type: str):
        """
        判断种子是否可以做种并处于暂停状态
        """
        try:
            if dl_type == "qbittorrent":
                return (
                    torrent.get("state") in ("pausedUP", "stoppedUP")
                    and torrent.get("progress") == 1 and torrent.get("amount_left") == 0
                )
            return torrent.status.stopped and torrent.available == 100.0
        except (AttributeError, KeyError, TypeError):
            return False

    @staticmethod
    def __get_save_path(torrent: Any, dl_type: str):
        """
        获取种子保存路径
        """
        try:
            return torrent.get("save_path") if dl_type == "qbittorrent" else torrent.download_dir
        except (AttributeError, KeyError, TypeError):
            return ""

    def stop_service(self, *, reason: str = "MoviePilot 调用插件停止接口"):
        """记录停止来源并取消尚未执行的宿主调度任务。"""
        if not self._event.is_set():
            self._stop_reason = reason
            self._event.set()
        with self._run_lock:
            plugin_id = self.__class__.__name__
            remove_plugin_once_job(plugin_id, "auto_seed_once")
            remove_plugin_once_job(plugin_id, "check_recheck")

    def __custom_sites(self) -> List[Any]:
        """读取已启用的自定义站点，供辅种配置复用。"""
        custom_sites = []
        custom_sites_config = self.get_config("CustomSites")
        if custom_sites_config and custom_sites_config.get("enabled"):
            custom_sites = custom_sites_config.get("sites")
        return custom_sites or []
