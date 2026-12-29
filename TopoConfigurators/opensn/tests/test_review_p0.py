import copy
import dataclasses
import json
import unittest
from pathlib import Path

from opensn import (
    Conflict,
    ContractError,
    Controller,
    FrameUpdate,
    IdReuse,
    Locked,
    MemoryEtcd,
    OfflineArtifact,
    ReplayRunner,
    TraceValidator,
    Workspace,
    convert_link_row,
    parse_binding,
    parse_scenario,
    plan_trace,
)
from opensn.declarative.control import MODE_KEY, OWNER_KEY, head_key, receipt_key
from opensn.declarative.contract import load_json, load_trace
from opensn.declarative.workspace import freeze_meta

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "contract_v1"


def fixture():
    scenario = load_json(FIXTURES / "scenario.json")
    binding = load_json(FIXTURES / "binding.json")
    frames = load_trace(FIXTURES / "trace.jsonl")
    expected = load_json(FIXTURES / "expected.json")
    return scenario, binding, frames, expected


def seed_link(store, scenario, binding):
    link = scenario["link"]
    info = binding["links"][link["logical_id"]]
    for side, endpoint in enumerate(link["endpoints"]):
        node_index = binding["instances"][endpoint]["node_index"]
        key = f"/node_{node_index}/link_parameter/{info['link_id']}"
        store.seed(key, json.dumps(convert_link_row(link["initial"][side]), sort_keys=True, separators=(",", ":")))


def replay_env():
    scenario, binding, frames, expected = fixture()
    store = MemoryEtcd()
    seed_link(store, scenario, binding)
    ctl = Controller(store=store, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None)
    ctl.initialize_manual()
    ctl.acquire("r1")
    ctl.sync()
    artifact = OfflineArtifact.from_inputs(scenario, binding, frames)
    return store, ctl, artifact, expected


def commit_frame(ctl, frame, op_id=None):
    ctl.stage(frame)
    plan = ctl.plan()
    result = ctl.commit(plan, op_id=op_id or plan.id)
    result.require_complete_or_no_changes()
    return plan, result


class P01OperationIdentityTests(unittest.TestCase):
    def test_start_stop_start_get_distinct_operation_ids(self):
        store = MemoryEtcd()
        store.seed("/emulation_config", json.dumps({"running": False, "type_config": {}}))
        store.seed("/node_0/instances/i1", json.dumps({"instance_id": "i1", "node_index": 0, "start": False}))
        store.seed("/node_0/links/e1", json.dumps({"link_id": "e1", "node_index": 0, "enable": False}))
        ctl = Controller(store=store, keepalive=False, prefixes=["/emulation_config", "/node_"])
        ctl.initialize_manual()
        ctl.acquire("r1")
        ctl.sync()
        op_ids = []
        for idx, flag in enumerate([True, False, True], start=1):
            ctl.declare_lifecycle(flag)
            plan = ctl.plan()
            result = ctl.commit(plan)
            self.assertEqual(result.status, "complete")
            self.assertFalse(result.idempotent)
            op_ids.append(result.op_id)
            head = json.loads(store.get(head_key("r1"))[0])
            self.assertEqual(head["commit_seq"], idx)
            self.assertEqual(head["last_op_id"], result.op_id)
            remote_cfg = json.loads(store.dump()["/emulation_config"])
            self.assertEqual(remote_cfg["running"], flag)
            self.assertEqual(json.loads(store.dump()["/node_0/instances/i1"])["start"], flag)
            self.assertEqual(json.loads(store.dump()["/node_0/links/e1"])["enable"], flag)
            self.assertEqual(ctl.workspace.view.obj("/emulation_config")["running"], flag)
            self.assertEqual(ctl.workspace.base.obj("/emulation_config")["running"], flag)
        self.assertEqual(len(set(op_ids)), 3)

    def test_lost_response_once_and_superseded_receipt_does_not_overwrite_base(self):
        store = MemoryEtcd()
        store.seed("/emulation_config", json.dumps({"running": False, "type_config": {}}))
        ctl = Controller(store=store, keepalive=False, prefixes=["/emulation_config"])
        ctl.initialize_manual()
        ctl.acquire("r1")
        ctl.sync()

        ctl.declare_lifecycle(True)
        plan_start = ctl.plan()
        res_start = ctl.commit(plan_start, op_id="op-start")
        self.assertEqual(res_start.status, "complete")
        rev_start = res_start.revision
        # 第二次操作：停止
        ctl.declare_lifecycle(False)
        plan_stop = ctl.plan()
        res_stop = ctl.commit(plan_stop, op_id="op-stop")
        self.assertEqual(res_stop.status, "complete")
        self.assertEqual(json.loads(store.dump()["/emulation_config"])["running"], False)
        # 历史回执（op-start）已被 op-stop 取代，用相同内容/显式旧 ID 不得覆盖当前 Base
        ctl.declare_lifecycle(True)
        plan_collide = ctl.plan()
        collide = ctl.commit(plan_collide, op_id="op-start")
        self.assertEqual(collide.status, "complete")
        self.assertTrue(collide.idempotent)
        self.assertTrue(collide.superseded)
        self.assertEqual(collide.revision, rev_start)
        self.assertEqual(json.loads(store.dump()["/emulation_config"])["running"], False)
        self.assertEqual(ctl.workspace.base.obj("/emulation_config")["running"], False)
        ctl.discard()
        self.assertEqual(ctl.workspace.view.obj("/emulation_config")["running"], False)

        # 同一 op_id 不同意图 -> IdReuse
        ctl.declare_lifecycle(True)
        ctl.declare_patch("/emulation_config", {"extra": 1})
        plan_diff = ctl.plan()
        with self.assertRaises(IdReuse):
            ctl.commit(plan_diff, op_id="op-start")
        self.assertEqual(json.loads(store.dump()["/emulation_config"])["running"], False)

    def test_lost_response_retry_same_frozen_plan_applies_once(self):
        store = MemoryEtcd()
        store.seed("/emulation_config", json.dumps({"running": False, "type_config": {}}))
        ctl = Controller(store=store, keepalive=False, prefixes=["/emulation_config"])
        ctl.initialize_manual()
        ctl.acquire("r1")
        ctl.sync()
        ctl.declare_lifecycle(True)
        plan = ctl.plan()
        store.drop_next_txn_response = True
        unknown = ctl.commit(plan, op_id=plan.id)
        self.assertTrue(unknown.unknown)
        rev = store.get(head_key("r1"))[1].mod_revision
        # 未决期间不能提交后续帧/交还
        with self.assertRaises(Locked):
            ctl.handoff()
        resolved = ctl.resolve(plan.id)
        self.assertEqual(resolved.status, "complete")
        self.assertTrue(resolved.idempotent)
        self.assertFalse(resolved.superseded)
        self.assertEqual(resolved.revision, rev)
        self.assertEqual(json.loads(store.dump()["/emulation_config"])["running"], True)
        self.assertEqual(ctl.workspace.base.obj("/emulation_config")["running"], True)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["commit_seq"], 1)


class P02PreviewStagingTests(unittest.TestCase):
    def test_plan_is_preview_only_and_preserves_event_metadata(self):
        store, ctl, artifact, expected = replay_env()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        commit_frame(ctl, artifact.frames[0])
        commit_frame(ctl, artifact.frames[1])  # empty frame -> no_changes
        ctl.stage(artifact.frames[2])
        p1 = ctl.plan()
        p2 = ctl.plan()
        self.assertEqual(p1.id, p2.id)
        self.assertEqual(p1.intent, p2.intent)
        self.assertEqual(p1.integrity, p2.integrity)
        self.assertEqual(p1.meta["seq"], 3)
        self.assertEqual(p1.meta["event_id"], "fault-1")
        self.assertEqual([w.key for w in p1.writes], [w.key for w in p2.writes])
        # 两次预览后事件仍未被消费，提交后 head 为 3
        result = ctl.commit(p1, op_id=p1.id)
        self.assertEqual(result.status, "complete")
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 3)
        self.assertEqual(head["event_id"], "fault-1")
        rec, _ = ctl.control.read_receipt("r1", p1.id)
        self.assertEqual(rec["event_id"], "fault-1")

    def test_discard_rolls_back_staged_frame(self):
        store, ctl, artifact, expected = replay_env()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        ctl.stage(artifact.frames[0])
        ctl.discard()
        # 再次暂存第 1 帧不应 SequenceGap
        ctl.stage(artifact.frames[0])
        plan = ctl.plan()
        self.assertEqual(plan.meta["seq"], 1)
        result = ctl.commit(plan)
        self.assertEqual(result.status, "complete")
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 1)

    def test_uncommitted_event_blocks_next_frame_and_plan_is_tamper_proof(self):
        store, ctl, artifact, expected = replay_env()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        commit_frame(ctl, artifact.frames[0])
        commit_frame(ctl, artifact.frames[1])
        ctl.stage(artifact.frames[2])
        with self.assertRaises(Conflict):
            ctl.stage(artifact.frames[3])
        plan = ctl.plan()
        with self.assertRaises(TypeError):
            plan.meta["seq"] = 50
        with self.assertRaises(TypeError):
            plan.meta["validator_state"]["state"]["expected_seq"] = 50
        forged = dataclasses.replace(plan, meta=freeze_meta({**dict(plan.meta), "seq": 50}))
        with self.assertRaises(Conflict):
            ctl.commit(forged)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 1)  # 第 2 帧为空帧只在内存前进
        # 原冻结计划仍然可提交且 head 不变为 50
        result = ctl.commit(plan, op_id=plan.id)
        self.assertEqual(result.status, "complete")
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 3)

    def test_invalid_frame_leaves_no_partial_state(self):
        scenario, binding, frames, expected = fixture()
        store = MemoryEtcd()
        seed_link(store, scenario, binding)
        ctl = Controller(store=store, keepalive=False, prefixes=["/node_", "/position"])
        ctl.initialize_manual()
        ctl.acquire("r1")
        ctl.sync()
        ctl.declare(initial_state=scenario, binding=binding)
        bad = {
            "seq": 1,
            "offset_ns": 0,
            "state": [
                {"kind": "position", "id": "sat-A", "lat_nrad": 100000000, "lon_nrad": 200000000, "alt_mm": 550000000},
                {"kind": "link", "id": "isl-A-B", "generation": 1, "side": 2, "set": {"delay_us": 1500}},
            ],
        }
        with self.assertRaises(ContractError) as ctx:
            ctl.stage(bad)
        self.assertEqual(ctx.exception.code, "InvalidSide")
        self.assertFalse(ctl.workspace.dirty)
        self.assertEqual(ctl.committed_seq, 0)
        # 正确帧可重试且无残留状态/序号/事件 ID
        plan, result = commit_frame(ctl, frames[0])
        self.assertEqual(result.status, "complete")
        self.assertNotIn("bad", json.dumps(ctl.view.keys("/position")))
        self.assertEqual(ctl.committed_seq, 1)


class P03RecoveryTests(unittest.TestCase):
    def test_takeover_resumes_frame4_without_rewriting_initial_topology(self):
        store, c1, artifact, expected = replay_env()
        c1.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        for frame in artifact.frames[:3]:
            commit_frame(c1, frame)
        self.assertEqual(json.loads(store.get(head_key("r1"))[0])["seq"], 3)
        self.assertEqual(json.loads(store.dump()["/node_0/link_parameter/e0000001"])["connect"], 0)
        self.assertEqual(json.loads(store.dump()["/node_1/link_parameter/e0000001"])["connect"], 0)
        # 旧控制器准备一个第 4 帧计划后失联（租约撤销）
        c1.stage(artifact.frames[3])
        old_plan = c1.plan()
        store.lease_revoke(c1.session.lease_id)
        mode, mode_meta = store.get(MODE_KEY)
        self.assertEqual(mode, b"managed:r1")
        # 新控制器接替并同步
        c2 = Controller(store=store, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None)
        c2.takeover("r1", expected_mode_revision=mode_meta.mod_revision)
        c2.sync()
        self.assertEqual(c2.committed_seq, 3)
        c2.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        self.assertEqual(c2.committed_seq, 3)
        # 初始拓扑声明不应重新写入链路（仍为断链状态）
        self.assertEqual(json.loads(store.dump()["/node_0/link_parameter/e0000001"])["connect"], 0)
        self.assertFalse(c2.workspace.dirty)
        # 重新传入第 1 帧必须被拒绝，且不得提前恢复链路/写回进度
        with self.assertRaises(ContractError) as ctx:
            c2.stage(artifact.frames[0])
        self.assertEqual(ctx.exception.code, "SequenceGap")
        self.assertEqual(json.loads(store.get(head_key("r1"))[0])["seq"], 3)
        self.assertEqual(json.loads(store.dump()["/node_0/link_parameter/e0000001"])["connect"], 0)
        # 接替者从第 4 帧继续，完成第 5 帧
        for frame, exp in zip(artifact.frames[3:], expected[3:]):
            plan, result = commit_frame(c2, frame)
            self.assertEqual(result.status, "complete")
            got = {w.key: json.loads(w.value) for w in plan.writes}
            self.assertEqual(got, exp["puts"])
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 5)
        self.assertEqual(head["offset_ns"], 60_000_000)
        self.assertEqual(json.loads(store.dump()["/node_0/link_parameter/e0000001"])["connect"], 1)
        self.assertEqual(json.loads(store.dump()["/node_1/link_parameter/e0000001"])["bandwidth"], 2_000_000)
        # 故障/恢复各只有一份回执
        receipts = [k for k in store.dump("/opensn/control/v1/runs/r1/receipts/")]
        self.assertEqual(len([r for r in receipts if r.endswith("/fault-1") or "fault-1" in r]), 0)
        event_receipts = []
        for key in receipts:
            rec = json.loads(store.dump()[key])
            if rec.get("event_id") in ("fault-1", "restore-1"):
                event_receipts.append(rec["event_id"])
        self.assertEqual(sorted(event_receipts), ["fault-1", "restore-1"])
        # 旧控制器写入与释放均失败，不得删除新 owner
        with self.assertRaises(Locked):
            c1.commit(old_plan, op_id=old_plan.id)
        c1.discard()
        with self.assertRaises(Locked):
            c1.handoff()
        self.assertEqual(store.get(OWNER_KEY)[0], c2.session.session_id.encode())
        c2.handoff()

    def test_lost_frame3_resolve_then_checkpoint_keeps_head_seq3(self):
        store, ctl, artifact, expected = replay_env()
        ctl.declare(initial_state=artifact.scenario_raw, binding=artifact.binding_raw)
        commit_frame(ctl, artifact.frames[0])
        commit_frame(ctl, artifact.frames[1])
        ctl.stage(artifact.frames[2])
        plan = ctl.plan()
        store.drop_next_txn_response = True
        unknown = ctl.commit(plan, op_id=plan.id)
        self.assertTrue(unknown.unknown)
        resolved = ctl.resolve(plan.id)
        self.assertEqual(resolved.status, "complete")
        self.assertTrue(resolved.idempotent)
        self.assertEqual(ctl.committed_seq, 3)
        self.assertEqual(ctl._memory_progress["seq"], 3)
        chk = ctl.checkpoint()
        self.assertEqual(chk.status, "complete")
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 3)
        self.assertEqual(head["offset_ns"], 20_000_000)
        self.assertEqual(head["event_id"], "fault-1")
        self.assertEqual(head["checkpoint_index"], 1)
        # 检查点后仍可继续第 4 帧
        plan4, result4 = commit_frame(ctl, artifact.frames[3])
        self.assertEqual(result4.status, "complete")
        self.assertEqual(json.loads(store.get(head_key("r1"))[0])["seq"], 4)
        self.assertEqual(json.loads(store.dump()["/node_0/link_parameter/e0000001"])["connect"], 1)

    def test_replay_runner_resumes_skips_history_and_checks_binding(self):
        store, ctl, artifact, expected = replay_env()
        runner = ReplayRunner(ctl, artifact, monotonic=lambda: 0.0, sleep=lambda s: None)
        # 跑到第 3 帧后模拟失联并接替
        runner.run()
        # 上面的 run 已走完 5 帧：另起新环境验证第 3 帧中断接替更贴近验收
        store2, c1, artifact2, _ = replay_env()
        c1.declare(initial_state=artifact2.scenario_raw, binding=artifact2.binding_raw)
        for frame in artifact2.frames[:3]:
            commit_frame(c1, frame)
        store2.lease_revoke(c1.session.lease_id)
        c2 = Controller(store=store2, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None)
        c2.takeover("r1")
        c2.sync()
        runner2 = ReplayRunner(c2, artifact2, monotonic=lambda: 0.0, sleep=lambda s: None)
        result = runner2.run()
        self.assertEqual(result.skipped_frames, [1, 2, 3])
        self.assertEqual([f.seq for f in result.frames], [4, 5])
        head = json.loads(store2.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 5)
        self.assertEqual(json.loads(store2.dump()["/node_1/link_parameter/e0000001"])["bandwidth"], 2_000_000)
        # 绑定不匹配时恢复必须拒绝
        store3, c3, artifact3, _ = replay_env()
        c3.declare(initial_state=artifact3.scenario_raw, binding=artifact3.binding_raw)
        commit_frame(c3, artifact3.frames[0])
        store3.lease_revoke(c3.session.lease_id)
        c4 = Controller(store=store3, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None)
        c4.takeover("r1")
        c4.sync()
        bad_binding = json.loads(json.dumps(artifact3.binding_raw))
        bad_binding["instances"]["sat-A"]["instance_id"] = "a9999999"
        with self.assertRaises(ContractError):
            c4.declare(initial_state=artifact3.scenario_raw, binding=bad_binding)


if __name__ == "__main__":
    unittest.main()
