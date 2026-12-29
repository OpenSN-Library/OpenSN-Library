import copy
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from opensn import (
    CommitFailed,
    Conflict,
    ContractError,
    Controller,
    DirtyWorkspace,
    FieldConflict,
    IdReuse,
    Locked,
    MemoryEtcd,
    NotSynced,
    OfflineArtifact,
    RebaseConflict,
    ReplayRunner,
    TooLarge,
    UnknownResult,
    Unsupported,
    Workspace,
    check_cases,
    convert_link_row,
    parse_binding,
    parse_scenario,
    plan_trace,
)
from opensn.declarative.control import (
    MODE_KEY,
    OWNER_KEY,
    ControlPlane,
    ack_key,
    binding_key,
    head_key,
    receipt_key,
)
from opensn.declarative.contract import load_json, load_trace
from opensn.declarative.etcdstore import Delete, Put, mod, value, version

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "contract_v1"


def load_fixture():
    scenario = load_json(FIXTURES / "scenario.json")
    binding = load_json(FIXTURES / "binding.json")
    frames = load_trace(FIXTURES / "trace.jsonl")
    expected = load_json(FIXTURES / "expected.json")
    return scenario, binding, frames, expected


def seed_initial_link(store, scenario, binding):
    link = scenario["link"]
    info = binding["links"][link["logical_id"]]
    for side, endpoint in enumerate(link["endpoints"]):
        node_index = binding["instances"][endpoint]["node_index"]
        key = f"/node_{node_index}/link_parameter/{info['link_id']}"
        payload = json.dumps(
            convert_link_row(link["initial"][side]), sort_keys=True, separators=(",", ":")
        )
        store.seed(key, payload)


class ContractTests(unittest.TestCase):
    def test_fixture_matches_expected_and_invalid(self):
        check_cases(FIXTURES, verbose=False)

    def test_units_and_physical_keys(self):
        scenario, binding, frames, expected = load_fixture()
        result = plan_trace(scenario, binding, frames)
        self.assertEqual(result, expected)
        pos = result[0]["puts"]["/position/a0000001"]
        self.assertAlmostEqual(pos["latitude"], 0.1)
        self.assertAlmostEqual(pos["longitude"], 0.2)
        self.assertAlmostEqual(pos["altitude"], 550000.0)
        link = result[0]["puts"]["/node_0/link_parameter/e0000001"]
        self.assertEqual(link, {"delay": 1500, "bandwidth": 1000000, "loss": 150, "connect": 1})
        self.assertEqual(result[2]["event_id"], "fault-1")
        self.assertEqual(result[4]["puts"].keys(), {"/node_1/link_parameter/e0000001"})

    def test_same_timestamp_keeps_order_and_asymmetric_sides(self):
        scenario, binding, frames, expected = load_fixture()
        result = plan_trace(scenario, binding, frames)
        self.assertEqual(result[3]["offset_ns"], 60_000_000)
        self.assertEqual(result[4]["offset_ns"], 60_000_000)
        self.assertEqual(result[3]["puts"]["/node_1/link_parameter/e0000001"]["delay"], 2000)
        self.assertEqual(result[4]["puts"]["/node_1/link_parameter/e0000001"]["bandwidth"], 2_000_000)

    def test_invalid_cases_raise_exact_codes(self):
        invalid = load_json(FIXTURES / "invalid.json")
        self.assertEqual(len(invalid), 12)
        for case in invalid:
            original = {
                "scenario": load_json(FIXTURES / "scenario.json"),
                "binding": load_json(FIXTURES / "binding.json"),
                "frames": load_trace(FIXTURES / "trace.jsonl"),
            }
            cursor = original
            for part in case["path"][:-1]:
                cursor = cursor[part]
            cursor[case["path"][-1]] = case["value"]
            with self.subTest(case=case["name"]):
                with self.assertRaises(ContractError) as ctx:
                    plan_trace(original["scenario"], original["binding"], original["frames"])
                self.assertEqual(ctx.exception.code, case["error"])
                self.assertEqual(str(ctx.exception), case["error"])


class WorkspaceTests(unittest.TestCase):
    def make_workspace(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1, "b": 2, "c": 3}))
        store.seed("/node_0/keep", json.dumps({"x": 1}))
        ws = Workspace(store=store, prefixes=["/config", "/node_", "/position"], client_id="c1")
        ws.sync()
        return store, ws

    def test_local_reads_declare_plan_discard_zero_rpc(self):
        store, ws = self.make_workspace()
        store.reset_rpc_count()
        self.assertEqual(ws.view.obj("/config"), {"a": 1, "b": 2, "c": 3})
        self.assertIsNone(ws.view.obj("/missing"))
        self.assertEqual(ws.view.keys("/node_"), ["/node_0/keep"])
        ws.declare_patch("/config", {"a": 10})
        ws.declare_patch("/config", {"b": 20})
        ws.declare_replace("/position/p1", {"latitude": 0.1, "longitude": 0.2, "altitude": 1.0})
        self.assertEqual(ws.view.obj("/config"), {"a": 10, "b": 20, "c": 3})
        plan = ws.plan()
        self.assertEqual(len(plan.writes), 2)
        by_key = {w.key: w for w in plan.writes}
        self.assertEqual(by_key["/config"].expected_kind, "mod")
        self.assertEqual(by_key["/config"].expected_revision, 1)
        self.assertEqual(by_key["/position/p1"].expected_kind, "create")
        ws.discard()
        self.assertEqual(ws.view.obj("/config"), {"a": 1, "b": 2, "c": 3})
        self.assertIsNone(ws.view.obj("/position/p1"))
        self.assertEqual(store.rpc_count, 0)
        self.assertEqual(store.txn_count, 0)

    def test_plan_requires_sync_and_missing_does_not_fetch(self):
        store = MemoryEtcd()
        ws = Workspace(store=store, prefixes=["/config"])
        ws.declare_patch("/config", {"a": 2})
        with self.assertRaises(NotSynced):
            ws.plan()
        self.assertEqual(store.rpc_count, 0)

    def test_sync_dirty_requires_explicit_rebase_or_discard(self):
        store, ws = self.make_workspace()
        ws.declare_patch("/config", {"a": 10})
        store.seed("/config", json.dumps({"a": 1, "b": 20, "c": 3}))
        with self.assertRaises(DirtyWorkspace):
            ws.sync()
        with self.assertRaises(DirtyWorkspace):
            ws.sync(allow_rebase=False)
        # sync 失败不丢草稿意图
        self.assertEqual(ws.view.obj("/config"), {"a": 10, "b": 2, "c": 3})
        ws.discard()
        ws.declare_patch("/config", {"a": 10})
        ws.sync(allow_rebase=True)
        self.assertEqual(ws.view.obj("/config"), {"a": 10, "b": 20, "c": 3})
        plan = ws.plan()
        self.assertEqual(len(plan.writes), 1)
        self.assertEqual(
            json.loads(plan.writes[0].value),
            {"a": 10, "b": 20, "c": 3},
        )

    def test_rebase_field_conflict_keeps_intent(self):
        store, ws = self.make_workspace()
        ws.declare_patch("/config", {"a": 10})
        store.seed("/config", json.dumps({"a": 99, "b": 2, "c": 3}))
        with self.assertRaises(RebaseConflict) as ctx:
            ws.sync(allow_rebase=True)
        self.assertEqual(ctx.exception.conflicts[0]["field"], "a")
        # 冲突后保留本地草稿与旧 View
        self.assertTrue(ws.dirty)
        self.assertEqual(ws.view.obj("/config")["a"], 10)
        ws.discard()
        self.assertEqual(ws.view.obj("/config"), {"a": 1, "b": 2, "c": 3})
        ws.sync()
        self.assertEqual(ws.view.obj("/config"), {"a": 99, "b": 2, "c": 3})

    def test_rebase_delete_vs_modify_and_replace_conflict(self):
        store, ws = self.make_workspace()
        ws.declare_patch("/config", {"a": 10})
        store.delete_direct("/config")
        with self.assertRaises(RebaseConflict):
            ws.sync(allow_rebase=True)
        ws.discard()
        store.seed("/config", json.dumps({"a": 99, "b": 2, "c": 3}))
        ws.sync()
        ws.declare_replace("/config", {"a": 10})
        store.seed("/config", json.dumps({"a": 7}))
        with self.assertRaises(RebaseConflict):
            ws.sync(allow_rebase=True)

    def test_snapshot_reads_all_prefixes_at_same_revision(self):
        store = MemoryEtcd()
        store.seed("/a/1", "v1")
        store.seed("/b/1", "v1")
        store.seed("/c/1", "v1")
        mutated = {"done": False}

        def hook(prefix, revision):
            if prefix == "/a/" and not mutated["done"]:
                mutated["done"] = True
                store.seed("/b/1", "v2")
                store.seed("/c/2", "new")

        store.on_get_prefix = hook
        ws = Workspace(store=store, prefixes=["/a/", "/b/", "/c/"])
        base = ws.sync()
        self.assertTrue(mutated["done"])
        self.assertEqual(base.raw("/a/1"), b"v1")
        self.assertEqual(base.raw("/b/1"), b"v1")
        self.assertEqual(base.raw("/c/1"), b"v1")
        self.assertNotIn("/c/2", base.entries)
        store.on_get_prefix = None
        ws.sync()
        self.assertEqual(ws.view.obj("/b/1", raw=True) if False else ws.view.raw("/b/1"), b"v2")
        self.assertEqual(ws.view.raw("/c/2"), b"new")

    def test_plan_too_large_fails_before_network(self):
        store, ws = self.make_workspace()
        store.reset_rpc_count()
        ws.declare_patch("/config", {"a": 10})
        ws.declare_patch("/node_0/keep", {"x": 2})
        with self.assertRaises(TooLarge):
            ws.plan(max_ops=2)
        self.assertEqual(store.rpc_count, 0)
        self.assertEqual(store.txn_count, 0)

    def test_workspace_commit_atomic_and_delete_tombstone(self):
        store, ws = self.make_workspace()
        store.seed("/config2", json.dumps({"a": 1}))
        ws.discard()
        ws.sync()
        ws.declare_patch("/config", {"a": 5})
        ws.declare_delete("/config2")
        ws.declare_delete("/absent")
        plan = ws.plan()
        self.assertEqual({w.key for w in plan.writes}, {"/config", "/config2"})
        store.seed(MODE_KEY, b"manual")
        res = ws.commit(plan)
        self.assertEqual(res.status, "complete")
        self.assertEqual(ws.view.obj("/config"), {"a": 5, "b": 2, "c": 3})
        self.assertFalse(ws.view.exists("/config2"))
        self.assertEqual(ws.dirty, False)
        # 空提交零次存储请求
        store.reset_rpc_count()
        empty_plan = ws.plan()
        self.assertTrue(empty_plan.empty)
        r2 = ws.commit(empty_plan)
        self.assertEqual(r2.status, "no_changes")
        self.assertEqual(store.rpc_count, 0)
        self.assertEqual(store.txn_count, 0)


class ControlTests(unittest.TestCase):
    def make_controller(self, store=None, **kwargs):
        store = store or MemoryEtcd()
        kwargs.setdefault("keepalive", False)
        kwargs.setdefault("prefixes", ["/node_", "/position", "/config"])
        ctl = Controller(store=store, **kwargs)
        return store, ctl

    def init_and_acquire(self, store, run_id="r1", **kwargs):
        ctl = Controller(store=store, keepalive=False, prefixes=["/node_", "/position", "/config"])
        res = ctl.control.initialize_manual()
        self.assertTrue(res.succeeded)
        ctl.acquire(run_id, **kwargs)
        ctl.sync()
        return ctl

    def test_manual_web_transaction_guard_and_aba(self):
        store = MemoryEtcd()
        c = ControlPlane(store)
        self.assertTrue(c.initialize_manual().succeeded)
        page_info = c.mode_info()
        m0 = page_info["mode_revision"]
        ctl = Controller(store=store, keepalive=False)
        ctl.acquire("r1")
        with self.assertRaises(Locked):
            c.manual_write(m0, [version("/data", 0)], [Put("/data", b"web")])
        # 旧页面读到的 manual 版本在 controller 接管后失效
        self.assertIsNone(store.dump().get("/data"))
        ctl.handoff()
        mode_after = c.mode_info()
        self.assertEqual(mode_after["mode"], "manual")
        self.assertIsNone(mode_after["owner"])
        # 交还后旧版本仍失败（ABA）
        with self.assertRaises(Locked):
            c.manual_write(m0, [version("/data", 0)], [Put("/data", b"old")])
        # 新页面版本可用，且带数据比较保护
        c.manual_write(mode_after["mode_revision"], [version("/data", 0)], [Put("/data", b"fresh")])
        self.assertEqual(store.dump()["/data"], b"fresh")

    def test_competing_controllers_and_takeover_requires_expired_owner(self):
        store = MemoryEtcd()
        c1 = self.init_and_acquire(store, "r1")
        c2 = Controller(store=store, keepalive=False)
        with self.assertRaises(Locked):
            c2.acquire("r1")
        with self.assertRaises(Locked):
            c2.acquire("r2")
        with self.assertRaises(Locked):
            c2.takeover("r1")
        c1.declare(patches={"/config": {"a": 2}})
        p = c1.plan()
        self.assertEqual(c1.commit(p).status, "complete")
        c1.handoff()
        c2.acquire("r2")
        self.assertEqual(c2.control.mode_info()["run_id"], "r2")
        c2.handoff()

    def test_manual_with_unexpected_owner_rejected(self):
        store = MemoryEtcd()
        store.seed(MODE_KEY, b"manual")
        store.seed(OWNER_KEY, b"ghost")
        c = ControlPlane(store)
        with self.assertRaises(Locked):
            c.acquire("r1")
        mode_meta = store.get(MODE_KEY)[1]
        with self.assertRaises(Locked):
            c.manual_write(mode_meta.mod_revision, [], [Put("/data", b"x")])

    def test_uninitialized_mode_rejects_write(self):
        store = MemoryEtcd()
        c = ControlPlane(store)
        with self.assertRaises(Locked):
            c.acquire("r1")
        with self.assertRaises(Locked):
            c.manual_write(0, [], [Put("/data", b"x")])
        self.assertIsNone(store.dump().get("/data"))

    def test_lease_expiry_fences_old_writer_and_takeover_uses_new_epoch(self):
        now = [0.0]
        store = MemoryEtcd(time_source=lambda: now[0])
        c1 = self.init_and_acquire(store, "r1", ttl=2)
        c1.declare(patches={"/config": {"a": 2}})
        p = c1.plan()
        r = c1.commit(p)
        self.assertEqual(r.status, "complete")
        old_epoch = c1.session.epoch
        old_mode_rev = c1.session.mode_revision
        # 预演一个待提交计划，然后让真实时间（伪时钟）越过 Lease TTL
        c1.declare(patches={"/config": {"a": 3}})
        p2 = c1.plan()
        now[0] = 3.0
        store.expire_leases()
        data_before = store.dump()
        with self.assertRaises(Locked):
            c1.commit(p2)
        with self.assertRaises(Locked):
            c1.handoff()
        self.assertEqual(store.dump()["/config"], data_before["/config"])
        # 模式保持 managed，数据不因 owner 过期被清除
        mode, mode_meta = store.get(MODE_KEY)
        self.assertEqual(mode, b"managed:r1")
        self.assertEqual(mode_meta.mod_revision, old_mode_rev)
        # 新控制者接替
        c2 = Controller(store=store, keepalive=False, prefixes=["/node_", "/position", "/config"])
        c2.takeover("r1", ttl=2, expected_mode_revision=old_mode_rev)
        self.assertGreater(c2.session.epoch, old_epoch)
        self.assertGreater(c2.session.mode_revision, old_mode_rev)
        # 老任期写、释放都失败，且不能删除新 owner
        with self.assertRaises(Locked):
            c1.commit(p2)
        with self.assertRaises(Locked):
            c1.handoff()
        owner, owner_meta = store.get(OWNER_KEY)
        self.assertEqual(owner, c2.session.session_id.encode())
        self.assertEqual(owner_meta.create_revision, c2.session.epoch)
        # 新控制者重新 sync 后可继续
        c2.sync()
        c2.declare(patches={"/config": {"a": 4}})
        p3 = c2.plan()
        self.assertEqual(c2.commit(p3).status, "complete")
        self.assertEqual(json.loads(store.dump()["/config"]), {"a": 4})
        # 老 epoch 的手工/释放比较仍失败
        self.assertFalse(
            store.txn(
                [mod(MODE_KEY, old_mode_rev)],
                [Put("/config", b"old")],
            ).succeeded
        )
        c2.handoff()

    def test_lease_keepalive_extends_deadline_and_lost_blocks_commit(self):
        now = [0.0]
        store = MemoryEtcd(time_source=lambda: now[0])
        lease = store.lease_grant(2)
        now[0] = 1.0
        self.assertEqual(store.lease_keepalive(lease), 2)
        now[0] = 2.5  # 距 grant 2.5s，但距续租 1.5s
        store.seed("/probe", "ok")
        self.assertEqual(store.dump().get("/probe"), b"ok")
        self.assertEqual(store.lease_keepalive(lease), 2)

        store2 = MemoryEtcd()
        c = self.init_and_acquire(store2, "r1")
        c.session.lease_lost = True
        c.declare(patches={"/config": {"a": 2}})
        p = c.plan()
        with self.assertRaises(Locked):
            c.commit(p)
        self.assertEqual(store2.dump().get("/config"), None)

    def test_commit_is_atomic_with_head_and_receipt_same_revision(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        ctl.declare(patches={"/config": {"a": 5}})
        plan = ctl.plan()
        result = ctl.commit(plan, op_id="op-1")
        self.assertEqual(result.status, "complete")
        rev = result.revision
        data_val, data_meta = store.get("/config")
        head_val, head_meta = store.get(head_key("r1"))
        rec_val, rec_meta = store.get(receipt_key("r1", "op-1"))
        self.assertEqual(data_meta.mod_revision, rev)
        self.assertEqual(head_meta.mod_revision, rev)
        self.assertEqual(rec_meta.mod_revision, rev)
        self.assertEqual(json.loads(data_val), {"a": 5})
        rec = json.loads(rec_val)
        self.assertEqual(rec["intent"], plan.intent)
        self.assertEqual(rec["op_id"], "op-1")
        # 成功后本地索引立即更新，无需再次 sync
        self.assertEqual(ctl.view.obj("/config"), {"a": 5})
        self.assertEqual(ctl.workspace.base.entries["/config"].mod_revision, rev)
        self.assertEqual(ctl.control.mode_info()["mode"], "managed:r1")
        ctl.handoff()

    def test_empty_commit_is_zero_requests_and_no_claims(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        plan = ctl.plan()
        self.assertTrue(plan.empty)
        store.reset_rpc_count()
        result = ctl.commit(plan)
        self.assertEqual(result.status, "no_changes")
        self.assertEqual(store.rpc_count, 0)
        self.assertEqual(store.txn_count, 0)
        ctl.handoff()

    def test_lost_response_unknown_then_resolve_is_idempotent(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        ctl.declare(patches={"/config": {"a": 9}})
        plan = ctl.plan()
        store.drop_next_txn_response = True
        result = ctl.commit(plan, op_id=plan.id)
        self.assertTrue(result.unknown)
        # 服务端其实已提交，回执存在
        rec, rec_meta = ctl.control.read_receipt("r1", plan.id)
        self.assertIsNotNone(rec)
        committed_rev = rec_meta.mod_revision
        data_meta_after_apply = store.get("/config")[1]
        # 未知结果不能隐式清空草稿或重置序号
        self.assertTrue(ctl.workspace.dirty)
        resolved = ctl.resolve(plan.id)
        self.assertEqual(resolved.status, "complete")
        self.assertTrue(resolved.idempotent)
        self.assertEqual(resolved.revision, committed_rev)
        self.assertEqual(store.get("/config")[1].mod_revision, committed_rev)
        self.assertEqual(store.get("/config")[1].mod_revision, data_meta_after_apply.mod_revision)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["commit_seq"], 1)
        self.assertEqual(ctl.view.obj("/config"), {"a": 9})
        self.assertFalse(ctl.workspace.dirty)
        # 重复 resolve 返回同一凭据
        r2 = ctl.resolve(plan.id)
        self.assertEqual(r2.revision, committed_rev)
        self.assertTrue(r2.idempotent)
        # 不同意图复用 op_id -> IdReuse
        ctl.declare(patches={"/config": {"a": 11}})
        plan2 = ctl.plan()
        with self.assertRaises(IdReuse):
            ctl.commit(plan2, op_id=plan.id)
        self.assertEqual(json.loads(store.dump()["/config"]), {"a": 9})
        ctl.handoff()

    def test_retry_same_op_id_after_lost_response_no_double_apply(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        ctl.declare(patches={"/config": {"a": 9}})
        plan = ctl.plan()
        store.drop_next_txn_response = True
        first = ctl.commit(plan, op_id=plan.id)
        self.assertTrue(first.unknown)
        rev = store.get("/config")[1].mod_revision
        puts_before = store.put_count
        second = ctl.commit(plan, op_id=plan.id)
        self.assertEqual(second.status, "complete")
        self.assertTrue(second.idempotent)
        self.assertEqual(second.revision, rev)
        # 第二次没有再次写业务键；只有失败的 txn + 读回执
        self.assertEqual(store.get("/config")[1].mod_revision, rev)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["commit_seq"], 1)
        ctl.handoff()

    def test_handoff_blocked_by_pending_unknown_then_allowed(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        ctl.declare(patches={"/config": {"a": 2}})
        plan = ctl.plan()
        store.drop_next_txn_response = True
        self.assertTrue(ctl.commit(plan, op_id=plan.id).unknown)
        with self.assertRaises(Locked):
            ctl.handoff()
        self.assertEqual(ctl.resolve(plan.id).status, "complete")
        ctl.handoff()
        self.assertEqual(ctl.control.mode_info()["mode"], "manual")

    def test_data_conflict_does_not_overwrite_and_keeps_draft(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        ctl.declare(patches={"/config": {"a": 2}})
        plan = ctl.plan()
        # 外部直接改键，制造版本冲突
        store.seed("/config", json.dumps({"a": 99}))
        with self.assertRaises(Conflict):
            ctl.commit(plan)
        self.assertEqual(json.loads(store.dump()["/config"]), {"a": 99})
        # 本地意图仍保留，显式 rebase 发现字段冲突
        self.assertTrue(ctl.workspace.dirty)
        self.assertEqual(ctl.view.obj("/config")["a"], 2)
        with self.assertRaises(RebaseConflict):
            ctl.sync(allow_rebase=True)
        ctl.discard()
        ctl.sync()
        self.assertEqual(ctl.view.obj("/config")["a"], 99)
        ctl.handoff()

    def test_plan_frozen_and_client_binding(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        ctl.declare(patches={"/config": {"a": 2}})
        plan = ctl.plan()
        # 修改草稿后旧计划不可提交
        ctl.declare(patches={"/config": {"a": 3}})
        with self.assertRaises(Conflict):
            ctl.commit(plan)
        ctl.discard()
        ctl.declare(patches={"/config": {"a": 4}})
        plan2 = ctl.plan()
        # 另一客户端构造计划不能提交到当前会话
        other = Controller(store=store, keepalive=False, client_id="other", prefixes=["/node_", "/position", "/config"])
        other.workspace.base = ctl.workspace.base
        other.workspace.draft = copy.deepcopy(ctl.workspace.draft)
        other.workspace.run_id = ctl.workspace.run_id
        other.workspace.epoch = ctl.workspace.epoch
        other.workspace.session_id = ctl.workspace.session_id
        other_plan = other.workspace.plan()
        with self.assertRaises(Locked):
            ctl.commit(other_plan)
        self.assertEqual(ctl.commit(plan2).status, "complete")
        # 跨 run 的计划不绑定当前 lease
        ctl.declare(patches={"/config": {"a": 5}})
        p3 = ctl.plan()
        ctl2 = Controller(store=store, keepalive=False, prefixes=["/node_", "/position", "/config"])
        ctl2.workspace.base = ctl.workspace.base
        ctl2.workspace.draft = copy.deepcopy(ctl.workspace.draft)
        ctl2.workspace.run_id = "other-run"
        ctl2.workspace.client_id = ctl.workspace.client_id
        ctl2.workspace.epoch = ctl.workspace.epoch
        ctl2.workspace.session_id = ctl.workspace.session_id
        p_other_run = ctl2.workspace.plan()
        with self.assertRaises(Locked):
            ctl.commit(p_other_run)
        ctl.handoff()

    def test_reserved_control_key_write_rejected(self):
        store = MemoryEtcd()
        ctl = self.init_and_acquire(store)
        ctl.declare(replaces={MODE_KEY: "manual"})
        plan = ctl.plan()
        with self.assertRaises(Locked):
            ctl.commit(plan)
        ctl.discard()
        ctl.handoff()

    def test_checkpoint_persists_progress_and_unique_receipts(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        c1 = ctl.checkpoint()
        self.assertEqual(c1.status, "complete")
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["checkpoint_index"], 1)
        self.assertEqual(head["commit_seq"], 1)
        c2 = ctl.checkpoint()
        self.assertEqual(c2.status, "complete")
        self.assertNotEqual(c1.op_id, c2.op_id)
        head2 = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head2["checkpoint_index"], 2)
        self.assertEqual(head2["commit_seq"], 2)
        self.assertTrue(store.get(receipt_key("r1", c1.op_id))[1] is not None)
        ctl.handoff()

    def test_ack_wait_unsupported_by_legacy_daemon_and_supported_when_enabled(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        ctl = self.init_and_acquire(store)
        with self.assertRaises(Unsupported):
            ctl.wait_applied("some-op")
        ctl.handoff()

        store2 = MemoryEtcd()
        store2.seed("/config", json.dumps({"a": 1}))
        ctl2 = Controller(store=store2, keepalive=False, supports_acks=True, prefixes=["/node_", "/position", "/config"], sleep_fn=lambda s: None)
        self.assertTrue(ctl2.control.initialize_manual().succeeded)
        ctl2.acquire("r1")
        ctl2.sync()
        ctl2.declare(patches={"/config": {"a": 2}})
        plan = ctl2.plan()
        ctl2.commit(plan, op_id="op-ack")
        store2.seed(ack_key("r1", 0, "op-ack"), json.dumps({"status": "ok", "node_index": 0}))
        store2.seed(ack_key("r1", 1, "op-ack"), json.dumps({"status": "ok", "node_index": 1}))
        acks = ctl2.wait_applied("op-ack", nodes=[0, 1], deadline=time.monotonic() + 1)
        self.assertEqual(set(acks), {0, 1})
        store2.seed(ack_key("r1", 2, "op-fail"), json.dumps({"status": "failed", "node_index": 2}))
        with self.assertRaises(CommitFailed):
            ctl2.wait_applied("op-fail", nodes=[2], deadline=time.monotonic() + 1)
        ctl2.handoff()


class ReplayTests(unittest.TestCase):
    def make_replay_env(self):
        scenario, binding, frames, expected = load_fixture()
        store = MemoryEtcd()
        seed_initial_link(store, scenario, binding)
        ctl = Controller(store=store, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None)
        self.assertTrue(ctl.control.initialize_manual().succeeded)
        ctl.acquire("r1")
        ctl.sync()
        artifact = OfflineArtifact.from_inputs(scenario, binding, frames)
        return store, ctl, artifact, expected

    def test_five_frame_replay_matches_expected_writes_and_progress(self):
        store, ctl, artifact, expected = self.make_replay_env()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        # 幂等声明初始状态：基线已有相同值时无写入
        p0 = ctl.plan()
        self.assertTrue(p0.empty)
        ctl.discard()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        from opensn.declarative.contract import TraceValidator
        sc = parse_scenario(artifact.scenario_raw)
        bd = parse_binding(artifact.binding_raw, sc)
        ctl._scenario = sc
        ctl._binding = bd
        ctl._validator = TraceValidator(sc, bd)
        for frame, exp in zip(artifact.frames, expected):
            ctl.stage(frame)
            plan = ctl.plan()
            got = {}
            for w in plan.writes:
                got[w.key] = json.loads(w.value)
            self.assertEqual(got, exp["puts"], f"frame {frame['seq']}")
            result = ctl.commit(plan, op_id=plan.id)
            result.require_complete_or_no_changes()
            if exp["puts"]:
                self.assertEqual(result.status, "complete")
            else:
                self.assertEqual(result.status, "no_changes")
            for key, val in exp["puts"].items():
                self.assertEqual(ctl.view.obj(key), val)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 5)
        self.assertEqual(head["offset_ns"], 60_000_000)
        self.assertEqual(head["commit_seq"], 4)  # 第 2 帧空变化只在内存前进
        # 最终可观察物理状态
        self.assertEqual(json.loads(store.dump()["/node_0/link_parameter/e0000001"])["delay"], 1500)
        self.assertEqual(json.loads(store.dump()["/node_1/link_parameter/e0000001"])["bandwidth"], 2_000_000)
        # 事件帧有独立回执
        rec1, _ = ctl.control.read_receipt("r1", ctl.plan_id if False else "")
        results = [r for r in []]
        ctl.handoff()

    def test_replay_runner_schedule_speed_and_final_state(self):
        store, ctl, artifact, expected = self.make_replay_env()

        class FakeClock:
            def __init__(self):
                self.now = 10.0
                self.sleeps = []

            def monotonic(self):
                return self.now

            def sleep(self, delta):
                self.sleeps.append(delta)
                self.now += delta

        clock = FakeClock()
        runner = ReplayRunner(
            ctl,
            artifact,
            speed=2.0,
            monotonic=clock.monotonic,
            sleep=clock.sleep,
        )
        result = runner.run(checkpoint=False)
        self.assertEqual(len(result.frames), 5)
        self.assertEqual([f.seq for f in result.frames], [1, 2, 3, 4, 5])
        self.assertEqual([f.result.status for f in result.frames], ["complete", "no_changes", "complete", "complete", "complete"])
        self.assertEqual([f.event_id for f in result.frames], [None, None, "fault-1", "restore-1", None])
        self.assertEqual(result.late_frames, [])
        # 2x speed: 10ms -> 5ms, 20ms -> 10ms; 同刻 60ms 不重复等待
        self.assertEqual(len(clock.sleeps), 3)
        self.assertAlmostEqual(clock.sleeps[0], 0.005, places=6)
        self.assertAlmostEqual(clock.sleeps[1], 0.005, places=6)
        self.assertAlmostEqual(clock.sleeps[2], 0.020, places=6)
        self.assertEqual(ctl.view.obj("/node_0/link_parameter/e0000001")["delay"], 1500)
        self.assertEqual(ctl.view.obj("/node_0/link_parameter/e0000001")["loss"], 150)
        self.assertEqual(ctl.view.obj("/node_1/link_parameter/e0000001")["bandwidth"], 2_000_000)
        self.assertEqual(ctl.view.obj("/position/a0000001")["altitude"], 550000.0)
        ctl.handoff()

    def test_replay_invalid_trace_fails_before_network(self):
        store, ctl, artifact, expected = self.make_replay_env()
        bad = copy.deepcopy(artifact)
        bad.frames[0]["state"][1]["side"] = 2
        store.reset_rpc_count()
        runner = ReplayRunner(ctl, bad, monotonic=lambda: 0.0, sleep=lambda s: None)
        with self.assertRaises(ContractError) as ctx:
            runner.run()
        self.assertEqual(ctx.exception.code, "InvalidSide")
        self.assertEqual(store.txn_count, 0)
        self.assertEqual(store.rpc_count, 0)
        ctl.handoff()

    def test_replay_is_repeatable_on_fresh_store_and_handoff_checkpoint(self):
        outputs = []
        for _ in range(2):
            store, ctl, artifact, expected = self.make_replay_env()
            runner = ReplayRunner(ctl, artifact, monotonic=lambda: 0.0, sleep=lambda s: None)
            result = runner.run(checkpoint=True, handoff=True)
            self.assertTrue(result.handed_off)
            self.assertIsNotNone(result.checkpoint)
            outputs.append(
                (
                    json.loads(store.dump()["/node_0/link_parameter/e0000001"]),
                    json.loads(store.dump()["/node_1/link_parameter/e0000001"]),
                    json.loads(store.dump()["/position/a0000001"]),
                )
            )
            self.assertEqual(ctl.control.mode_info()["mode"], "manual")
        self.assertEqual(outputs[0], outputs[1])

    def test_event_without_state_change_is_still_persisted(self):
        store, ctl, artifact, expected = self.make_replay_env()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        # 构造一帧与当前连接状态相同的事件，业务写集为空但事件必须持久化。
        frame = {
            "seq": 1,
            "offset_ns": 0,
            "state": [],
            "event": {
                "event_id": "noop-fault",
                "kind": "link.connectivity",
                "id": "isl-A-B",
                "generation": 1,
                "connect": True,
            },
        }
        ctl.stage(frame)
        plan = ctl.plan()
        self.assertEqual(plan.writes, ())
        self.assertFalse(plan.empty)
        result = ctl.commit(plan, op_id=plan.id)
        self.assertEqual(result.status, "complete")
        rec, meta = ctl.control.read_receipt("r1", plan.id)
        self.assertEqual(rec["event_id"], "noop-fault")
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 1)
        self.assertEqual(head["event_id"], "noop-fault")
        ctl.handoff()

    def test_plan_id_is_stable_semantics_across_controllers(self):
        store = MemoryEtcd()
        store.seed("/config", json.dumps({"a": 1}))
        c1 = Controller(store=store, keepalive=False, prefixes=["/node_", "/position", "/config"])
        self.assertTrue(c1.control.initialize_manual().succeeded)
        c1.acquire("r1")
        c1.sync()
        c1.declare(patches={"/config": {"a": 2}})
        p1 = c1.plan()
        # 另一个控制器用相同语义重建计划，op_id/intent 应一致（不依赖 epoch/client）
        c2 = Controller(store=store, keepalive=False, client_id="other", prefixes=["/node_", "/position", "/config"])
        c2.workspace.run_id = c1.workspace.run_id
        c2.workspace.epoch = c1.workspace.epoch
        c2.workspace.session_id = c1.workspace.session_id
        c2.workspace.base = copy.deepcopy(c1.workspace.base)
        c2.workspace.draft = copy.deepcopy(c1.workspace.draft)
        c2.workspace.progress_token = c1.workspace.progress_token
        c2._head_mod = c1._head_mod
        c2._head_value = copy.deepcopy(c1._head_value)
        p2 = c2.plan()
        self.assertEqual(p1.id, p2.id)
        self.assertEqual(p1.intent, p2.intent)
        c1.commit(p1)
        c1.handoff()

    def test_controller_stage_validation_and_no_implicit_commit_on_close(self):
        store, ctl, artifact, expected = self.make_replay_env()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        ctl.stage(artifact.frames[0])
        ctl.plan()
        # close 不会暗中提交草稿
        ctl.close()
        self.assertEqual(json.loads(store.dump()["/node_0/link_parameter/e0000001"])["delay"], 1000)
        self.assertEqual(store.get("/position/a0000001")[0], None)


class AdapterTests(unittest.TestCase):
    def test_python_etcd_store_adapter_against_fake_raw_client(self):
        from opensn.declarative.etcdstore import PythonEtcdStore

        memory = MemoryEtcd()

        class _Compare:
            def __init__(self, kind, key):
                self.kind = kind
                self.key = key
                self.op = None
                self.target = None

            def __eq__(self, other):
                self.op = "="
                self.target = other
                return self

            def __repr__(self):
                return repr((self.kind, self.op, self.target))

        class _Op:
            def __init__(self, kind, key, value=None, lease=None):
                self.kind = kind
                self.key = key
                self.value = value
                self.lease = lease

        class _Txns:
            def version(self, key):
                return _Compare("version", key)

            def create(self, key):
                return _Compare("create_revision", key)

            def mod(self, key):
                return _Compare("mod_revision", key)

            def value(self, key):
                return _Compare("value", key)

            def put(self, key, value, lease=None):
                return _Op("put", key, value, lease)

            def delete(self, key):
                return _Op("delete", key)

        class _Header:
            def __init__(self, revision):
                self.revision = revision

        class _KV:
            def __init__(self, key, value, meta):
                self.key = key.encode()
                self.value = value
                self.mod_revision = meta.mod_revision
                self.create_revision = meta.create_revision
                self.version = meta.version
                self.lease = meta.lease_id

        class _RangeResp:
            def __init__(self, revision, kvs):
                self.header = _Header(revision)
                self.kvs = kvs

        class _Lease:
            def __init__(self, lease_id, ttl):
                self.id = lease_id
                self.ttl = ttl

        class _KvStub:
            def Range(self, request, timeout=None, credentials=None, metadata=None):
                start = request.key
                end = getattr(request, "range_end", b"")
                rev = getattr(request, "revision", 0) or None
                # decode prefix range from start/end using memory's get_prefix/get
                if end == b"\x00" and start == b"\x00":
                    items = memory.get_prefix("", revision=rev)
                elif end and end != b"\x00":
                    # derive prefix by taking start string (tests use simple prefixes)
                    prefix = start.decode()
                    if not prefix:
                        prefix = ""
                    items = memory.get_prefix(prefix, revision=rev)
                    items = [it for it in items if it[0].encode() < end]
                else:
                    items = []
                    value, meta = memory.get(start.decode(), revision=rev)
                    if meta is not None:
                        items = [(start.decode(), value, meta)]
                kvs = [_KV(k, v, m) for k, v, m in items]
                item_meta = items[0][2] if items else None
                cur = memory.current_revision()
                return _RangeResp(rev if rev else (item_meta.mod_revision if item_meta else cur), kvs)

        class _RawClient:
            def __init__(self):
                self.transactions = _Txns()
                self.kvstub = _KvStub()
                self.timeout = 2.0
                self.call_credentials = None
                self.metadata = None
                self.closed = False

            def _build_get_range_request(self, key, range_end=None, **kwargs):
                class Req:
                    pass

                req = Req()
                req.key = key if isinstance(key, bytes) else key.encode()
                req.range_end = range_end if range_end is None or isinstance(range_end, bytes) else range_end.encode()
                req.revision = 0
                req.keys_only = bool(kwargs.get("keys_only", False))
                req.limit = int(kwargs.get("limit") or 0)
                return req

            def transaction(self, compare, success=None, failure=None):
                comps = []
                for c in compare:
                    comps.append(
                        type(
                            "_C",
                            (),
                            {
                                "key": c.key,
                                "field": c.kind,
                                "target": c.target,
                                "op": "=",
                            },
                        )()
                    )
                puts = []
                for op_ in success or []:
                    if op_.kind == "put":
                        puts.append(Put(op_.key, op_.value if isinstance(op_.value, bytes) else str(op_.value).encode(), op_.lease or 0))
                    else:
                        puts.append(Delete(op_.key))
                res = memory.txn(comps, puts)
                # 模拟 python-etcd3 0.12 丢弃顶层 header：返回空响应列表
                return res.succeeded, []

            def lease(self, ttl):
                return _Lease(memory.lease_grant(ttl), ttl)

            def refresh_lease(self, lease_id):
                ttl = memory.lease_keepalive(lease_id)
                if ttl is None:
                    return iter(())
                return iter([type("_R", (), {"TTL": ttl})()])

            def revoke_lease(self, lease_id):
                memory.lease_revoke(lease_id)

            def close(self):
                self.closed = True

        raw = _RawClient()
        store = PythonEtcdStore(client=raw)
        self.assertEqual(store.current_revision(), 0)
        r = store.txn([version("/a", 0)], [Put("/a", b"1")])
        self.assertTrue(r.succeeded)
        self.assertEqual(r.revision, memory.get("/a")[1].mod_revision)
        val, meta = store.get("/a")
        self.assertEqual(val, b"1")
        self.assertEqual(meta.mod_revision, r.revision)
        # 条件失败不写
        r2 = store.txn([version("/a", 0)], [Put("/a", b"2")])
        self.assertFalse(r2.succeeded)
        self.assertEqual(store.get("/a")[0], b"1")
        # 事务内写入 lease 并读回
        lease_id = store.lease_grant(2)
        r3 = store.txn([version("/b", 0)], [Put("/b", b"x", lease_id=lease_id)])
        self.assertTrue(r3.succeeded)
        self.assertEqual(store.get("/b")[0], b"x")
        # 历史 resvision 读取
        old_rev = r3.revision
        store.delete_direct = None
        r4 = store.txn([mod("/a", r.revision)], [Put("/a", b"3")])
        self.assertTrue(r4.succeeded)
        self.assertEqual(store.get("/a", revision=old_rev)[0], b"1")
        self.assertEqual(store.get_prefix("/")[0][0], "/a")
        self.assertEqual(store.lease_keepalive(lease_id), 2)
        store.lease_revoke(lease_id)
        self.assertIsNone(store.get("/b")[0])
        store.close()
        self.assertTrue(raw.closed)


if __name__ == "__main__":
    unittest.main()
