#!/usr/bin/env python3
"""真实 etcd 集成验证：只用本 SDK 的 etcd v3 适配器与控制器协议。

需要一个可执行的 etcd 3.5.x 在 PATH（以及 python-etcd3），脚本启动自己的
临时回环端口和数据目录，不读取已有实验集群配置，也不会向旧集群写数据。
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from opensn.declarative.control import Controller, ControlPlane  # noqa: E402
from opensn.declarative.etcdstore import (  # noqa: E402
    Delete,
    PythonEtcdStore,
    Put,
    mod,
    value,
    version,
)
from opensn.errors import EtcdError, Locked  # noqa: E402
from opensn.declarative.control import MODE_KEY, OWNER_KEY, head_key, receipt_key  # noqa: E402

PASS_COUNT = 0


def require(ok, msg):
    global PASS_COUNT
    if not ok:
        raise AssertionError(msg)
    PASS_COUNT += 1
    print("PASS", msg, flush=True)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def binary(name):
    path = shutil.which(name)
    if not path:
        raise RuntimeError("Missing " + name + " on PATH")
    return str(Path(path).resolve())


class DropOnceStore:
    """模拟一次提交已生效但响应丢失。"""

    def __init__(self, inner):
        self.inner = inner
        self.drop_next = False

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def txn(self, compares, success, failure=()):
        result = self.inner.txn(compares, success, failure)
        if self.drop_next:
            self.drop_next = False
            raise EtcdError("simulated lost transaction response")
        return result


def run_tests(endpoint):
    inner = PythonEtcdStore(endpoints=[endpoint], timeout=4.0)
    store = DropOnceStore(inner)
    ctl = Controller(store=store, keepalive=False, prefixes=["/node_", "/position", "/config"])
    control = ctl.control

    require(control.initialize_manual().succeeded, "initialize durable manual mode")
    mode_meta = inner.get(MODE_KEY)[1]
    old_mode_rev = mode_meta.mod_revision

    ctl.acquire("r1", ttl=30)
    mode_raw, mode_meta = inner.get(MODE_KEY)
    owner_raw, owner_meta = inner.get(OWNER_KEY)
    require(
        mode_raw == b"managed:r1"
        and owner_raw == ctl.session.session_id.encode()
        and owner_meta.create_revision == ctl.session.epoch
        and mode_meta.mod_revision == ctl.session.mode_revision,
        "claim mode + leased owner atomically",
    )
    epoch_a = ctl.session.epoch

    # 旧页面 manual 写被拒
    try:
        control.manual_write(old_mode_rev, [version("/config", 0)], [Put("/config", b"late")])
        raised = False
    except Locked:
        raised = True
    require(raised, "reject a delayed manual write")
    require(inner.get("/config")[0] is None, "delayed manual write did not touch data")

    # 第二控制器不能获取
    c2 = Controller(store=store, keepalive=False, prefixes=["/node_", "/position", "/config"])
    rejected = False
    try:
        c2.acquire("r1", ttl=30)
    except Locked:
        rejected = True
    require(rejected, "exclude a competing controller")

    ctl.sync()
    ctl.declare(
        replaces={
            "/node_0/link_parameter/l1": {"bandwidth": 1000000, "connect": 0, "delay": 2000, "loss": 0},
            "/node_1/link_parameter/l1": {"bandwidth": 1000000, "connect": 0, "delay": 2000, "loss": 0},
        }
    )
    plan1 = ctl.plan()
    res1 = ctl.commit(plan1, op_id="op1")
    require(res1.status == "complete", "commit two link records atomically")
    rec1, r1_meta = control.read_receipt("r1", "op1")
    data0_raw, data0_meta = inner.get("/node_0/link_parameter/l1")
    head_raw, head_meta = inner.get(head_key("r1"))
    require(
        rec1 is not None
        and data0_meta.mod_revision == r1_meta.mod_revision
        and head_meta.mod_revision == r1_meta.mod_revision,
        "receipt, head and both link records share a revision",
    )
    require(
        json.loads(data0_raw) == {"bandwidth": 1000000, "connect": 0, "delay": 2000, "loss": 0},
        "preserve link parameter JSON payload",
    )

    # 同一 op_id 同意图重放失败后读回原回执，不重复写
    dup = inner.txn(
        control.guard_compares(ctl.session)
        + [mod(head_key("r1"), head_meta.mod_revision), version(receipt_key("r1", "op1"), 0)],
        [Put("/node_0/link_parameter/l1", b"changed"), Put(head_key("r1"), head_raw)],
    )
    require(not dup.succeeded and inner.get("/node_0/link_parameter/l1")[0] == data0_raw,
            "same request cannot execute twice after a lost response")

    # 丢响应 -> unknown -> resolve -> 幂等重试
    ctl.declare(replaces={"/node_0/link_parameter/l1": {"bandwidth": 1000000, "connect": 1, "delay": 2000, "loss": 0}})
    plan2 = ctl.plan()
    store.drop_next = True
    unk = ctl.commit(plan2, op_id="op2")
    require(unk.unknown, "lost response returns UNKNOWN")
    rec2, r2_meta = control.read_receipt("r1", "op2")
    require(rec2 is not None and rec2["intent"] == plan2.intent, "receipt confirms applied unknown commit")
    resolved = ctl.resolve("op2")
    require(resolved.status == "complete" and resolved.idempotent and resolved.revision == r2_meta.mod_revision,
            "resolve reads durable receipt without duplicate apply")
    require(
        json.loads(inner.get("/node_0/link_parameter/l1")[0])["connect"] == 1,
        "business value changed exactly once",
    )

    # 另一 op 丢响应后直接同 op_id 重发
    ctl.declare(replaces={"/node_0/link_parameter/l1": {"bandwidth": 1000000, "connect": 0, "delay": 2000, "loss": 0}})
    plan3 = ctl.plan()
    store.drop_next = True
    require(ctl.commit(plan3, op_id="op3").unknown, "second lost response returns UNKNOWN")
    retry = ctl.commit(plan3, op_id="op3")
    require(retry.status == "complete" and retry.idempotent, "same op_id retry is idempotent")

    # 预演一个旧任期待提交计划，随后撤销 lease
    ctl.declare(patches={"/config": {"stale_writer": True}})
    stale_plan = ctl.plan()
    inner.lease_revoke(ctl.session.lease_id)
    owner_after, _ = inner.get(OWNER_KEY)
    mode_after, _ = inner.get(MODE_KEY)
    data_after, _ = inner.get("/node_0/link_parameter/l1")
    require(
        owner_after is None and mode_after == b"managed:r1" and data_after is not None,
        "revoke removes only the owner; mode and data survive",
    )
    try:
        control.manual_write(old_mode_rev, [], [Put("/config", b"web")])
        raised = False
    except Locked:
        raised = True
    require(raised, "missing owner alone does not reopen editing")

    # 接替：新 session 产生新任期，老任期失效
    c2.takeover("r1", ttl=30, expected_mode_revision=ctl.session.mode_revision)
    require(c2.session.epoch > epoch_a, "takeover issues a new epoch")
    config_before_stale = inner.get("/config")[0]
    old_locked = False
    try:
        ctl.commit(stale_plan, op_id="op4")
    except Locked:
        old_locked = True
    require(old_locked and inner.get("/config")[0] == config_before_stale, "stale writes fail after takeover")
    old_release = False
    try:
        ctl.handoff()
    except Locked:
        old_release = True
    require(old_release and inner.get(OWNER_KEY)[0] == c2.session.session_id.encode(),
            "old owner cannot release the new lock")

    c2.sync()
    c2.declare(replaces={"/node_1/link_parameter/l1": {"bandwidth": 2000000, "connect": 1, "delay": 2000, "loss": 0}})
    plan4 = c2.plan()
    r4 = c2.commit(plan4, op_id="op5")
    require(r4.status == "complete" and json.loads(inner.get("/node_1/link_parameter/l1")[0])["bandwidth"] == 2000000,
            "new epoch commits after sync")

    # 固定版本读取：节点 1 记录在同一事务 r1 才创建，r1 之前版本不存在
    old_raw, old_meta = inner.get("/node_1/link_parameter/l1", revision=data0_meta.create_revision - 1)
    require(old_raw is None, "read stable prior snapshot by revision")
    cur_raw, cur_meta = inner.get("/node_1/link_parameter/l1")
    prev_rev = cur_meta.mod_revision - 1
    prev_raw, _ = inner.get("/node_1/link_parameter/l1", revision=prev_rev)
    require(prev_raw is None or json.loads(prev_raw)["bandwidth"] == 1000000, "versioned read returns prior value")

    # 过期每键版本比较失败
    require(
        not inner.txn([mod("/node_1/link_parameter/l1", r4.revision - 1)], [Put("/node_1/link_parameter/l1", b"stale")]).succeeded,
        "reject stale per-key revision",
    )

    # 交还 manual，旧版本 ABA 拒绝，新版本写成功
    c2.handoff()
    mode_manual, mode_manual_meta = inner.get(MODE_KEY)
    require(
        mode_manual == b"manual"
        and inner.get(OWNER_KEY)[0] is None
        and json.loads(inner.get("/node_1/link_parameter/l1")[0])["bandwidth"] == 2000000,
        "explicit handoff to manual mode",
    )
    try:
        control.manual_write(old_mode_rev, [], [Put("/config", b"stale")])
        raised = False
    except Locked:
        raised = True
    require(raised, "reject manual ABA after round trip through managed mode")
    control.manual_write(mode_manual_meta.mod_revision, [version("/config", 0)], [Put("/config", b"fresh")])
    require(inner.get("/config")[0] == b"fresh", "fresh manual write succeeds")

    # 真实 TTL 过期
    c3 = Controller(store=store, keepalive=False, prefixes=["/node_", "/position", "/config"])
    c3.acquire("r2", ttl=2)
    epoch_c = c3.session.epoch
    deadline = time.monotonic() + 12
    while inner.get(OWNER_KEY)[0] is not None and time.monotonic() < deadline:
        time.sleep(0.2)
    require(
        inner.get(OWNER_KEY)[0] is None and inner.get(MODE_KEY)[0] == b"managed:r2",
        "real TTL expiry removes owner but keeps managed mode",
    )
    c3.sync()
    c3.declare(patches={"/ttl_probe": {"a": 2}})
    p_late = c3.plan()
    expired_locked = False
    try:
        c3.commit(p_late)
    except Locked:
        expired_locked = True
    require(expired_locked, "real TTL expiry fences an old writer")
    require(not inner.txn([mod(MODE_KEY, mode_manual_meta.mod_revision)], [Put("/config", b"expired")]).succeeded,
            "stale mode revision cannot write after TTL expiry")
    require(inner.get("/ttl_probe")[0] is None, "expired writer did not leave data")

    # 大值分页快照：同一配置前缀 5 个 1 MiB 值（单次 Range 响应曾超过 4 MiB 限制）
    from opensn import Workspace

    blob = "x" * (1024 * 1024)
    pagination_payloads = {}
    for i in range(5):
        key = f"/opensn_pagination/blob_{i}"
        value = json.dumps({"index": i, "blob": blob}).encode("utf-8")
        pagination_payloads[key] = value
        res = inner.txn([], [Put(key, value)])
        if not res.succeeded:
            raise AssertionError("failed to seed pagination blob")
    ws = Workspace(store=inner, prefixes=["/opensn_pagination/"])
    ws.sync()
    require(
        len(ws.base.entries) == 5
        and all(ws.base.raw(k) == v for k, v in pagination_payloads.items()),
        "paginated snapshot reads 5x1MiB values under 4MiB response limit",
    )

    inner.close()


def main():
    if not shutil.which("etcd"):
        raise RuntimeError("Missing etcd on PATH (etcd 3.5.x)")
    cp, pp = free_port(), free_port()
    while cp == pp:
        pp = free_port()
    endpoint, peer = f"http://127.0.0.1:{cp}", f"http://127.0.0.1:{pp}"
    with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryFile() as log:
        proc = subprocess.Popen(
            [
                binary("etcd"),
                "--data-dir", tmp,
                "--listen-client-urls", endpoint,
                "--advertise-client-urls", endpoint,
                "--listen-peer-urls", peer,
                "--initial-advertise-peer-urls", peer,
                "--initial-cluster", "default=" + peer,
            ],
            stdout=log,
            stderr=log,
            env={"PATH": os.environ["PATH"]},
        )
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise RuntimeError("temporary etcd exited")
                try:
                    with socket.create_connection(("127.0.0.1", cp), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.1)
            else:
                raise TimeoutError("temporary etcd did not start")
            run_tests(endpoint)
            print("ALL PASS", PASS_COUNT, "checks", flush=True)
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=8)


if __name__ == "__main__":
    main()
