"""Regression tests for fixes made on top of refactor/module_refactor."""

import ipaddress
import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "Standard"))
sys.path.insert(0, str(ROOT / "opensn" / "tests"))

from fake_etcd import FakeEtcd  # noqa: E402

from opensn import OpenSN  # noqa: E402
from opensn.schema.configs import InstanceSpec, LinkSpec  # noqa: E402
from opensn.transport import EtcdTransport, Meta  # noqa: E402


class _Body:
    def compute(self, when):
        self.sublat = 0.1
        self.sublong = 0.2
        self.elevation = 550000.0


EPHEM = types.SimpleNamespace(Date=lambda value: value, readtle=lambda *tle: _Body())
sys.modules.setdefault("ephem", EPHEM)

import main as StandardMain  # noqa: E402


def _node(index, free=10):
    return {
        "node_index": index,
        "free_instance": free,
        "is_master_node": index == 0,
        "l_3_addr_v_4": "",
        "l_3_addr_v_6": "",
        "l_2_addr": "",
        "ns_instance_map": {},
        "ns_link_map": {},
        "node_link_device_info": {},
        "cpu_core": 8,
    }


EMU = {
    "running": True,
    "type_config": {
        "Satellite": {"image": "sat:1", "container_envs": {}, "resource_limit": {"nano_cpu": 1, "memory_byte": 1}},
        "GroundStation": {"image": "gs:1", "container_envs": {}, "resource_limit": {"nano_cpu": 1, "memory_byte": 1}},
    },
}


class _FakeTxns:
    put = staticmethod(lambda key, value: ("put", key, value))
    delete = staticmethod(lambda key: ("delete", key))
    create = staticmethod(lambda key: ("create", key))
    mod = staticmethod(lambda key: ("mod", key))


class _TupleTxnClient:
    """Mimics python-etcd3 0.12: transaction() returns (succeeded, responses)."""

    def __init__(self, succeed=True, revision=42):
        self.transactions = _FakeTxns()
        self.succeed = succeed
        self.revision = revision

    def transaction(self, compare, success, failure):
        return (self.succeed, [])

    def get(self, key):
        return b"value", Meta(key=key, mod_revision=self.revision)


class TestTupleTransactionCompat(unittest.TestCase):
    def test_txn_puts_reads_revision_from_tuple_response(self):
        transport = EtcdTransport(client=_TupleTxnClient(succeed=True, revision=42))
        self.assertEqual(transport.txn_puts([("/a", b"1", None)]), 42)
        self.assertEqual(transport.txn_puts([("/a", b"2", 42)]), 42)

    def test_txn_puts_failure_returns_zero(self):
        transport = EtcdTransport(client=_TupleTxnClient(succeed=False))
        self.assertEqual(transport.txn_puts([("/a", b"1", 7)]), 0)

    def test_txn_deletes_tuple_response(self):
        self.assertTrue(EtcdTransport(client=_TupleTxnClient(succeed=True)).txn_deletes(["/a"]))
        self.assertFalse(EtcdTransport(client=_TupleTxnClient(succeed=False)).txn_deletes(["/a"]))


class TestEnsureLinkAddresses(unittest.TestCase):
    def setUp(self):
        self.fake = FakeEtcd()
        self.fake.seed("/nodes/0", json.dumps(_node(0)))
        self.fake.seed("/emulation_config", json.dumps(EMU))
        self.sn = OpenSN(client=self.fake, watch=False, poll_interval=60)

    def tearDown(self):
        self.sn.close()

    def _deploy(self):
        sats = [
            InstanceSpec("Satellite", extra={"TLE_0": "A", "TLE_1": "B", "TLE_2": "C", "OrbitIndex": str(i), "Area": "0.0.0.0"})
            for i in range(2)
        ]
        gs = InstanceSpec("GroundStation", extra={"latitude": "10", "longitude": "20", "altitude": "100"})
        self.sn.emulation.deploy_topology(
            sats + [gs],
            [
                LinkSpec(0, 1, address_infos=[{}, {}]),
                LinkSpec(0, 2, address_infos=[{}, {}]),
            ],
        )

    def test_setup_assigns_static_vlink_addresses_and_pushes_configs(self):
        self._deploy()
        StandardMain.setup(self.sn)

        links = self.sn.links.list()
        self.assertEqual(len(links), 2)
        subnets = set()
        for link in links:
            a0 = link.address_infos[0].get("IPV4", "")
            a1 = link.address_infos[1].get("IPV4", "")
            self.assertTrue(a0.endswith("/30"), a0)
            self.assertTrue(a1.endswith("/30"), a1)
            self.assertNotEqual(a0.split("/")[0], a1.split("/")[0])
            subnets.add(str(ipaddress.ip_network(a0, strict=False)))
        self.assertEqual(len(subnets), 2, "每条链路应使用独立 /30 子网")

        # 再次执行不应重复分配
        self.assertEqual(StandardMain.ensure_link_addresses(self.sn, StandardMain.AddressPool(self.sn)), 0)

        # 每个已启动实例都收到包含全部链路地址的配置
        configs = {k: json.loads(v) for k, v in self.fake.dump("/instance_config").items() if "/instance_config/" in k}
        self.assertEqual(len(configs), 3)
        for inst in self.sn.instances.started():
            key = f"/instance_config/node_0/{inst.instance_id}"
            self.assertIn(key, configs)
            cfg = configs[key]
            for link in self.sn.links.of(inst):
                self.assertIn(link.link_id, cfg["link_infos"])
                self.assertIn("IPV4", cfg["link_infos"][link.link_id])

    def test_existing_addresses_are_preserved(self):
        sats = [
            InstanceSpec("Satellite", extra={"TLE_0": "A", "TLE_1": "B", "TLE_2": "C", "OrbitIndex": str(i), "Area": "0.0.0.0"})
            for i in range(2)
        ]
        self.sn.emulation.deploy_topology(
            sats,
            [
                LinkSpec(0, 1, address_infos=[{"IPV4": "10.9.0.1/30"}, {"IPV4": "10.9.0.2/30"}]),
            ],
        )
        link = self.sn.links.list()[0]
        self.assertEqual(StandardMain.ensure_link_addresses(self.sn, StandardMain.AddressPool(self.sn)), 0)
        self.assertEqual(link.address_infos[0]["IPV4"], "10.9.0.1/30")
        self.assertEqual(link.address_infos[1]["IPV4"], "10.9.0.2/30")


if __name__ == "__main__":
    unittest.main()
