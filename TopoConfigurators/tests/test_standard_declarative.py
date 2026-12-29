"""Standard 控制器迁移到新版声明式 SDK（StandardSession）的回归测试。"""

import json
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "Standard"))
sys.path.insert(0, str(ROOT))

from opensn import Controller, Locked, MemoryEtcd  # noqa: E402
from opensn.declarative.control import MODE_KEY, OWNER_KEY, head_key  # noqa: E402


class _Body:
    def compute(self, when):
        self.sublat = 0.1
        self.sublong = 0.2
        self.elevation = 550000.0


EPHEM = types.SimpleNamespace(Date=lambda value: value, readtle=lambda *tle: _Body())
sys.modules.setdefault("ephem", EPHEM)

import main as StandardMain  # noqa: E402
from session import StandardSession  # noqa: E402


def node_json(index, free=10):
    return json.dumps({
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
    })


def emu_json():
    return json.dumps({
        "running": True,
        "type_config": {
            "Satellite": {"image": "sat:1", "container_envs": {}, "resource_limit": {"nano_cpu": 1, "memory_byte": 1}},
            "GroundStation": {"image": "gs:1", "container_envs": {}, "resource_limit": {"nano_cpu": 1, "memory_byte": 1}},
        },
    })


def seed_topology(store):
    store.seed("/nodes/0", node_json(0))
    store.seed("/emulation_config", emu_json())
    sat = {
        "instance_id": "sat1", "name": "sat1", "type": "Satellite", "image": "sat:1",
        "extra": {"TLE_0": "A", "TLE_1": "B", "TLE_2": "C", "OrbitIndex": "0", "Area": "1.1.1.1"},
        "device_need": {}, "resource": {"nano_cpu": 1, "memory_byte": 1},
        "node_index": 0,
        "connections": {"e1": {"link_id": "e1", "instance_id": "gs1", "instance_type": "GroundStation", "end_node_index": 0}},
        "start": True,
    }
    gs = {
        "instance_id": "gs1", "name": "gs1", "type": "GroundStation", "image": "gs:1",
        "extra": {"latitude": "10", "longitude": "20", "altitude": "100"},
        "device_need": {}, "resource": {"nano_cpu": 1, "memory_byte": 1},
        "node_index": 0,
        "connections": {"e1": {"link_id": "e1", "instance_id": "sat1", "instance_type": "Satellite", "end_node_index": 0}},
        "start": True,
    }
    store.seed("/node_0/instances/sat1", json.dumps(sat))
    store.seed("/node_0/instances/gs1", json.dumps(gs))
    link = {
        "link_id": "e1", "enable": True,
        "end_infos": [
            {"instance_id": "sat1", "instance_type": "Satellite", "end_node_index": 0},
            {"instance_id": "gs1", "instance_type": "GroundStation", "end_node_index": 0},
        ],
        "type": "vlink",
        "address_infos": [{}, {}],
        "link_index": 1,
        "cross_machine": False,
        "parameter": {},
        "node_index": 0,
        "extra": {},
    }
    store.seed("/node_0/links/e1", json.dumps(link))


class TestStandardDeclarativeSession(unittest.TestCase):
    def test_standard_main_path_uses_managed_controller_and_handoff(self):
        store = MemoryEtcd()
        seed_topology(store)
        # 全新环境 mode 缺失：start 自动显式初始化 manual 并取得 managed 租约
        ctl = Controller(store=store, keepalive=False, allow_shards=True,
                         prefixes=["/nodes", "/emulation_config", "/node_", "/position", "/instance_config/", "/next_link_index"])
        session = StandardSession(controller=ctl, run_id="standard-test", ttl=30, keepalive=False)
        session.start()
        self.assertEqual(store.get(MODE_KEY)[0], b"managed:standard-test")
        owner = store.get(OWNER_KEY)[1]
        self.assertIsNotNone(owner)
        info = ctl.control.mode_info()
        self.assertEqual(info["run_id"], "standard-test")

        pool = StandardMain.AddressPool(session)
        StandardMain.setup(session, pool)
        links = session.links.list()
        self.assertEqual(len(links), 1)
        self.assertTrue(links[0].address_infos[0]["IPV4"].endswith("/30"))
        self.assertTrue(links[0].address_infos[1]["IPV4"].endswith("/30"))
        # setup 已 flush 到 etcd，且容器配置已下发
        raw_link = json.loads(store.dump("/node_0/links/e1")["/node_0/links/e1"])
        self.assertTrue(raw_link["address_infos"][0]["IPV4"].endswith("/30"))
        configs = store.dump("/instance_config")
        self.assertEqual(len(configs), 2)

        steps = session.steps(interval=0.0)
        step = next(steps)
        StandardMain.step_once(session, step, pool)
        step.flush()
        steps.close()
        positions = store.dump("/position")
        self.assertIn("/position/sat1", positions)
        self.assertIn("/position/gs1", positions)
        table = json.loads(store.dump("/node_0/link_parameter/e1")["/node_0/link_parameter/e1"])
        self.assertIn("delay", table)
        self.assertIn("connect", table)
        self.assertEqual(table["bandwidth"], StandardMain.BANDWIDTH_BPS // 8)
        # head 持久化提交进度，本地视图与远端一致
        head = json.loads(store.get(head_key("standard-test"))[0])
        self.assertGreaterEqual(head["commit_seq"], 2)
        self.assertTrue(ctl.workspace.dirty is False)
        session.handoff()
        self.assertEqual(store.get(MODE_KEY)[0], b"manual")
        self.assertIsNone(store.get(OWNER_KEY)[1])
        session.close()

    def test_second_standard_controller_rejected_while_managed(self):
        store = MemoryEtcd()
        seed_topology(store)
        c1 = Controller(store=store, keepalive=False, allow_shards=True)
        s1 = StandardSession(controller=c1, run_id="standard-one", keepalive=False)
        s1.start()
        c2 = Controller(store=store, keepalive=False, allow_shards=True)
        s2 = StandardSession(controller=c2, run_id="standard-two", keepalive=False)
        with self.assertRaises(Locked):
            s2.start()
        s1.handoff()
        self.assertEqual(store.get(MODE_KEY)[0], b"manual")
        s1.close(); s2.close()

    def test_switch_station_stages_atomic_link_rewire(self):
        store = MemoryEtcd()
        store.seed("/nodes/0", node_json(0))
        store.seed("/emulation_config", emu_json())
        # 两个卫星；地面站当前连接 sat-2，但 nearest 会选 sat-1，从而触发换星
        sat_common = {"type": "Satellite", "image": "sat:1", "extra": {"TLE_0": "A", "TLE_1": "B", "TLE_2": "C", "OrbitIndex": "0", "Area": "1.1.1.1"}, "device_need": {}, "resource": {}, "node_index": 0, "start": True}
        store.seed("/node_0/instances/sat-1", json.dumps({**sat_common, "instance_id": "sat-1", "name": "sat-1", "connections": {}}))
        store.seed("/node_0/instances/sat-2", json.dumps({**sat_common, "instance_id": "sat-2", "name": "sat-2", "connections": {"old": {"link_id": "old", "instance_id": "gs1", "instance_type": "GroundStation", "end_node_index": 0}}}))
        store.seed("/node_0/instances/gs1", json.dumps({
            "instance_id": "gs1", "name": "gs1", "type": "GroundStation", "image": "gs:1",
            "extra": {"latitude": "10", "longitude": "20", "altitude": "100"},
            "device_need": {}, "resource": {}, "node_index": 0,
            "connections": {"old": {"link_id": "old", "instance_id": "sat-2", "instance_type": "Satellite", "end_node_index": 0}},
            "start": True,
        }))
        old_link = {
            "link_id": "old", "enable": True,
            "end_infos": [
                {"instance_id": "sat-2", "instance_type": "Satellite", "end_node_index": 0},
                {"instance_id": "gs1", "instance_type": "GroundStation", "end_node_index": 0},
            ],
            "type": "vlink", "address_infos": [{"IPV4": "10.0.0.1/30"}, {"IPV4": "10.0.0.2/30"}],
            "link_index": 1, "cross_machine": False, "parameter": {}, "node_index": 0, "extra": {},
        }
        store.seed("/node_0/links/old", json.dumps(old_link))
        ctl = Controller(store=store, keepalive=False, allow_shards=True,
                         prefixes=["/nodes", "/emulation_config", "/node_", "/position", "/instance_config/", "/next_link_index"])
        session = StandardSession(controller=ctl, run_id="standard-switch", keepalive=False)
        session.start()
        pool = StandardMain.AddressPool(session)
        StandardMain.setup(session, pool)
        station = session.instances.get("gs1")
        target = session.instances.get("sat-1")
        new_link = StandardMain.switch_station(session, station, target, pool)
        session.flush()
        all_links = session.links.list()
        self.assertEqual(len(all_links), 1)
        self.assertEqual(all_links[0].link_id, new_link.link_id)
        self.assertNotIn("/node_0/links/old", store.dump("/node_0"))
        raw_new = json.loads(store.dump("/node_0")[f"/node_0/links/{new_link.link_id}"])
        # 复用旧链路中地面站原侧地址；地址对随端点顺序保持 10.0.0.2 / 10.0.0.1
        self.assertEqual(raw_new["address_infos"][0]["IPV4"], "10.0.0.2/30")
        self.assertEqual(raw_new["address_infos"][1]["IPV4"], "10.0.0.1/30")
        gs = json.loads(store.dump("/node_0/instances/gs1")["/node_0/instances/gs1"])
        self.assertIn(new_link.link_id, gs["connections"])
        self.assertNotIn("old", gs["connections"])
        session.handoff(); session.close()


if __name__ == "__main__":
    unittest.main()
