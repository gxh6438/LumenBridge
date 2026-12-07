"""子插件体系端到端测试

在临时数据目录写入 example_greeter 子插件与一个动态生成的测试子插件，
用 Mock Endstone 环境 + 模拟 OneBot 服务端验证：

1. 子插件发现（含清单自动生成）与 priority 排序加载
2. lumen.on 订阅 QQ 群消息并快捷回复
3. lumen.mc.listen("onJoin") 收到游戏事件
4. lumen.storage 私有 JSON 读写
5. lumen.env 共享变量池（含 main_group 动态映射）
6. register_regex_action 自定义动作可被正则引擎调用
7. reload_all 热重载与 unload_all 事件清理
8. 加载失败的子插件不影响其他子插件
"""

import asyncio
import json
import shutil
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "src"
sys.path.insert(0, str(SRC))

from endstone_lumenbridge.ecosystem.vendor import import_websockets  # noqa: E402
from endstone_lumenbridge.config import ConfigManager  # noqa: E402
from endstone_lumenbridge.event_bus import EventBus  # noqa: E402
from endstone_lumenbridge.onebot import EventDispatcher, OneBotAdapter  # noqa: E402
from endstone_lumenbridge.modules.regex_engine import RegexEngineModule  # noqa: E402
from endstone_lumenbridge.subplugin import SubPluginManager  # noqa: E402
from endstone_lumenbridge.subplugin.context import EnvPool  # noqa: E402

# 测试替身的 command_sender 是普通 Python 对象，真实 endstone 的
# CommandSenderWrapper（pybind 类型校验）无法包装。生产环境中 sender 恒为
# 真实 ConsoleCommandSender，不受影响；此处替换为记录回调的纯 Python 替身。
import endstone.command as _endstone_command  # noqa: E402


class _FakeCommandSenderWrapper:
    def __init__(self, sender, on_message=None, on_error=None):
        self._sender = sender
        self._on_message = on_message
        self._on_error = on_error


_endstone_command.CommandSenderWrapper = _FakeCommandSenderWrapper

websockets = import_websockets()

MAIN_GROUP = 987654321
PORT = 18766

received_packs: list[dict] = []
server_loop = None
connected_ws = None


async def onebot_handler(ws):
    global connected_ws
    connected_ws = ws
    async for raw in ws:
        pack = json.loads(raw)
        received_packs.append(pack)
        if "echo" in pack and pack.get("action") == "send_group_msg":
            await ws.send(json.dumps({
                "status": "ok", "retcode": 0, "echo": pack["echo"],
                "data": {"message_id": 1},
            }))


def push_event(event: dict) -> None:
    asyncio.run_coroutine_threadsafe(
        connected_ws.send(json.dumps(event)), server_loop
    ).result(timeout=5)


def start_mock_server():
    global server_loop
    server_loop = asyncio.new_event_loop()

    def run():
        asyncio.set_event_loop(server_loop)

        async def main():
            async with websockets.serve(onebot_handler, "127.0.0.1", PORT):
                await asyncio.Future()

        server_loop.run_until_complete(main())

    threading.Thread(target=run, daemon=True).start()
    # 轮询等待模拟服务端端口就绪（替代固定 sleep，M42）
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", PORT), timeout=0.5):
                break
        except OSError:
            time.sleep(0.05)
    else:
        raise RuntimeError(f"模拟 OneBot 服务端启动超时（端口 {PORT}）")


class FakeLogger:
    def _log(self, lv, msg): print(f"[{lv}] {msg}")
    def info(self, msg): self._log("INFO", msg)
    def warning(self, msg): self._log("WARN", msg)
    def error(self, msg): self._log("ERROR", msg)


class FakeScheduler:
    def run_task(self, plugin, func, delay=0, period=0):
        threading.Timer(0.05, func).start()


class FakeServer:
    def __init__(self):
        self.scheduler = FakeScheduler()
        self.command_sender = object()
        self.broadcasts = []
        self.dispatched = []
        self.online_players = []

    def broadcast_message(self, msg):
        self.broadcasts.append(str(msg))

    def dispatch_command(self, sender, cmd):
        self.dispatched.append(cmd)
        return True


class FakePlugin:
    def __init__(self, data_folder):
        self.logger = FakeLogger()
        self.server = FakeServer()
        self.data_folder = str(data_folder)
        self.config_manager = None
        self.connections = None
        self.bus = None
        self.adapter = None
        self.regex_module = None
        self.env_pool = None
        self.subplugin_manager = None

    def run_on_main(self, func, delay=1):
        self.server.scheduler.run_task(self, func, delay=delay)

    def group_allowed(self, pack):
        # 与 LumenBridgePlugin.group_allowed 的 connections=None 分支一致
        gid = pack.get("group_id")
        return gid is not None and gid in self.config_manager.main_groups


def wait_for(cond, timeout=8.0, desc=""):
    start = time.time()
    while time.time() - start < timeout:
        if cond():
            return True
        time.sleep(0.1)
    raise TimeoutError(f"等待超时: {desc}")


def group_msgs():
    out = []
    for p in received_packs:
        if p.get("action") == "send_group_msg":
            segs = p["params"]["message"]
            out.append("".join(
                s["data"].get("text", "") for s in segs if s.get("type") == "text"
            ))
    return out


def make_group_msg(user_id, raw):
    return {
        "post_type": "message", "message_type": "group", "sub_type": "normal",
        "group_id": MAIN_GROUP, "user_id": user_id, "message_id": 100,
        "raw_message": raw, "message": [{"type": "text", "data": {"text": raw}}],
        "sender": {"user_id": user_id, "nickname": "测试员", "card": "", "role": "member"},
        "self_id": 114514,
    }


BROKEN_PLUGIN = "raise RuntimeError('故意坏掉')\n"

PRIORITY_PLUGIN = """
def on_load(lumen):
    order = lumen.env.get("load_order") or []
    order.append(lumen.pluginName)
    lumen.env.set("load_order", order)
"""


def main():
    """运行子插件 e2e 流程并返回结果列表 [(name, ok), ...]（pytest 入口复用）。"""
    data_dir = Path(tempfile.mkdtemp(prefix="lumen_sub_test_"))
    try:
        return _main_flow(data_dir)
    finally:
        shutil.rmtree(data_dir, ignore_errors=True)


def _main_flow(data_dir: Path):
    plugins_dir = data_dir / "plugins"
    plugins_dir.mkdir(parents=True)

    example_src = Path(__file__).resolve().parents[2] / "examples_plugins" / "subplugins" / "example_greeter"
    shutil.copytree(example_src, plugins_dir / "example_greeter")

    (plugins_dir / "broken_one").mkdir()
    (plugins_dir / "broken_one" / "main.py").write_text(BROKEN_PLUGIN, encoding="utf-8")

    for name, prio in [("z_pre_plugin", "pre"), ("a_post_plugin", "post")]:
        d = plugins_dir / name
        d.mkdir()
        (d / "main.py").write_text(PRIORITY_PLUGIN, encoding="utf-8")
        (d / "lumen.json").write_text(json.dumps({
            "name": name, "version": "1.0.0", "load": True, "priority": prio,
        }), encoding="utf-8")

    start_mock_server()

    plugin = FakePlugin(data_dir)
    plugin.config_manager = ConfigManager(data_dir, plugin.logger)
    # v1.2.0 起 main_group 由 connections.json 承载（经 ConnectionManager）
    from endstone_lumenbridge.connections import ConnectionManager
    plugin.connections = ConnectionManager(data_dir, plugin.logger)
    ws_card = plugin.connections.websocket_adapters[0]
    ws_card["main_group"] = MAIN_GROUP
    plugin.config_manager.attach_connections(plugin.connections)
    plugin.bus = EventBus(plugin.logger)
    plugin.adapter = OneBotAdapter(
        plugin.logger, plugin.bus, ws_type=0,
        target=f"ws://127.0.0.1:{PORT}", access_token="", bot_qq=114514,
    )
    EventDispatcher(plugin.adapter, plugin.bus, plugin.logger)
    plugin.regex_module = RegexEngineModule(plugin)
    plugin.env_pool = EnvPool(plugin)
    plugin.subplugin_manager = SubPluginManager(plugin)
    plugin.subplugin_manager.load_all()
    plugin.adapter.start()

    results = []

    def record(name, ok, detail=""):
        results.append((name, ok))
        print(f"[{'PASS' if ok else 'FAIL'}] {name} {detail}")

    mgr = plugin.subplugin_manager

    record("子插件发现与坏插件隔离",
           mgr.subplugins.get("example_greeter") and mgr.subplugins["example_greeter"].loaded
           and mgr.subplugins.get("broken_one") is not None
           and not mgr.subplugins["broken_one"].error == "")

    record("缺失清单自动生成",
           (plugins_dir / "broken_one" / "lumen.json").is_file())

    order = plugin.env_pool.get("load_order")
    record("priority 三段加载顺序", order == ["z_pre_plugin", "a_post_plugin"], str(order))

    record("storage 私有配置生成",
           (plugins_dir / "example_greeter" / "config.json").is_file())

    record("env 共享池 main_group 映射",
           plugin.env_pool.get("main_group") == MAIN_GROUP)

    wait_for(lambda: plugin.adapter.is_connected, desc="WS 连接")
    time.sleep(0.5)

    n0 = len(group_msgs())
    push_event(make_group_msg(1111, "你好"))
    try:
        wait_for(lambda: any("你好呀，测试员" in m for m in group_msgs()[n0:]), desc="问候回复")
        record("子插件订阅群消息并回复", True)
    except TimeoutError as e:
        record("子插件订阅群消息并回复", False, str(e))

    n0 = len(group_msgs())
    push_event(make_group_msg(1111, "在线人数"))
    try:
        wait_for(lambda: any("list" in c for c in plugin.server.dispatched), desc="list 命令")
        record("子插件 runcmdEx 执行命令", True)
    except TimeoutError as e:
        record("子插件 runcmdEx 执行命令", False, str(e))

    n0 = len(group_msgs())
    plugin.bus.emit("mc.player_join", "Steve")
    try:
        wait_for(lambda: any("欢迎 Steve" in m for m in group_msgs()[n0:]), desc="进服欢迎")
        record("mc.listen 游戏事件桥接", True)
    except TimeoutError as e:
        record("mc.listen 游戏事件桥接", False, str(e))

    record("register_regex_action 注册",
           "greet" in getattr(plugin.regex_module, "custom_actions", {}))

    count = mgr.reload_all()
    record("reload_all 热重载", count >= 3, f"加载 {count} 个")

    mgr.unload_all()
    n0 = len(group_msgs())
    push_event(make_group_msg(1111, "你好"))
    time.sleep(1.5)
    record("unload_all 事件清理", len(group_msgs()) == n0)

    plugin.adapter.stop()

    return results


def print_summary(results):
    print("\n==== 子插件测试结果 ====")
    failed = [r for r in results if not r[1]]
    for name, ok in results:
        print(f"  {'PASS' if ok else 'FAIL'} - {name}")
    if failed:
        print(f"\n{len(failed)} 项失败")
        sys.exit(1)
    print("\n全部通过")


# C7：pytest 入口 —— 驱动真实 e2e 流程，任一 record 失败即 FAIL
def test_subplugin_e2e():
    results = main()
    failed = [name for name, ok in results if not ok]
    assert not failed, f"子插件测试失败项: {failed}"


class _CtxLogger:
    def info(self, m): pass
    def warning(self, m): pass
    def error(self, m): pass
    def debug(self, m): pass


class _CtxScheduler:
    def run_task(self, plugin, fn, delay=0, period=0):
        fn()
        class _T: task_id = 1
        return _T()


class _CtxServer:
    def __init__(self):
        self.online_players = []
        self.scheduler = _CtxScheduler()
        self.dispatched = []
        self.command_sender = object()
    def dispatch_command(self, sender, cmd):
        self.dispatched.append(cmd); return True
    def broadcast_message(self, msg): pass


class _CtxPlugin:
    VERSION = "test"
    # LumenBridgePlugin 集群方法绑定（坑位 10 模式；须在类体执行前 import）
    from endstone_lumenbridge.plugin import LumenBridgePlugin as _LBP
    cluster_members_view = _LBP.cluster_members_view
    submit_cluster_query = _LBP.submit_cluster_query
    cluster_xbox_lookup = _LBP.cluster_xbox_lookup
    def __init__(self, tmp: Path):
        self.logger = _CtxLogger()
        self._tee_logger = None
        self.server = _CtxServer()
        self.bus = EventBus()
        self.adapter = None
        self.config_manager = type("CM", (), {"data": {}, "main_group": 123, "debug": False})()
        self.data_folder = str(tmp)
        self.webui_server = None
        self.regex_module = None
        self.whitelist_module = None
        self.env_pool = EnvPool(self)
        self._pip_serial_lock = __import__("threading").Lock()
        # Phase 4a 集群桩属性（ClusterBridge / 跨服查询所需）
        self.server_name = "桩服"
        self.cluster_role = "standalone"
        self.cluster_gateway = None
        self.cluster_member = None
        self._cluster_query_coordinator = None
        self._cluster_query_pending = {}
        self._cluster_query_pending_lock = __import__("threading").Lock()
        self._cluster_rpc_pending = {}
        self._cluster_rpc_pending_lock = __import__("threading").Lock()
        self._cluster_member_list = {}
        self._cluster_member_list_lock = __import__("threading").Lock()
        self._cluster_command_dedup = __import__("endstone_lumenbridge.cluster.protocol", fromlist=["DedupLRU"]).DedupLRU(capacity=64)
        self._cluster_metrics = None
    def run_on_main(self, fn, delay=0): fn()


def test_context_full_api():
    """LumenContext 完整 Endstone API 透传与任务跟踪。"""
    from endstone_lumenbridge.subplugin.context import LumenContext

    tmp = Path(tempfile.mkdtemp())
    try:
        plugin = _CtxPlugin(tmp)
        data_dir = tmp / "plugins" / "demo"
        data_dir.mkdir(parents=True)
        ctx = LumenContext(plugin, "demo", data_dir)
        assert ctx.plugin is plugin
        assert ctx.server is plugin.server
        # scheduler 为任务跟踪代理：run_task* 返回的 task 记入
        # _scheduled_tasks，_cleanup 时统一 cancel，防热重载残留
        sched = ctx.scheduler
        raw = plugin.server.scheduler
        assert sched is raw or getattr(sched, "_scheduler", None) is raw
        ran = []
        task = sched.run_task(plugin, lambda: ran.append(1))
        assert ran == [1] and getattr(task, "task_id", None) == 1
        assert task in ctx._scheduled_tasks
        import endstone
        assert ctx.endstone is endstone
        mod = ctx.import_module("endstone.event")
        assert hasattr(mod, "PlayerJoinEvent")
        # mc 桥接
        assert hasattr(ctx.mc, "runcmd") or hasattr(ctx.mc, "run_command")
        assert hasattr(ctx.mc, "listen")
        run = getattr(ctx.mc, "runcmd", None) or getattr(ctx.mc, "run_command")
        run("say test")
        assert "say test" in plugin.server.dispatched
        # QQ 客户端桥接（adapter 为 None 时属性仍可访问）
        assert hasattr(ctx, "QClient")
        # 消息与包构建器透传
        assert hasattr(ctx.msgbuilder, "at") or hasattr(ctx.msgbuilder, "text")
        assert hasattr(ctx.packbuilder, "build")
        # run_on_main / 存储
        ran = []
        ctx.run_on_main(lambda: ran.append(1))
        assert ran == [1]
        assert hasattr(ctx, "storage")
        # Phase 4a：ctx.cluster 存在且为 ClusterBridge
        from endstone_lumenbridge.subplugin.cluster_bridge import ClusterBridge
        assert isinstance(ctx.cluster, ClusterBridge)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# ===========================================================================
# Phase 4a：ctx.cluster / message.server.chat / 跨服查询（roadmap §二 4a-2/3/4）
# ===========================================================================

from endstone_lumenbridge.subplugin.context import LumenContext  # noqa: E402
from endstone_lumenbridge.plugin import LumenBridgePlugin  # noqa: E402


class _FakeWhitelist:
    def __init__(self, bindings=None):
        self._b = dict(bindings or {})

    def get_xbox_by_qq_number(self, qq):
        return self._b.get(str(qq))


class _FakeGateway:
    """gateway 桩：members() 返回固定成员表。"""

    def __init__(self, table=None):
        self._table = table or {
            "生存服": {"server_name": "生存服", "online": True, "players": 3,
                     "cpu": 12.0, "memory": 40.0, "caps": ["xbox_lookup"]},
            "创造服": {"server_name": "创造服", "online": True, "players": 1,
                     "cpu": 5.0, "memory": 30.0, "caps": []},
        }

    @property
    def is_running(self):
        return True

    def members(self):
        return {k: dict(v) for k, v in self._table.items()}


class _FakeCoordinator:
    """聚合器桩：gateway_lookup 返回固定结果并记录调用。"""

    def __init__(self, result=(None, None)):
        self.result = result
        self.calls = []

    def gateway_lookup(self, qq, timeout=None):
        self.calls.append((str(qq), timeout))
        return self.result


def _mk_cluster_plugin(tmp: Path, role: str, **attrs) -> _CtxPlugin:
    plugin = _CtxPlugin(tmp)
    plugin.cluster_role = role
    for k, v in attrs.items():
        setattr(plugin, k, v)
    return plugin


def test_cluster_bridge_standalone_defaults():
    """standalone：enabled=False、成员表空、lookup 即回调 (None, None)。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        plugin = _mk_cluster_plugin(tmp, "standalone")
        ctx = LumenContext(plugin, "demo", tmp)
        c = ctx.cluster
        assert c.role == "standalone"
        assert c.enabled is False
        assert c.members() == []
        assert c.is_online("任何服") is False
        assert c.member_caps("任何服") == []
        got = []
        assert not c.lookup_xbox(123, lambda x, f: got.append((x, f)))
        assert got == [(None, None)]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cluster_bridge_gateway_members_view():
    """gateway：成员表直读连接表；member_caps / is_online / refresh 可用。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        plugin = _mk_cluster_plugin(tmp, "gateway", cluster_gateway=_FakeGateway())
        ctx = LumenContext(plugin, "demo", tmp)
        c = ctx.cluster
        assert c.enabled is True
        table = c.members()
        assert {m["server_name"] for m in table} == {"生存服", "创造服"}
        assert c.is_online("生存服") is True
        assert c.is_online("不存在服") is False
        assert c.member_caps("生存服") == ["xbox_lookup"]
        assert c.member_caps("创造服") == []
        # gateway 视角 refresh 同步回调
        got = []
        assert c.refresh(lambda table: got.append(len(table)))
        assert got == [2]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cluster_bridge_member_cache_view():
    """member：成员表来自最近 member_list 缓存（welcome 首表 + 增量）。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        plugin = _mk_cluster_plugin(tmp, "member", cluster_member=type("M", (), {"is_connected": False})())
        # 模拟 welcome 首表投递
        LumenBridgePlugin._on_cluster_member_list(plugin, {"members": {
            "主服": {"server_name": "主服", "online": True},
        }}, None)
        ctx = LumenContext(plugin, "demo", tmp)
        c = ctx.cluster
        assert c.members()[0]["server_name"] == "主服"
        assert c.is_online("主服") is True
        # 增量更新：新成员上线广播
        LumenBridgePlugin._on_cluster_member_list(plugin, {"members": {
            "主服": {"server_name": "主服", "online": True},
            "生存服": {"server_name": "生存服", "online": True, "caps": ["xbox_lookup"]},
        }}, None)
        assert c.is_online("生存服") is True
        assert c.member_caps("生存服") == ["xbox_lookup"]
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cluster_bridge_lookup_xbox_local_first():
    """lookup_xbox 本地命中即回调，不打协调器（零跨服开销）。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        coord = _FakeCoordinator()
        plugin = _mk_cluster_plugin(tmp, "gateway", cluster_gateway=_FakeGateway(),
                                    _cluster_query_coordinator=coord)
        plugin.whitelist_module = _FakeWhitelist({"60001": "SteveBox"})
        ctx = LumenContext(plugin, "demo", tmp)
        got = []
        assert ctx.cluster.lookup_xbox(60001, lambda x, f: got.append((x, f)))
        assert got == [("SteveBox", "桩服")]
        assert coord.calls == []  # 本地命中未走协调器
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cluster_bridge_lookup_xbox_cross_gateway():
    """lookup_xbox 网关侧跨服：本地未命中 → 协调器聚合（回调线程到达）。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        coord = _FakeCoordinator(result=("RemoteBox", "生存服"))
        plugin = _mk_cluster_plugin(tmp, "gateway", cluster_gateway=_FakeGateway(),
                                    _cluster_query_coordinator=coord)
        plugin.whitelist_module = _FakeWhitelist()
        ctx = LumenContext(plugin, "demo", tmp)
        got = []
        assert ctx.cluster.lookup_xbox(60002, lambda x, f: got.append((x, f)), timeout=2.0)
        wait_for(lambda: got == [("RemoteBox", "生存服")], desc="跨服回执")
        assert coord.calls == [("60002", 2.0)]
        # 同步便捷版（gateway 分支直接走协调器阻塞）
        assert ctx.cluster.get_xbox_by_qq_number(60002, timeout=2.0) == "RemoteBox"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_cluster_bridge_get_xbox_local_only_by_default():
    """get_xbox_by_qq_number timeout=None 仅本地白名单（零开销默认）。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        coord = _FakeCoordinator()
        plugin = _mk_cluster_plugin(tmp, "gateway", _cluster_query_coordinator=coord)
        plugin.whitelist_module = _FakeWhitelist({"70001": "LocalOnly"})
        ctx = LumenContext(plugin, "demo", tmp)
        assert ctx.get_xbox_by_qq_number("70001") == "LocalOnly"
        assert ctx.get_xbox_by_qq_number("70002") is None
        assert coord.calls == []  # 未触发任何跨服查询
        # cluster 桥同步版同样本地语义
        assert ctx.cluster.get_xbox_by_qq_number("70001") == "LocalOnly"
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_message_server_chat_event():
    """跨服聊天注入时对子插件广播 message.server.chat(from_server, sender, text)。"""
    tmp = Path(tempfile.mkdtemp())
    try:
        plugin = _CtxPlugin(tmp)
        from endstone_lumenbridge.modules.chat_sync import ChatSyncModule
        plugin.adapter = None
        chat = ChatSyncModule(plugin)
        got = []
        plugin.bus.on("message.server.chat", lambda f, s, t: got.append((f, s, t)))
        chat.inject_cross_server_chat("创造服", "Steve", "hello 跨服")
        assert got == [("创造服", "Steve", "hello 跨服")]
        # 超长文本截断（协议侧 3500 上限）
        long_text = "x" * 4000
        chat.inject_cross_server_chat("A服", "Bob", long_text)
        assert len(got) == 2 and len(got[1][2]) == 3500
        assert got[1][2].endswith("…")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    print_summary(main())
