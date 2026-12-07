#!/usr/bin/env python3
"""集群双进程全流程冒烟（Phase 5，CI 可选 job）。

拓扑：1 个 gateway 子进程 + 2 个 member 子进程（各自独立 Python 进程，
经真实 WS 总线交互），主控进程编排并按退出码判定：

    起服 → 握手（成员表 ×2）→ 扇出（群消息事件）→ 跨服聊天扇出 →
    绑定路由（command 单播 + command_result 回执聚合）→ 退出码判定

用法：
    python scripts/cluster_smoke.py          # 全流程，PASS 退出码 0
"""

from __future__ import annotations

import argparse
import secrets
import subprocess
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from endstone_lumenbridge.cluster import ClusterGateway, ClusterMember, generate_token, hash_token  # noqa: E402
from endstone_lumenbridge.cluster import protocol as P  # noqa: E402

GATEWAY_NAME = "主服"
MEMBER_NAMES = ("生存服", "创造服")
TIMEOUT = 40.0


class _PrintLogger:
    """子进程日志直打 stdout（主控按行收敛显示）。"""

    def info(self, msg: str, *a: object) -> None:
        print(f"[{getattr(self, 'tag', '?')}] {msg % a if a else msg}", flush=True)

    warning = error = debug = info

    def exception(self, msg: str, *a: object) -> None:
        print(f"[{getattr(self, 'tag', '?')}] EXC {msg}", flush=True)


# ---------------------------------------------------------------------------
# 成员子进程
# ---------------------------------------------------------------------------


def run_member(name: str, port: int, token: str) -> int:
    log = _PrintLogger()
    log.tag = name
    got: dict[str, object] = {}
    done = threading.Event()

    def on_event(d: dict, mid: object) -> None:
        pack = d.get("pack") or {}
        if pack.get("msg_text") == "smoke-fanout" and "fanout" not in got:
            got["fanout"] = True
            _maybe_done()

    def on_server_chat(d: dict, mid: object) -> None:
        if d.get("text") == "smoke-chat" and "chat" not in got:
            got["chat"] = True
            _maybe_done()

    def on_command(d: dict, mid: object) -> None:
        # 绑定路由回执：按 §2.4 流 3 经 command_result（同 rid）回主服
        rid = d.get("rid")
        member.send(P.MSG_COMMAND_RESULT, {
            "rid": rid, "ok": True, "server_name": name,
            "message": "[smoke] 已执行 allowlist add Steve",
        }, mid=rid)
        got["cmd"] = True
        _maybe_done()

    def _maybe_done() -> None:
        need = {"fanout", "chat"}
        if name == MEMBER_NAMES[0]:
            need.add("cmd")
        if need <= set(got):
            done.set()

    member = ClusterMember(
        log,
        gateway_url=f"ws://127.0.0.1:{port}",
        token=token, server_name=name, version="1.1.0-smoke",
        heartbeat_interval=1.0,
        stats_provider=lambda: {"players": 3, "cpu": 12.5, "memory": 40.0},
        capabilities=list(P.MEMBER_CAPABILITIES),
        on_event=on_event, on_server_chat=on_server_chat, on_command=on_command,
        backoff_base=0.2, backoff_max=1.0,
    )
    member.start()
    try:
        if not done.wait(TIMEOUT):
            log.error("成员 %s 未收全信号: %s", name, sorted(got))
            return 1
        deadline = time.monotonic() + 5.0
        while not member.is_connected and time.monotonic() < deadline:
            time.sleep(0.05)
        log.info("smoke member ok: %s", sorted(got))
        return 0
    finally:
        member.stop()


# ---------------------------------------------------------------------------
# 网关子进程
# ---------------------------------------------------------------------------


def run_gateway(token: str) -> int:
    log = _PrintLogger()
    log.tag = GATEWAY_NAME
    receipts: list[dict] = []
    inflight = {"fanout": 0, "chat": 0}

    def on_command_result(server: str, d: dict, mid: object) -> None:
        if d.get("rid") == "smoke-rid-1":
            receipts.append(d)

    gw = ClusterGateway(
        log,
        host="127.0.0.1", port=0,
        token_sha256=hash_token(token), server_name=GATEWAY_NAME,
        heartbeat_interval=1.0, member_timeout=15.0, version="1.1.0-smoke",
        handlers={P.MSG_COMMAND_RESULT: on_command_result},
    )
    if not gw.start():
        log.error("网关启动失败")
        return 1
    port = gw.actual_port
    print(f"PORT:{port}", flush=True)   # 主控读这一行拿端口
    try:
        # 1) 握手：等成员表 ×2
        deadline = time.monotonic() + 15.0
        while len(gw.members()) < 2 and time.monotonic() < deadline:
            time.sleep(0.1)
        if len(gw.members()) < 2:
            log.error("握手超时: 成员表 %s", list(gw.members()))
            return 1
        log.info("握手完成: %s", list(gw.members()))

        # 2) 扇出：QQ 群消息事件 → 全部在线成员
        inflight["fanout"] = gw.fanout_event(
            domain="onebot_v11", adapter_id="smoke-adapter",
            pack={"msg_text": "smoke-fanout", "group": 10000, "user": 12345},
            message_id="smoke-mid-1",
        )
        if inflight["fanout"] < 2:
            log.error("扇出应送达 2，实际 %s", inflight["fanout"])
            return 1

        # 3) 跨服聊天：网关本服玩家发言 → 扇出成员（§2.4 流 2 第二段）
        inflight["chat"] = gw.broadcast_server_chat(
            source=GATEWAY_NAME, sender="Alex", text="smoke-chat")
        if inflight["chat"] < 2:
            log.error("跨服聊天应送达 2，实际 %s", inflight["chat"])
            return 1

        # 4) 绑定路由：command 单播给生存服，等 command_result 聚合（§2.4 流 3）
        if not gw.send_to(MEMBER_NAMES[0], P.MSG_COMMAND, {
            "rid": "smoke-rid-1", "kind": "exec",
            "args": ["allowlist", "add", "Steve"],
            "pack": {"server": MEMBER_NAMES[0], "player": "Steve"},
        }, mid="smoke-rid-1"):
            log.error("命令下发失败（成员离线？）")
            return 1
        deadline = time.monotonic() + 10.0
        while not receipts and time.monotonic() < deadline:
            time.sleep(0.05)
        if not receipts:
            log.error("command_result 回执超时")
            return 1
        if receipts[0].get("server_name") != MEMBER_NAMES[0]:
            log.error("回执来源错: %s", receipts[0])
            return 1

        log.info("smoke gateway ok: fanout=%s chat=%s receipt=%s members=%s",
                 inflight["fanout"], inflight["chat"], receipts[0].get("server_name"),
                 sorted(gw.members()))
        return 0
    finally:
        gw.stop()


# ---------------------------------------------------------------------------
# 主控
# ---------------------------------------------------------------------------


def main() -> int:
    parser = argparse.ArgumentParser(description="集群双进程冒烟")
    parser.add_argument("--role", choices=("gateway", "member"), default="")
    parser.add_argument("--name", default="")        # member 角色的服名
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--token", default="")
    args = parser.parse_args()

    if args.role == "gateway":
        return run_gateway(args.token)
    if args.role == "member":
        if not args.name or not args.port or not args.token:
            print("member 需要 --name/--port/--token", flush=True)
            return 2
        return run_member(args.name, args.port, args.token)

    # ---- 主控：spawn 三子进程，按退出码判定 ----
    token = generate_token()
    procs: list[subprocess.Popen] = []
    out: dict[int, list[str]] = {}

    def _drain(idx: int, stream) -> None:
        out[idx] = out.get(idx, [])
        for line in stream:
            line = line.rstrip()
            out[idx].append(line)
            if line.startswith("PORT:"):
                out[idx].insert(0, line)   # 便于主控查找
            print(f"  [{idx}] {line}", flush=True)

    gw_proc = subprocess.Popen(
        [sys.executable, str(Path(__file__).resolve()), "--role", "gateway", "--token", token],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=str(ROOT),
    )
    procs.append(gw_proc)
    t0 = threading.Thread(target=_drain, args=(0, gw_proc.stdout), daemon=True)
    t0.start()

    # 读网关输出的 PORT: 行
    port = 0
    deadline = time.monotonic() + 10.0
    while time.monotonic() < deadline:
        for line in out.get(0, []):
            if line.startswith("PORT:"):
                port = int(line.split(":", 1)[1])
                break
        if port:
            break
        time.sleep(0.05)
    if not port:
        print("FAIL: 网关未上报端口", flush=True)
        gw_proc.kill()
        return 1

    for i, name in enumerate(MEMBER_NAMES, start=1):
        proc = subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "--role", "member",
             "--name", name, "--port", str(port), "--token", token],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, cwd=str(ROOT),
        )
        procs.append(proc)
        threading.Thread(target=_drain, args=(i, proc.stdout), daemon=True).start()

    codes = []
    for proc in procs:
        try:
            proc.wait(timeout=TIMEOUT + 20)
        except subprocess.TimeoutExpired:
            proc.kill()
            codes.append(-9)
            continue
        codes.append(proc.returncode)

    names = [GATEWAY_NAME] + list(MEMBER_NAMES)
    ok = all(c == 0 for c in codes)
    for name, code in zip(names, codes):
        print(f"  {name}: exit={code}", flush=True)
    print(("PASS: " if ok else "FAIL: ") + "集群双进程冒烟 " + str(dict(zip(names, codes))), flush=True)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
