import json
import unittest

from opensn import Controller, MemoryEtcd, TooLarge
from opensn.declarative.control import head_key, receipt_key, shard_manifest_key, shard_receipt_key


def make_scenario(n_instances):
    links = [{
        "logical_id": "isl-0-1",
        "generation": 1,
        "endpoints": ["sat-0", "sat-1"],
        "initial": [
            {"connect": True, "delay_us": 1000, "loss_1e4": 0, "rate_Bps": 1000000},
            {"connect": True, "delay_us": 1000, "loss_1e4": 0, "rate_Bps": 1000000},
        ],
    }]
    scenario = {"format": "opensn.example/1", "scenario_id": "shards", "links": links}
    instances = {
        f"sat-{i}": {"instance_id": f"i{i:03d}", "node_index": i % 2}
        for i in range(n_instances)
    }
    binding = {
        "scenario_id": "shards",
        "instances": instances,
        "links": {"isl-0-1": {"link_id": "e1", "generation": 1}},
    }
    return scenario, binding


def position_frame(n_positions):
    state = []
    for i in range(n_positions):
        state.append({
            "kind": "position",
            "id": f"sat-{i}",
            "lat_nrad": 100000000 + i,
            "lon_nrad": 200000000 + i,
            "alt_mm": 550000000 + i,
        })
    return {"seq": 1, "offset_ns": 0, "state": state}


def make_ctl(n_instances, **kwargs):
    scenario, binding = make_scenario(n_instances)
    store = MemoryEtcd()
    store.seed("/node_0/link_parameter/e1", json.dumps({"connect": 1, "delay": 1000, "loss": 0, "bandwidth": 1000000}, sort_keys=True))
    store.seed("/node_1/link_parameter/e1", json.dumps({"connect": 1, "delay": 1000, "loss": 0, "bandwidth": 1000000}, sort_keys=True))
    ctl = Controller(store=store, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None, **kwargs)
    ctl.initialize_manual()
    ctl.acquire("r1")
    ctl.sync()
    ctl.declare(initial_state=scenario, binding=binding)
    return store, ctl


class ShardTests(unittest.TestCase):
    def test_sixty_positions_fit_and_sixty_one_too_large_by_default(self):
        store, ctl = make_ctl(61)
        ctl.stage(position_frame(60))
        plan60 = ctl.plan()
        self.assertFalse(plan60.empty)
        res = ctl.commit(plan60)
        self.assertEqual(res.status, "complete")
        self.assertEqual(json.loads(store.get(head_key("r1"))[0])["seq"], 1)

        store2, ctl2 = make_ctl(61)
        ctl2.stage(position_frame(61))
        with self.assertRaises(TooLarge):
            ctl2.plan()
        self.assertEqual(store2.dump("/position"), {})

    def test_sixty_six_positions_sharded_complete_and_local_versions(self):
        store, ctl = make_ctl(66, allow_shards=True)
        ctl.stage(position_frame(66))
        plan = ctl.plan()
        self.assertGreater(plan.op_count, 120)
        res = ctl.commit(plan, op_id=plan.id)
        self.assertEqual(res.status, "complete")
        self.assertEqual(res.confirmed_parts, (0, 1))
        self.assertEqual(len(store.dump("/position")), 66)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 1)
        self.assertNotIn("pending_shards", head)
        self.assertIsNotNone(ctl.control.read_receipt("r1", plan.id)[0])
        self.assertIsNotNone(store.get(shard_manifest_key("r1", plan.id))[0])
        self.assertIsNotNone(store.get(shard_receipt_key("r1", plan.id, 0))[0])
        self.assertIsNotNone(store.get(shard_receipt_key("r1", plan.id, 1))[0])
        # 本地 Base 的键版本必须与远端实际分片版本一致（不同片可有不同 revision）
        revisions = set()
        for key in store.dump("/position"):
            value, meta = store.get(key)
            entry = ctl.workspace.base.entries[key]
            self.assertEqual(entry.value, value)
            self.assertEqual(entry.mod_revision, meta.mod_revision)
            revisions.add(meta.mod_revision)
        self.assertEqual(len(revisions), 2)

    def test_lost_final_shard_response_resolve_is_idempotent(self):
        store, ctl = make_ctl(66, allow_shards=True)
        ctl.stage(position_frame(66))
        plan = ctl.plan()
        calls = {"n": 0}

        def hook(st, compares, ops):
            calls["n"] += 1
            if calls["n"] == 2:
                st.drop_next_txn_response = True

        store.on_txn_before = hook
        result = ctl.commit(plan, op_id=plan.id)
        self.assertTrue(result.unknown)
        self.assertEqual(result.confirmed_parts, (0,))
        self.assertEqual(result.unknown_parts, (1,))
        self.assertEqual(result.unsent_parts, ())
        store.on_txn_before = None
        txn_before = store.txn_count
        resolved = ctl.resolve(plan.id)
        self.assertEqual(resolved.status, "complete")
        self.assertTrue(resolved.idempotent)
        self.assertEqual(resolved.confirmed_parts, (0, 1))
        # 第二片已实际生效，resolve 直接查回执/head，不再发新事务
        self.assertEqual(store.txn_count, txn_before)
        self.assertEqual(len(store.dump("/position")), 66)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 1)
        self.assertEqual(head["commit_seq"], 1)
        self.assertNotIn("pending_shards", head)

    def test_link_parameter_pairs_are_never_split_across_shards(self):
        store = MemoryEtcd()
        for i in range(10):
            store.seed(f"/node_0/link_parameter/l{i}", json.dumps({"connect": 1, "delay": 1000, "loss": 0, "bandwidth": 1000000}))
            store.seed(f"/node_1/link_parameter/l{i}", json.dumps({"connect": 1, "delay": 1000, "loss": 0, "bandwidth": 1000000}))
        ctl = Controller(store=store, keepalive=False, allow_shards=True, max_txn_ops=8,
                         prefixes=["/node_", "/position"])
        ctl.initialize_manual()
        ctl.acquire("r1", ttl=30)
        ctl.sync()
        for i in range(10):
            ctl.declare_patch(f"/node_0/link_parameter/l{i}", {"delay": 1500 + i})
            ctl.declare_patch(f"/node_1/link_parameter/l{i}", {"delay": 1500 + i})
        plan = ctl.plan()
        self.assertGreater(plan.op_count, 8)
        res = ctl.commit(plan, op_id=plan.id)
        self.assertEqual(res.status, "complete")
        self.assertGreater(len(res.confirmed_parts), 1)
        manifest = json.loads(store.get(shard_manifest_key("r1", plan.id))[0])
        seen = {}
        lid_parts = {}
        for part in manifest["parts"]:
            for write in part["writes"]:
                lid = write["key"].split("/link_parameter/", 1)[1]
                node = write["key"].split("/", 2)[1]
                seen.setdefault(lid, set()).add(node)
                lid_parts.setdefault(lid, set()).add(int(part["index"]))
        self.assertEqual(len(seen), 10)
        self.assertTrue(all(nodes == {"node_0", "node_1"} for nodes in seen.values()))
        self.assertTrue(all(len(parts) == 1 for parts in lid_parts.values()), "paired link parameter sides split across shards")
        ctl.handoff()

    def test_new_controller_resumes_partial_shards_from_manifest(self):
        store, c1 = make_ctl(66, allow_shards=True)
        c1.stage(position_frame(66))
        plan = c1.plan()
        calls = {"n": 0}

        def hook(st, compares, ops):
            calls["n"] += 1
            if calls["n"] == 2:
                st.fail_next_txn_before_apply = True

        store.on_txn_before = hook
        result = c1.commit(plan, op_id=plan.id)
        self.assertTrue(result.unknown)
        self.assertEqual(result.confirmed_parts, (0,))
        self.assertEqual(result.unknown_parts, (1,))
        store.on_txn_before = None
        # 第 2 片尚未生效：head 保留 pending_shards，前 60 个位置已可见
        head_mid = json.loads(store.get(head_key("r1"))[0])
        self.assertIn("pending_shards", head_mid)
        self.assertEqual(head_mid["seq"], 0)
        self.assertEqual(len(store.dump("/position")), 60)
        # 旧控制器失联，新控制器接替并从清单恢复剩余分片
        store.lease_revoke(c1.session.lease_id)
        c2 = Controller(store=store, keepalive=False, prefixes=["/node_", "/position"], sleep_fn=lambda s: None)
        mode_meta = store.get("/opensn/control/v1/mode")[1]
        c2.takeover("r1", expected_mode_revision=mode_meta.mod_revision)
        c2.sync()
        resumed = c2.resolve(plan.id)
        self.assertEqual(resumed.status, "complete")
        self.assertEqual(resumed.confirmed_parts, (0, 1))
        self.assertEqual(len(store.dump("/position")), 66)
        head = json.loads(store.get(head_key("r1"))[0])
        self.assertEqual(head["seq"], 1)
        self.assertEqual(head["commit_seq"], 1)
        self.assertNotIn("pending_shards", head)
        self.assertIsNotNone(c2.control.read_receipt("r1", plan.id)[0])
        c2.handoff()


if __name__ == "__main__":
    unittest.main()
