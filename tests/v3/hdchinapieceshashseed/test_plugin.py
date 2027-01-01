"""在隔离的宿主和下载器边界验证辅种添加、校验和元数据读取。"""
import ast
import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from unittest.mock import Mock, MagicMock

import pytest


@pytest.fixture
def plugin_module(monkeypatch):
    """用生产模块名加载插件，替换宿主接口以隔离副作用。"""
    path = Path(__file__).resolve().parents[3] / "plugins.v3/hdchinapieceshashseed/__init__.py"
    for node in ast.parse(path.read_text()).body:
        if not isinstance(node, ast.ImportFrom) or not node.module.startswith(("app.", "apscheduler.")):
            continue
        stub = ModuleType(node.module)
        for item in node.names:
            setattr(stub, item.name, Mock())
        monkeypatch.setitem(sys.modules, node.module, stub)

    sys.modules["app.sdk.plugin"]._PluginBase = type("_PluginBase", (), {})
    module_name = "app.plugins.hdchinapieceshashseed"
    spec = importlib.util.spec_from_file_location(module_name, path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)
    return module


def make_seed(module, name="sample.bin", pieces=b"x" * 20, private=1):
    """构造无需读取实际媒体文件的单文件种子。"""
    info = {"length": 3, "name": name, "piece length": 16384, "pieces": pieces, "private": private}
    data = module.bencode({"info": info})
    metadata, error = module.TorInfo.from_data(data)
    assert not error
    return data, metadata


@pytest.mark.parametrize("downloader_type", ["qbittorrent", "transmission"])
def test_reads_configured_directory(plugin_module, tmp_path, downloader_type):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    content, metadata = make_seed(plugin_module)
    (tmp_path / f"{metadata.info_hash}.torrent").write_bytes(content)
    plugin._torrentpaths["tr"] = str(tmp_path)
    service = SimpleNamespace(type=downloader_type, name="tr")

    info = plugin._read_source_torrent(service, metadata.info_hash)

    assert info.pieces_hash == metadata.pieces_hash


@pytest.mark.parametrize(
    ("skip", "auto_start", "matching_files", "expected_skip", "expected_recheck", "expected_start"),
    [
        (False, False, True, False, True, True),
        (True, False, True, True, False, False),
        (True, True, True, True, False, True),
        (True, True, False, False, True, True),
    ],
)
def test_qb_add_and_start_policy(
    plugin_module, skip, auto_start, matching_files, expected_skip, expected_recheck, expected_start
):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin._skip_qb_verify = skip
    plugin._auto_start_skipped = auto_start
    _, source_info = make_seed(plugin_module)
    content, target_info = make_seed(plugin_module, private=0)
    remote = plugin_module.TorInfo.remote("sample", target_info.pieces_hash, "1")
    site = plugin_module.CSSiteConfig(name="sample", url="https://example.invalid/")
    plugin_module.DownloadChain.return_value.download_torrent.return_value = content, "", []
    source_task = MagicMock()
    source_task.get.side_effect = {"save_path": "/sample", "progress": 1}.get
    source_task.files = [{
        "name": "sample.bin" if matching_files else "renamed.bin",
        "size": 3, "progress": 1,
    }]
    source = {"torrent_info": source_info, "save_path": "/sample", "source_torrent": source_task}
    downloader = Mock()
    downloader.add_torrent.return_value = True, [target_info.info_hash]
    downloader.get_torrent_id_by_tag.return_value = target_info.info_hash
    downloader.recheck_torrents.return_value = True
    complete = {"hash": target_info.info_hash, "state": "stoppedUP", "progress": 1, "amount_left": 0}
    downloader.get_torrents.side_effect = [([], False), ([complete], False), ([complete], False)]
    service = SimpleNamespace(type="qbittorrent", name="qb", instance=downloader)

    assert plugin._HDChinaPiecesHashSeed__download_torrent(remote, site, service, source)
    plugin.check_recheck_service(service)

    kwargs = downloader.add_torrent.call_args.kwargs
    assert kwargs["is_paused"] is True
    assert kwargs.get("is_skip_checking", False) is expected_skip
    assert downloader.recheck_torrents.called is expected_recheck
    assert downloader.start_torrents.called is expected_start


def test_qb_skip_unconfirmed_falls_back_to_recheck(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin._auto_start_skipped = True
    downloader = Mock()
    downloader.get_torrents.return_value = [{"hash": "target", "state": "stoppedDL"}], False
    downloader.recheck_torrents.return_value = True
    service = SimpleNamespace(type="qbittorrent", name="qb", instance=downloader)

    plugin._finish_added_torrent(service, "target", skip_verify=True)
    plugin.check_recheck_service(service)

    downloader.recheck_torrents.assert_called_once_with(ids=["target"])
    downloader.start_torrents.assert_not_called()


def test_transmission_waits_for_stopped_and_fully_available(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    downloader = Mock()
    service = SimpleNamespace(type="transmission", name="tr", instance=downloader)
    def task(hash_string, available, *, stopped=False, checking=False, check_pending=False):
        return SimpleNamespace(
            hashString=hash_string, available=available,
            status=SimpleNamespace(stopped=stopped, checking=checking, check_pending=check_pending),
        )

    downloader.trc.get_torrents.return_value = [
        task("incomplete", 99.0, stopped=True),
        task("checking", 100.0, checking=True),
        task("queued", 50.0, check_pending=True),
        task("target", 100.0, stopped=True),
        task("unrelated", 100.0, stopped=True),
    ]
    plugin._recheck_torrents["tr"] = {"incomplete", "checking", "queued", "target"}
    plugin.check_recheck_service(service)

    request = downloader.trc.get_torrents.call_args.kwargs
    assert set(request["ids"]) == {"incomplete", "checking", "queued", "target"}
    assert {"fileStats", "desiredAvailable"} <= set(request["arguments"])
    downloader.recheck_torrents.assert_not_called()
    downloader.start_torrents.assert_called_once_with(ids=["target"])
    assert plugin._recheck_torrents["tr"] == {"checking", "queued"}


def test_downloaded_torrent_must_match_pieces(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin._error_caches = []
    content, _ = make_seed(plugin_module, pieces=b"y" * 20)
    _, source_info = make_seed(plugin_module)
    remote = plugin_module.TorInfo.remote("sample", source_info.pieces_hash, "1")
    site = plugin_module.CSSiteConfig(name="sample", url="https://example.invalid/")
    plugin_module.DownloadChain.return_value.download_torrent.return_value = content, "", []
    downloader = Mock()
    service = SimpleNamespace(type="qbittorrent", name="qb", instance=downloader)

    assert plugin._HDChinaPiecesHashSeed__download_torrent(remote, site, service, {}) is False
    downloader.add_torrent.assert_not_called()


def test_transmission_add_uses_destination_site_label(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    _, source_info = make_seed(plugin_module)
    content, target_info = make_seed(plugin_module, private=0)
    remote = plugin_module.TorInfo.remote("目标站", target_info.pieces_hash, "1")
    site = plugin_module.CSSiteConfig(name="目标站", url="https://example.invalid/")
    plugin_module.DownloadChain.return_value.download_torrent.return_value = content, "", []
    downloader = Mock()
    downloader.get_torrents.return_value = [], False
    downloader.add_torrent_with_status.return_value = SimpleNamespace(hashString=target_info.info_hash), False
    service = SimpleNamespace(type="transmission", name="tr", instance=downloader)
    source = {"torrent_info": source_info, "save_path": "/sample"}

    assert plugin._HDChinaPiecesHashSeed__download_torrent(remote, site, service, source)

    downloader.add_torrent_with_status.assert_called_once_with(
        content=content, download_dir="/sample", is_paused=True, labels=["辅种", "目标站"]
    )


def test_switches_share_last_switch_row(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin.get_config = Mock(return_value={})
    plugin_module.SiteOper.return_value.list_order_by_pri.return_value = []
    plugin_module.DownloaderHelper.return_value.get_configs.return_value = {}

    form, _ = plugin.get_form()
    switch_rows = [
        [component["props"] for col in row["content"] for component in col["content"]
         if component["component"] == "VSwitch"]
        for row in form[0]["content"]
    ]
    assert [props["model"] for props in switch_rows[0]] == ["enabled", "notify", "onlyonce"]
    switches = [row for row in switch_rows if row][-1]
    assert [props["model"] for props in switches] == [
        "skip_qb_verify", "auto_start_skipped", "clear_all_caches", "clear_failure_caches"
    ]
    assert all("hint" not in props for props in switches[:2])


@pytest.mark.parametrize(
    ("failures", "site_gap", "stop_wait", "requests_sent", "waits"),
    [
        (0, 1, False, 1, [1]),
        (2, 1, False, 3, [10, 10, 1]),
        (4, 1, False, 4, [10, 10, 10, 1]),
        (1, 15, False, 2, [15, 15]),
        (1, 1, True, 1, [10]),
    ],
)
def test_batch_query_retry(
    plugin_module, monkeypatch, failures, site_gap, stop_wait, requests_sent, waits
):
    site = plugin_module.CSSiteConfig(
        name="sample", url="https://example.invalid/", query_gap=site_gap
    )
    stop_event = Mock()
    stop_event.is_set.return_value = False
    stop_event.wait.return_value = stop_wait
    response = Mock()
    response.json.return_value = {"ret": 0, "data": {}}
    post = Mock(side_effect=[plugin_module.requests.exceptions.Timeout()] * failures + [response])
    monkeypatch.setattr(plugin_module.requests, "post", post)

    results, error = plugin_module.CrossSeedHelper.get_target_torrent(site, ["sample"], stop_event)

    assert post.call_count == requests_sent
    assert all(call.kwargs["json"]["pieces_hash"] == ["sample"] for call in post.call_args_list)
    assert [call.args[0] for call in stop_event.wait.call_args_list] == waits
    if failures == 4:
        assert results is None
        assert "已重试 3 次，跳过本批" in error
    else:
        assert (results, error) == ([], None)


@pytest.mark.parametrize("stop", [False, True])
def test_round_logs_completion_or_stop_progress(plugin_module, monkeypatch, stop):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin._site_cs_infos = [plugin_module.CSSiteConfig(name="sample")]
    plugin._notify = True
    plugin.update_config = Mock()
    plugin.post_message = Mock()
    _, source_info = make_seed(plugin_module)
    source_task = MagicMock()
    source_task.get.side_effect = {"hash": source_info.info_hash, "save_path": "/sample"}.get
    downloader = Mock()
    downloader.get_completed_torrents.return_value = [source_task]
    service = SimpleNamespace(type="qbittorrent", name="qb", instance=downloader)
    plugin._torrentpaths["qb"] = "/sample"
    monkeypatch.setattr(type(plugin), "service_infos", {"qb": service})
    monkeypatch.setattr(plugin, "_read_source_torrent", Mock(return_value=source_info))
    monkeypatch.setattr(
        plugin.cross_helper, "get_target_torrent",
        Mock(return_value=([
            plugin_module.TorInfo.remote("sample", source_info.pieces_hash, "1"),
            plugin_module.TorInfo.remote("sample", source_info.pieces_hash, "2"),
        ], None))
    )

    def add_candidate(**kwargs):
        plugin.realtotal += 1
        plugin.success += 1
        if stop:
            plugin.stop_service()
        return True

    monkeypatch.setattr(plugin, "_HDChinaPiecesHashSeed__download_torrent", Mock(side_effect=add_candidate))
    plugin.auto_seed()

    messages = [call.args[0] for call in plugin_module.logger.info.call_args_list]
    plugin.update_config.assert_called_once()
    if stop:
        assert "辅种任务执行完成" not in messages
        plugin.post_message.assert_not_called()
        assert any(
            "提前停止" in message and "MoviePilot 调用插件停止接口" in message
            and "候选 1/2" in message and "成功添加 1 个" in message
            for message in messages
        )
    else:
        assert "辅种任务执行完成" in messages
        plugin.post_message.assert_called_once()
        assert plugin.success == 2


@pytest.mark.parametrize(("query_result", "added", "message"), [
    (([object()], False), None, "已存在，跳过并记录到缓存..."),
    (([], True), None, "RPC 错误详情"),
    (([], False), (None, False), "未返回新任务标识"),
    (([], False), (object(), True), "已存在，跳过并记录到缓存..."),
])
def test_transmission_candidate_outcome_log(plugin_module, query_result, added, message):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin._success_caches = []
    plugin._error_caches = []
    content, target = make_seed(plugin_module)
    site = plugin_module.CSSiteConfig(name="sample", url="https://example.invalid/")
    remote = plugin_module.TorInfo.remote(site.name, target.pieces_hash, "1")
    plugin_module.DownloadChain.return_value.download_torrent.return_value = content, "", []
    downloader = Mock()
    downloader.get_torrents.return_value = query_result
    downloader.is_inactive.return_value = False
    if added is not None:
        torrent, duplicate = added
        downloader.add_torrent_with_status.return_value = (
            SimpleNamespace(hashString=target.info_hash) if torrent else None, duplicate
        )
    service = SimpleNamespace(type="transmission", name="tr", instance=downloader)

    plugin._HDChinaPiecesHashSeed__download_torrent(remote, site, service, {"save_path": "/sample"})

    logs = plugin_module.logger.info.call_args_list + plugin_module.logger.error.call_args_list
    assert any(message in call.args[0] and "sample:1" in call.args[0] for call in logs)
    assert downloader.add_torrent_with_status.called is (added is not None)
    if "已存在" in message:
        assert plugin._success_caches == ["sample:1"]


@pytest.mark.parametrize("stop_during_wait", [False, True])
def test_download_failure_cools_down_without_caching(plugin_module, monkeypatch, stop_during_wait):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin._error_caches = []
    plugin._permanent_error_caches = []
    plugin._success_caches = []
    content, source_info = make_seed(plugin_module)
    site = plugin_module.CSSiteConfig(name="瓷器", url="https://example.invalid/")
    plugin._site_cs_infos = [site]
    remote = plugin_module.TorInfo.remote(site.name, source_info.pieces_hash, "1")
    monkeypatch.setattr(plugin.cross_helper, "get_target_torrent", Mock(return_value=([remote], None)))
    plugin_module.SiteOper.return_value.get.return_value = None
    download = plugin_module.DownloadChain.return_value.download_torrent
    download.side_effect = [(None, "", []), (content, "", [])]
    downloader = Mock()
    downloader.get_torrents.return_value = [object()], False
    service = SimpleNamespace(type="transmission", name="tr", instance=downloader)
    wait = Mock(return_value=stop_during_wait)
    monkeypatch.setattr(plugin._event, "wait", wait)

    plugin._HDChinaPiecesHashSeed__seed_torrents([{"torrent_info": source_info, "save_path": "/sample"}], service)

    wait.assert_called_once_with(1800)
    assert download.call_count == (1 if stop_during_wait else 2)
    assert not plugin._error_caches and not plugin._permanent_error_caches
    assert all(call.kwargs["retry"] is False for call in download.call_args_list)
    assert all(call.kwargs["title"] == remote.get_name_id_tag() for call in plugin_module.DownloadCandidate.call_args_list)
    assert "延迟30分钟后继续当前任务" in plugin_module.logger.error.call_args.args[0]


def test_form_lists_only_supported_active_sites(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin.get_config = Mock(return_value={"enabled": True, "sites": [
        {"id": 4, "name": "其他站点", "url": "https://example.invalid/"},
        {"id": 5, "name": "hdchina", "url": "https://example.invalid/"},
        {"id": 6, "name": "hdwing", "url": "https://example.invalid/"},
    ]})
    plugin_module.SiteOper.return_value.list_order_by_pri.return_value = [
        SimpleNamespace(id=1, name="瓷器", url="https://example.invalid/",
                        cookie=None, ua=None, proxy=False, is_active=True),
        SimpleNamespace(id=2, name="其他站点", url="https://example.invalid/",
                        cookie=None, ua=None, proxy=False, is_active=True),
        SimpleNamespace(id=3, name="HDChina", url="https://hdwing.org/",
                        cookie=None, ua=None, proxy=False, is_active=False),
    ]
    assert [(site.id, site.name) for site in plugin._supported_sites()] == [
        (1, "瓷器"), (5, "hdchina"), (6, "hdwing")
    ]


@pytest.mark.parametrize("token", ["sample-key", "HDChina:sample-key:15"])
def test_fixed_site_resolves_without_selection(plugin_module, token):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin.get_config = Mock(return_value={})
    plugin.update_config = Mock()
    plugin_module.SiteOper.return_value.list_order_by_pri.return_value = [
        SimpleNamespace(id=1, name="hdwing", url="https://example.invalid/",
                        cookie=None, ua=None, proxy=False, is_active=True),
    ]

    plugin.init_plugin({"enabled": True, "token": token, "downloaders": ["tr"], "sites": [999]})

    assert plugin.get_state()
    assert len(plugin._site_cs_infos) == 1
    assert plugin._site_cs_infos[0].id == 1
    assert plugin._site_cs_infos[0].passkey == "sample-key"
    assert plugin._site_cs_infos[0].query_gap == 6
    config = plugin.update_config.call_args.args[0]
    assert config["token"] == "sample-key"
    assert "sites" not in config


@pytest.mark.parametrize(("clear_all", "clear_failures"), [
    (False, False), (True, False), (False, True), (True, True),
])
def test_clear_cache_options(plugin_module, clear_all, clear_failures):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin.get_config = Mock(return_value={})
    plugin.update_config = Mock()
    plugin_module.SiteOper.return_value.list_order_by_pri.return_value = []
    plugin.init_plugin({
        "clear_all_caches": clear_all, "clear_failure_caches": clear_failures,
        "success_caches": ["sample:1"], "error_caches": ["sample:2"],
        "permanent_error_caches": ["sample:3"],
    })

    saved = plugin.update_config.call_args.args[0]
    assert saved["success_caches"] == ([] if clear_all else ["sample:1"])
    assert saved["error_caches"] == ([] if clear_all or clear_failures else ["sample:2"])
    assert saved["permanent_error_caches"] == ([] if clear_all or clear_failures else ["sample:3"])
    assert saved["clear_all_caches"] is saved["clear_failure_caches"] is False
    plugin_module.add_plugin_once_job.assert_not_called()


@pytest.mark.parametrize(("value", "expected"), [("12", 12), (8, 8), ("", 6), (0, 6), ("2.5", 6)])
def test_query_gap_config(plugin_module, value, expected):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin.get_config = Mock(return_value={})
    plugin.update_config = Mock()
    plugin_module.SiteOper.return_value.list_order_by_pri.return_value = [
        SimpleNamespace(id=1, name="瓷器", url="https://example.invalid/", cookie=None,
                        ua=None, proxy=False, is_active=True)
    ]
    plugin.init_plugin({"enabled": True, "token": "sample-key", "downloaders": ["tr"], "query_gap": value})
    assert plugin._site_cs_infos[0].query_gap == expected
    assert plugin.update_config.call_args.args[0]["query_gap"] == expected


@pytest.mark.parametrize("name", ["瓷器", "HDChina", "hdwing"])
def test_site_aliases_use_official_crossseed_api(plugin_module, monkeypatch, name):
    site = plugin_module.CSSiteConfig(name=name, url="https://example.invalid/", passkey="sample")
    response = Mock()
    url = "https://api.hdwing.org/sample"
    response.json.return_value = {"ret": 0, "data": {
        "sample": {"torrent_id": 123, "download_url": url}
    }}
    post = Mock(return_value=response)
    monkeypatch.setattr(plugin_module.requests, "post", post)

    matches, error = plugin_module.CrossSeedHelper._query_torrent_batch(site, ["sample"])

    assert error is None
    assert matches[0].torrent_id == "123"
    assert matches[0].download_url == url
    assert post.call_args.args[0] == "https://api.hdwing.org/v1/comp/pieces-hash"
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer sample"
    assert post.call_args.kwargs["json"] == {"pieces_hash": ["sample"], "return_download_url": True}


def test_transmission_recheck_removes_missing_tasks_only_after_success(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    downloader = Mock()
    existing = SimpleNamespace(
        hashString="present", status=SimpleNamespace(stopped=False, checking=True, check_pending=False), available=50.0,
    )
    downloader.trc.get_torrents.side_effect = [RuntimeError(), [existing]]
    service = SimpleNamespace(type="transmission", name="tr", instance=downloader)
    plugin._recheck_torrents["tr"] = {"present", "missing"}

    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["tr"] == {"present", "missing"}

    plugin.check_recheck_service(service)
    assert plugin._recheck_torrents["tr"] == {"present"}
    downloader.start_torrents.assert_not_called()


def test_saving_onlyonce_registers_seed_job(plugin_module):
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin.get_config = Mock(return_value={})
    plugin.update_config = Mock()
    plugin_module.SiteOper.return_value.list_order_by_pri.return_value = []
    plugin_module.add_plugin_once_job.return_value = True

    plugin.init_plugin({"onlyonce": True})

    plugin_module.add_plugin_once_job.assert_called_once_with(
        "HDChinaPiecesHashSeed", "auto_seed_once", plugin.auto_seed, "辅种任务", delay_seconds=3
    )
    assert plugin.update_config.call_args.args[0]["onlyonce"] is False
    assert any(
        "已收到立即运行一次请求" in call.args[0]
        for call in plugin_module.logger.info.call_args_list
    )


@pytest.mark.parametrize(("cron", "expected"), [(None, "17 13 * * *"), (" ", "17 13 * * *"), ("15 9 * * *", "15 9 * * *")])
def test_cron_field_and_schedule(plugin_module, monkeypatch, cron, expected):
    monkeypatch.setattr(plugin_module, "randrange", Mock(return_value=13 * 60 + 17))
    plugin = plugin_module.HDChinaPiecesHashSeed()
    plugin.get_config = Mock(return_value={})
    plugin.update_config = Mock()
    plugin_module.SiteOper.return_value.list_order_by_pri.return_value = [
        SimpleNamespace(id=1, name="瓷器", url="https://example.invalid/", cookie=None,
                        ua=None, proxy=False, is_active=True)
    ]
    plugin_module.DownloaderHelper.return_value.get_configs.return_value = {}
    plugin.init_plugin({"enabled": True, "token": "sample-key", "downloaders": ["tr"], "cron": cron})

    form, defaults = plugin.get_form()
    cron_field = next(field for row in form[0]["content"] for column in row["content"]
                      for field in column["content"] if field["props"].get("model") == "cron")
    assert cron_field["component"] == "VCronField"
    assert defaults["cron"] == "17 13 * * *"
    assert plugin.get_service()
    plugin_module.CronTrigger.from_crontab.assert_called_once_with(expected)
    assert plugin.update_config.call_args.args[0]["cron"] == expected
