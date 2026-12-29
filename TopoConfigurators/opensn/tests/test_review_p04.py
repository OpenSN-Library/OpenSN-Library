import json
import threading
import unittest

from opensn import Locked, OpenSN, ValidationError
from opensn.errors import ContractError, Conflict
from opensn.schema.configs import InstanceSpec
from opensn.tests.fake_etcd import FakeEtcd
from opensn.tests.test_provisioning import EMU, node_payload
from opensn.declarative.control import MODE_KEY, OWNER_KEY

MODE = "/opensn/control/v1/mode"
OWNER = "/opensn/control/v1/owner"


class LegacyWriteGuardTests(unittest.TestCase):
    def make_sn(self, mode=None, owner=None):
        fake = FakeEtcd()
        fake.seed("/nodes/0", json.dumps(node_payload(0, 3)))
        fake.seed("/emulation_config", json.dumps(EMU))
        if mode is not None:
            fake.seed(MODE, mode)
        if owner is not None:
            fake.seed(OWNER, owner)
        sn = OpenSN(client=fake, watch=False, poll_interval=60)
        return fake, sn

    def tearDown(self):
        for name in ("sn", "sn2"):
            sn = getattr(self, name, None)
            if sn is not None:
                sn.close()

    def test_legacy_writes_rejected_when_managed_or_owned(self):
        for mode, owner in (("managed:r1", None), ("manual", "ghost"), (None, "ghost")):
            with self.subTest(mode=mode, owner=owner):
                fake, sn = self.make_sn(mode, owner)
                try:
                    with self.assertRaises(Locked):
                        sn.kv.put("/my_state/x", {"a": 1})
                    with self.assertRaises(Locked):
                        with sn.batch() as batch:
                            batch.put("/node_0/instances/new", {"instance_id": "new"})
                    with self.assertRaises(Locked):
                        sn.emulation.deploy_topology([InstanceSpec("TypeA")], [])
                    with self.assertRaises(Locked):
                        sn.emulation.reset()
                    self.assertNotIn("/my_state/x", fake.dump("/"))
                    self.assertNotIn("/node_0/instances/new", fake.dump("/"))
                finally:
                    sn.close()

    def test_manual_mode_allows_app_prefix_and_rejects_reserved(self):
        fake = FakeEtcd()
        fake.seed("/nodes/0", json.dumps(node_payload(0, 3)))
        fake.seed("/emulation_config", json.dumps(EMU))
        fake.seed(MODE, "manual")
        sn = OpenSN(client=fake, watch=False, poll_interval=60)
        self.sn = sn
        sn.kv.put("/my_state/plan", {"step": 1})
        self.assertEqual(sn.kv.get("/my_state/plan"), {"step": 1})
        with self.assertRaises(Locked):
            sn.kv.put("/node_0/instances/x", {"x": 1})
        with self.assertRaises(Locked):
            sn.kv.put("/opensn/control/v1/runs/r1/head", "x")
        with self.assertRaises(Locked):
            sn.kv.delete("/position/a0000001")
        with self.assertRaises(ValidationError):
            sn.kv.put("/other_app/x", {"x": 1})
        with self.assertRaises(ValidationError):
            sn.kv.delete_prefix("/")
        with self.assertRaises(Locked):
            sn.kv.delete_prefix("/node_")
        sn.kv.delete_prefix("/my_state/")
        self.assertIsNone(sn.kv.get("/my_state/plan"))

    def test_legacy_success_still_works_in_manual_mode(self):
        fake, sn = self.make_sn("manual")
        self.sn = sn
        result = sn.emulation.deploy_topology([InstanceSpec("TypeA")], [])
        self.assertEqual(len(result.instances), 1)
        self.assertEqual(json.loads(fake.dump("/nodes/0")["/nodes/0"])["free_instance"], 2)
        sn.emulation.reset()
        self.assertEqual(json.loads(fake.dump("/nodes/0")["/nodes/0"])["free_instance"], 3)

    def test_batches_are_isolated_between_clients(self):
        fake = FakeEtcd()
        fake.seed("/emulation_config", json.dumps(EMU))
        a = OpenSN(client=fake, watch=False, poll_interval=60)
        b = OpenSN(client=fake, watch=False, poll_interval=60)
        try:
            with a.batch() as batch_a:
                batch_a.put_bytes("/my_state/a", b'"a"')
                b.kv.put("/my_state/b", {"b": 1})
                # B 的写操作独立提交，不能落入 A 尚未提交的批次
                self.assertNotIn("/my_state/a", fake.dump("/my_state"))
                self.assertIn("/my_state/b", fake.dump("/my_state"))
            self.assertIn("/my_state/a", fake.dump("/my_state"))
            self.assertIn("/my_state/b", fake.dump("/my_state"))
            self.assertEqual(b.kv.get("/my_state/b"), {"b": 1})
        finally:
            a.close()
            b.close()

    def test_explicit_zero_capacity_node_rejected(self):
        fake = FakeEtcd()
        fake.seed("/nodes/0", json.dumps(node_payload(0, 0)))
        fake.seed("/emulation_config", json.dumps(EMU))
        sn = OpenSN(client=fake, watch=False, poll_interval=60)
        self.sn = sn
        with self.assertRaises(ValidationError):
            sn.emulation.deploy_topology([InstanceSpec("TypeA", node_index=0)], [])
        self.assertEqual(
            [k for k in fake.dump("/node_") if "/instances/" in k], []
        )

    def test_competing_deploy_last_slot_accepts_at_most_one(self):
        fake = FakeEtcd()
        fake.seed("/nodes/0", json.dumps(node_payload(0, 1)))
        fake.seed("/emulation_config", json.dumps(EMU))
        sn1 = OpenSN(client=fake, watch=False, poll_interval=60)
        sn2 = OpenSN(client=fake, watch=False, poll_interval=60)
        barrier = threading.Barrier(2)
        outcomes = []
        lock = threading.Lock()

        def worker(sn):
            barrier.wait()
            try:
                sn.emulation.deploy_topology([InstanceSpec("TypeA")], [])
                out = "ok"
            except Exception as exc:  # Conflict / ValidationError
                out = type(exc).__name__
            with lock:
                outcomes.append(out)

        t1 = threading.Thread(target=worker, args=(sn1,))
        t2 = threading.Thread(target=worker, args=(sn2,))
        t1.start(); t2.start(); t1.join(); t2.join()
        try:
            self.assertEqual(outcomes.count("ok"), 1, outcomes)
            instances = [k for k in fake.dump("/node_") if "/instances/" in k]
            self.assertEqual(len(instances), 1)
            node = json.loads(fake.dump("/nodes/0")["/nodes/0"])
            self.assertEqual(node["free_instance"], 0)
        finally:
            sn1.close(); sn2.close()

    def test_instance_start_method_and_json_field(self):
        fake, sn = self.make_sn("manual")
        self.sn = sn
        result = sn.emulation.deploy_topology([InstanceSpec("TypeA")], [])
        inst = sn.instances.get(result.instances[0].instance_id)
        self.assertFalse(bool(inst.start))
        self.assertTrue(callable(inst.start))
        inst.start()
        self.assertTrue(bool(inst.start))
        self.assertTrue(inst.start == True)
        self.assertTrue(sn.instances.started())
        raw = json.loads(fake.dump("/node_")[f"/node_0/instances/{inst.instance_id}"])
        self.assertTrue(raw["start"])
        inst.stop()
        self.assertFalse(sn.instances.started())
        raw = json.loads(fake.dump("/node_")[f"/node_0/instances/{inst.instance_id}"])
        self.assertFalse(raw["start"])


if __name__ == "__main__":
    unittest.main()
