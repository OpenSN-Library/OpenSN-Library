import copy
import json
import time
import unittest
from pathlib import Path

from opensn import (
    CommitFailed,
    Conflict,
    ContractError,
    Controller,
    EtcdError,
    Locked,
    MemoryEtcd,
    OfflineArtifact,
    ReplayRunner,
    Unsupported,
    Workspace,
    convert_link_row,
    plan_trace,
)
from opensn.declarative.control import MODE_KEY, OWNER_KEY, ack_key, head_key, receipt_key
from opensn.declarative.contract import load_json, load_trace

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "contract_v1"


def fixture():
    return (
        load_json(FIXTURES / "scenario.json"),
        load_json(FIXTURES / "binding.json"),
        load_trace(FIXTURES / "trace.jsonl"),
        load_json(FIXTURES / "expected.json"),
    )


def seed_link(store, scenario, binding):
    link = scenario["link"]
    info = binding["links"][link["logical_id"]]
    for side, endpoint in enumerate(link["endpoints"]):
        node_index = binding["instances"][endpoint]["node_index"]
        key = f"/node_{node_index}/link_parameter/{info['link_id']}"
        store.seed(key, json.dumps(convert_link_row(link["initial"][side]), sort_keys=True, separators=(",", ":")))


def replay_env(**controller_kwargs):
    scenario, binding, frames, expected = fixture()
    store = MemoryEtcd()
    seed_link(store, scenario, binding)
    ctl = Controller(store=store, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None, **controller_kwargs)
    ctl.initialize_manual()
    ctl.acquire("r1")
    ctl.sync()
    artifact = OfflineArtifact.from_inputs(scenario, binding, frames)
    return store, ctl, artifact, expected


def commit_frame(ctl, frame):
    ctl.stage(frame)
    plan = ctl.plan()
    result = ctl.commit(plan, op_id=plan.id)
    result.require_complete_or_no_changes()
    return plan, result


class ReceiptTests(unittest.TestCase):
    def test_cross_host_event_waits_for_all_affected_nodes(self):
        store, ctl, artifact, expected = replay_env(supports_acks=True)
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        commit_frame(ctl, artifact.frames[0])
        commit_frame(ctl, artifact.frames[1])
        plan, result = commit_frame(ctl, artifact.frames[2])
        rec, _ = ctl.control.read_receipt("r1", plan.id)
        self.assertEqual(rec["affected_nodes"], [0, 1])
        self.assertEqual(rec["generation"], 1)
        store.seed(ack_key("r1", 0, plan.id), json.dumps({"op_id": plan.id, "node_index": 0, "status": "ok", "target_generation": 1}))
        with self.assertRaises(CommitFailed):
            ctl.wait_applied(plan.id, deadline=time.monotonic() + 0.02)
        store.seed(ack_key("r1", 1, plan.id), json.dumps({"op_id": plan.id, "node_index": 1, "status": "ok", "target_generation": 1}))
        acks = ctl.wait_applied(plan.id, deadline=time.monotonic() + 1)
        self.assertEqual(set(acks), {0, 1})

    def test_rejects_wrong_generation_wrong_op_and_failed_ack(self):
        store, ctl, artifact, expected = replay_env(supports_acks=True)
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        commit_frame(ctl, artifact.frames[0])
        commit_frame(ctl, artifact.frames[1])
        plan, _ = commit_frame(ctl, artifact.frames[2])
        store.seed(ack_key("r1", 0, plan.id), json.dumps({"op_id": plan.id, "node_index": 0, "status": "ok", "target_generation": 2}))
        with self.assertRaises(CommitFailed):
            ctl.wait_applied(plan.id, deadline=time.monotonic() + 1)
        store.delete_direct(ack_key("r1", 0, plan.id))
        store.seed(ack_key("r1", 0, "wrong-op"), json.dumps({"op_id": "wrong-op", "node_index": 0, "status": "ok", "target_generation": 1}))
        with self.assertRaises(CommitFailed):
            ctl.wait_applied(plan.id, deadline=time.monotonic() + 0.02)
        store.delete_direct(ack_key("r1", 0, "wrong-op"))
        store.seed(ack_key("r1", 0, plan.id), json.dumps({"op_id": plan.id, "node_index": 0, "status": "failed", "target_generation": 1}))
        with self.assertRaises(CommitFailed):
            ctl.wait_applied(plan.id, deadline=time.monotonic() + 1)

    def test_strict_mode_without_consumer_rejects_before_business_write(self):
        store, ctl, artifact, expected = replay_env(strict_acks=True)
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        commit_frame(ctl, artifact.frames[0])
        commit_frame(ctl, artifact.frames[1])
        ctl.stage(artifact.frames[2])
        plan = ctl.plan()
        head_before = store.get(head_key("r1"))[1].mod_revision
        data_before = store.dump("/node_")
        with self.assertRaises(Unsupported):
            ctl.commit(plan, op_id=plan.id)
        self.assertEqual(store.get(head_key("r1"))[1].mod_revision, head_before)
        self.assertEqual(store.dump("/node_"), data_before)
        self.assertIsNone(ctl.control.read_receipt("r1", plan.id)[0])

    def test_replay_wait_acks_unsupported_before_any_commit(self):
        store, ctl, artifact, expected = replay_env(supports_acks=False)
        head_before = store.get(head_key("r1"))[1].mod_revision
        runner = ReplayRunner(ctl, artifact, monotonic=lambda: 0.0, sleep=lambda s: None)
        with self.assertRaises(Unsupported):
            runner.run(wait_acks=True)
        self.assertEqual(store.get(head_key("r1"))[1].mod_revision, head_before)
        self.assertEqual(store.dump("/position"), {})


class SnapshotTests(unittest.TestCase):
    def test_five_one_mib_values_same_prefix_sync(self):
        store = MemoryEtcd()
        payloads = {}
        for i in range(5):
            key = f"/config/blob_{i}"
            text = json.dumps({"index": i, "blob": "x" * (1024 * 1024)})
            payloads[key] = text
            store.seed(key, text)
        ws = Workspace(store=store, prefixes=["/config/"])
        ws.sync()
        for key, text in payloads.items():
            self.assertEqual(ws.base.raw(key), text.encode())
        self.assertEqual(len(ws.base.entries), 5)

    def test_delete_and_recreate_between_pagination_reads(self):
        store = MemoryEtcd()
        store.seed("/config/a", "old-a")
        store.seed("/config/b", "old-b")
        store.seed("/config/c", "old-c")
        mutated = {"done": False}

        def hook(prefix, revision):
            if prefix == "/config/" and not mutated["done"]:
                mutated["done"] = True
                store.delete_direct("/config/b")
                store.seed("/config/b", "new-b")
                store.delete_direct("/config/c")
                store.seed("/config/d", "new-d")

        store.on_get_prefix = hook
        ws = Workspace(store=store, prefixes=["/config/"])
        base = ws.sync()
        self.assertTrue(mutated["done"])
        self.assertEqual(base.raw("/config/a"), b"old-a")
        self.assertEqual(base.raw("/config/b"), b"old-b")
        self.assertEqual(base.raw("/config/c"), b"old-c")
        self.assertNotIn("/config/d", base.entries)
        store.on_get_prefix = None
        ws.sync()
        self.assertEqual(ws.base.raw("/config/b"), b"new-b")
        self.assertNotIn("/config/c", ws.base.entries)
        self.assertEqual(ws.base.raw("/config/d"), b"new-d")

    def test_compaction_discards_partial_and_retries(self):
        class CompactOnce(MemoryEtcd):
            def __init__(self):
                super().__init__()
                self.counter = 0

            def iter_prefix_keys(self, prefix, revision=None, page_limit=128):
                self.counter += 1
                if self.counter == 1:
                    raise EtcdError("required revision has been compacted")
                return super().iter_prefix_keys(prefix, revision, page_limit)

        store = CompactOnce()
        store.seed("/config/a", "1")
        store.seed("/config/b", "2")
        ws = Workspace(store=store, prefixes=["/config/"])
        ws.sync()
        self.assertEqual(ws.base.raw("/config/a"), b"1")
        self.assertEqual(ws.base.raw("/config/b"), b"2")


class HeadSnapshotTests(unittest.TestCase):
    def test_controller_sync_reads_head_at_same_snapshot_revision(self):
        store = MemoryEtcd()
        store.seed("/config/a", "1")
        ctl = Controller(store=store, keepalive=False, prefixes=["/config"])
        ctl.initialize_manual()
        ctl.acquire("r1")
        mutated = {"done": False}

        def hook(prefix, revision):
            if prefix == "/config" and not mutated["done"]:
                mutated["done"] = True
                # 读取数据后、读取 head 前发生更高版本的 head 更新
                store.seed(head_key("r1"), json.dumps({"run": "r1", "seq": 99, "commit_seq": 99}))

        store.on_get_prefix = hook
        ctl.sync()
        store.on_get_prefix = None
        self.assertTrue(mutated["done"])
        # sync 必须读取同一 revision 下的旧 head，而不是较新的 seq=99
        self.assertEqual(ctl._head_value.get("seq"), 0)
        self.assertEqual(ctl._head_version, 1)
        ctl.sync()
        self.assertEqual(ctl._head_value.get("seq"), 99)


class CrossLanguageContractTests(unittest.TestCase):
    def test_int64_and_event_type_unified(self):
        scenario, binding, frames, expected = fixture()
        bad_offset = copy.deepcopy(frames)
        bad_offset[0]["offset_ns"] = 2 ** 63
        with self.assertRaises(ContractError) as ctx:
            plan_trace(scenario, binding, bad_offset)
        self.assertEqual(ctx.exception.code, "TimeOrder")
        bad_event = copy.deepcopy(frames)
        bad_event[0]["event"] = False
        with self.assertRaises(ContractError) as ctx:
            plan_trace(scenario, binding, bad_event)
        self.assertEqual(ctx.exception.code, "InvalidField")

    def test_physical_key_collision_rejected(self):
        scenario, binding, frames, expected = fixture()
        scenario2 = copy.deepcopy(scenario)
        scenario2["links"] = [
            dict(scenario2["link"], logical_id="isl-A-B"),
            dict(scenario2["link"], logical_id="isl-A-B2"),
        ]
        scenario2.pop("link", None)
        binding2 = copy.deepcopy(binding)
        binding2["links"]["isl-A-B2"] = {"link_id": "e0000001", "generation": 1}
        with self.assertRaises(ContractError) as ctx:
            plan_trace(scenario2, binding2, [])
        self.assertEqual(ctx.exception.code, "FieldConflict")

    def test_incremental_validator_does_not_scan_all_links(self):
        links = []
        binding_links = {}
        for i in range(512):
            logical = f"link-{i}"
            links.append({
                "logical_id": logical,
                "generation": 1,
                "endpoints": [f"a-{i}", f"b-{i}"],
                "initial": [
                    {"connect": True, "delay_us": 1000, "loss_1e4": 0, "rate_Bps": 1000000},
                    {"connect": True, "delay_us": 1000, "loss_1e4": 0, "rate_Bps": 1000000},
                ],
            })
            binding_links[logical] = {"link_id": f"e{i}", "generation": 1}
        scenario = {"format": "opensn.example/1", "scenario_id": "perf", "links": links}
        instances = {}
        for i in range(512):
            instances[f"a-{i}"] = {"instance_id": f"a{i}", "node_index": 0}
            instances[f"b-{i}"] = {"instance_id": f"b{i}", "node_index": 1}
        binding = {"scenario_id": "perf", "instances": instances, "links": binding_links}
        frame = {
            "seq": 1,
            "offset_ns": 0,
            "state": [{"kind": "link", "id": "link-100", "generation": 1, "side": 0, "set": {"delay_us": 1500}}],
        }
        scenarios = __import__("opensn.declarative.contract", fromlist=["parse_scenario"]).parse_scenario(scenario)
        bind = __import__("opensn.declarative.contract", fromlist=["parse_binding"]).parse_binding(binding, scenarios)
        validator = __import__("opensn.declarative.contract", fromlist=["TraceValidator"]).TraceValidator(scenarios, bind)
        update = validator.apply(frame)
        self.assertEqual(len(update.puts), 1)
        self.assertLessEqual(validator.rows_copied, 4)
        self.assertLessEqual(validator.rows_compared, 2)


if __name__ == "__main__":
    unittest.main()
