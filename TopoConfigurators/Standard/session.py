"""Standard 控制器的新版声明式 SDK 适配层。

用 `Controller + Workspace` 持有实验控制权，把原本直接的 legacy 写操作
（位置、链路参数、地址、容器配置、建链/删链）暂存进本地草稿，按步骤或显式
`flush()` 形成差异计划并原子提交；读操作来自同一份本地 View，循环内不访问
网络。对 Standard 主策略保留与旧 `OpenSN` 相同的读取/写入对象接口，便于
`setup/step_once/AddressPool/container_config` 直接复用。
"""

from __future__ import annotations

import json
import os
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

from opensn import Controller, Locked, MemoryEtcd, Position, encode_value
from opensn.declarative.control import ControlPlane
from opensn.declarative.etcdstore import PythonEtcdStore
from opensn.declarative.workspace import decode_value
from opensn.errors import NotFound, ValidationError
from opensn.schema.entities import EmulationConfig, EndInfo, Instance, Link, Node
from opensn.schema.units import bandwidth_bytes, delay_us, loss_raw


def _new_id() -> str:
    return uuid.uuid4().hex[:8]


def _loads(raw: Optional[bytes], default=None):
    if raw is None:
        return default
    return decode_value(raw, default)


class InstanceView:
    def __init__(self, session: "StandardSession", raw: Dict[str, Any]):
        self._session = session
        self._raw = dict(raw)
        self._parsed = Instance.from_json(raw)
        self.instance_id = self._parsed.instance_id
        self.name = self._parsed.name
        self.type = self._parsed.type
        self.image = self._parsed.image
        self.extra = self._parsed.extra
        self.device_need = self._parsed.device_need
        self.resource = self._parsed.resource
        self.node_index = self._parsed.node_index
        self.connections = self._parsed.connections
        self.start = self._parsed.start

    def connected_to(self, other) -> bool:
        return any(conn.instance_id == other.instance_id for conn in self.connections.values())

    def push_config(self, content) -> None:
        self._session.stage_instance_config(self, content)

    def _require_ctx(self):
        raise ValidationError("instance", self.instance_id, "managed Standard view")

    def __getattr__(self, name):
        return getattr(self._parsed, name)


class _Link:
    def __init__(self, session: "StandardSession", data: Dict[str, Any], records: List[Tuple[str, int, Dict[str, Any]]]):
        self._session = session
        self._data = dict(data)
        self._records = records
        self.link_id = str(data.get("link_id", ""))
        self.enable = bool(data.get("enable", False))
        self.end_infos = [EndInfo.from_json(e) for e in (data.get("end_infos") or [{}, {}])]
        self.type = str(data.get("type", "") or "")
        self.address_infos = [dict(a or {}) for a in (data.get("address_infos") or [{}, {}])]
        self.link_index = int(data.get("link_index", 0) or 0)
        self.cross_machine = bool(data.get("cross_machine", False))
        self.parameter = {k: int(v) for k, v in (data.get("parameter") or {}).items()}
        self.node_index = int(data.get("node_index", -1) or -1)
        self.extra = {k: str(v) for k, v in (data.get("extra") or {}).items()}

    @property
    def endpoints(self):
        return (
            self._session.instances.get(self.end_infos[0].instance_id),
            self._session.instances.get(self.end_infos[1].instance_id),
        )

    @property
    def addresses(self) -> Dict[str, str]:
        out = {}
        for end, addr in zip(self.end_infos, self.address_infos):
            if addr and "IPV4" in addr:
                out[end.instance_id] = addr["IPV4"]
        return out

    def update(self, **fields) -> None:
        allowed = {"enable", "type", "address_infos", "extra", "parameter"}
        bad = set(fields) - allowed
        if bad:
            raise ValidationError("fields", sorted(bad), f"editable fields: {sorted(allowed)}; topology changes use remove/create")
        if "address_infos" in fields and len(fields["address_infos"] or []) != 2:
            raise ValidationError("address_infos", fields["address_infos"], "must be a 2-element array")
        self._session.stage_link_update(self, fields)
        for name, value in fields.items():
            setattr(self, name, value)

    def remove(self) -> None:
        self._session.stage_link_remove(self)

    def set(self, delay_s=None, loss_ratio=None, bandwidth_bps=None, connect=None, side=None) -> None:
        self._session.stage_link_parameters(
            self,
            delay_s=delay_s,
            loss_ratio=loss_ratio,
            bandwidth_bps=bandwidth_bps,
            connect=connect,
            side=side,
        )

    def set_raw(self, parameter: Dict[str, int], side=None) -> None:
        table = {}
        for key, value in (parameter or {}).items():
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValidationError("link_parameter", (key, value), "values must be integers")
            table[str(key)] = int(value)
        for node_index in self._node_indexes(side):
            self._session.workspace.declare_replace(
                f"/node_{node_index}/link_parameter/{self.link_id}", table
            )

    def _node_indexes(self, side=None) -> List[int]:
        if side is None:
            return sorted({int(end.end_node_index) for end in self.end_infos})
        if side not in (0, 1):
            raise ValidationError("side", side, "must be 0 or 1 (link endpoint)")
        return [int(self.end_infos[side].end_node_index)]

    def get_parameters(self, side=None) -> Dict[str, int]:
        node_index = self._node_indexes(side)[0]
        raw = self._session.workspace.view.obj(f"/node_{node_index}/link_parameter/{self.link_id}")
        return {k: int(v) for k, v in (raw or {}).items()}

    def remove_parameter(self, side=None) -> None:
        for node_index in self._node_indexes(side):
            self._session.workspace.declare_delete(f"/node_{node_index}/link_parameter/{self.link_id}")


class _Nodes:
    def __init__(self, session: "StandardSession"):
        self._session = session

    def list(self) -> List[Node]:
        out = []
        for key in self._session.workspace.view.keys("/nodes/"):
            raw = self._session.workspace.view.obj(key) or {}
            try:
                out.append(Node.from_json(raw))
            except Exception:
                continue
        return out

    def get(self, node_index: int) -> Node:
        raw = self._session.workspace.view.obj(f"/nodes/{int(node_index)}")
        if raw is None:
            raise NotFound("node", f"/nodes/{int(node_index)}")
        return Node.from_json(raw)


class _Instances:
    def __init__(self, session: "StandardSession"):
        self._session = session

    def _scan(self) -> List[InstanceView]:
        out = []
        for key in self._session.workspace.view.keys("/node_"):
            if "/instances/" not in key:
                continue
            raw = self._session.workspace.view.obj(key)
            if not isinstance(raw, dict):
                continue
            try:
                out.append(InstanceView(self._session, raw))
            except Exception:
                continue
        return out

    def list(self) -> List[InstanceView]:
        return self._scan()

    def of_node(self, node_index: int) -> List[InstanceView]:
        return [inst for inst in self._scan() if inst.node_index == int(node_index)]

    def of_type(self, type_name: str) -> List[InstanceView]:
        return [inst for inst in self._scan() if inst.type == type_name]

    def started(self) -> List[InstanceView]:
        return [inst for inst in self._scan() if bool(inst.start)]

    def get(self, instance_id: str) -> InstanceView:
        matches = [inst for inst in self._scan() if inst.instance_id == instance_id]
        if not matches:
            raise NotFound("instance", instance_id)
        if len(matches) > 1:
            raise ValidationError("instance_id", instance_id, "duplicate id on multiple nodes")
        return matches[0]


class _Links:
    def __init__(self, session: "StandardSession"):
        self._session = session

    def _records(self) -> Dict[str, List[Tuple[str, int, Dict[str, Any]]]]:
        grouped: Dict[str, List[Tuple[str, int, Dict[str, Any]]]] = {}
        for key in self._session.workspace.view.keys("/node_"):
            if "/links/" not in key:
                continue
            raw = self._session.workspace.view.obj(key)
            if not isinstance(raw, dict):
                continue
            link_id = raw.get("link_id") or key.rsplit("/", 1)[-1]
            grouped.setdefault(str(link_id), []).append((key, int(raw.get("node_index", -1)), raw))
        return grouped

    def _merge(self, link_id: str, records: List[Tuple[str, int, Dict[str, Any]]]) -> _Link:
        records = sorted(records, key=lambda item: item[1])
        data = dict(records[0][2])
        data["cross_machine"] = len({node for _k, node, _r in records}) > 1
        return _Link(self._session, data, records)

    def list(self) -> List[_Link]:
        return [self._merge(link_id, records) for link_id, records in self._records().items()]

    def get(self, link_id: str) -> _Link:
        records = self._records().get(link_id)
        if not records:
            raise NotFound("link", link_id)
        return self._merge(link_id, records)

    def of(self, inst) -> List[_Link]:
        return [link for link in self.list() if any(end.instance_id == inst.instance_id for end in link.end_infos)]

    def active(self) -> List[_Link]:
        return [link for link in self.list() if link.enable]

    def between(self, a, b) -> Optional[_Link]:
        for link in self.of(a):
            ids = {end.instance_id for end in link.end_infos}
            if b.instance_id in ids and len(ids) >= 2:
                return link
        return None

    def create(
        self,
        a,
        b,
        type: str = "vlink",
        address_infos=None,
        init_parameter=None,
        extra=None,
        enable=None,
    ) -> _Link:
        return self._session.stage_link_create(
            a,
            b,
            link_type=type,
            address_infos=address_infos,
            init_parameter=init_parameter,
            extra=extra,
            enable=enable,
        )


class _Emulation:
    def __init__(self, session: "StandardSession"):
        self._session = session

    def _config(self) -> EmulationConfig:
        raw = self._session.workspace.view.obj("/emulation_config")
        return EmulationConfig.from_json(raw or {})

    def status(self) -> bool:
        return bool(self._config().running)

    def wait_running(self, expect: bool = True, timeout: float = 60.0) -> bool:
        deadline = time.monotonic() + float(timeout)
        while time.monotonic() < deadline:
            raw = self._session.ctl.store.get("/emulation_config")[0]
            if raw is not None:
                try:
                    value = json.loads(raw.decode("utf-8")).get("running")
                except Exception:
                    value = None
                if bool(value) == bool(expect):
                    self._session.ctl.sync()
                    return True
            time.sleep(0.2)
        raise NotFound("emulation_config", "/emulation_config")


class _StepPositions:
    def __init__(self, session: "StandardSession"):
        self._session = session

    def set(self, instance, position) -> None:
        instance_id = getattr(instance, "instance_id", instance)
        if hasattr(position, "to_dict"):
            payload = position.to_dict()
        elif isinstance(position, dict):
            payload = position
        else:
            payload = {
                "latitude": float(position.latitude),
                "longitude": float(position.longitude),
                "altitude": float(position.altitude),
            }
        self._session._ensure_capacity([f"/position/{instance_id}"])
        self._session.workspace.declare_replace(f"/position/{instance_id}", payload)


class _Step:
    def __init__(self, session: "StandardSession", interval: float):
        self._session = session
        self.interval = interval
        self.now = time.time()
        self.positions = _StepPositions(session)
        self.instances = session.instances
        self.links = session.links

    def flush(self):
        return self._session.flush()


class _Steps:
    def __init__(self, session: "StandardSession", interval: float):
        self._session = session
        self._interval = float(interval)
        self._pending: Optional[_Step] = None
        self._closed = False
        self._next_at = time.monotonic()

    def __iter__(self):
        return self

    def __next__(self) -> _Step:
        if self._closed:
            raise StopIteration
        if self._pending is not None:
            # 与旧 Step 循环一致：进入下一轮前提交上一步产生的草稿。
            self._session.flush()
            self._pending = None
            self._next_at += self._interval
            delay = self._next_at - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            else:
                self._next_at = time.monotonic()
        step = _Step(self._session, self._interval)
        self._pending = step
        return step

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        if self._pending is not None:
            self._session.flush()
            self._pending = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


class StandardSession:
    """把 Standard 的旧对象接口映射到新版声明式 Controller/Workspace。"""

    def __init__(
        self,
        controller: Optional[Controller] = None,
        *,
        endpoints=None,
        client=None,
        run_id: Optional[str] = None,
        ttl: int = 15,
        keepalive: bool = True,
        allow_shards: bool = True,
        auto_start: bool = False,
    ):
        if controller is not None:
            self.ctl = controller
            self._owned_controller = False
        else:
            store = PythonEtcdStore(endpoints=endpoints, client=client)
            self.ctl = Controller(
                store=store,
                run_id="",
                ttl=int(ttl),
                keepalive=keepalive,
                prefixes=["/nodes", "/emulation_config", "/node_", "/position", "/instance_config/", "/next_link_index"],
                allow_shards=allow_shards,
            )
            self._owned_controller = True
        self.run_id = run_id if run_id is not None else os.getenv("OPENSN_RUN_ID") or f"standard-{uuid.uuid4().hex[:6]}"
        self.ttl = int(ttl)
        self.keepalive = bool(keepalive)
        self.workspace = self.ctl.workspace
        self.nodes = _Nodes(self)
        self.instances = _Instances(self)
        self.links = _Links(self)
        self.emulation = _Emulation(self)
        self._started = False
        self._handed_off = False
        # 单事务预算（保留控制面比较/回执开销余量）：草稿键数约 2 操作/键
        self.max_stage_keys = int(os.getenv("OPENSN_STANDARD_STAGE_KEYS", "55"))
        if auto_start:
            self.start()

    @classmethod
    def from_env(cls, **kwargs) -> "StandardSession":
        return cls(endpoints=None, **kwargs)

    @property
    def view(self):
        return self.workspace.view

    def start(self) -> "StandardSession":
        if self._started:
            return self
        info = self.ctl.control.mode_info()
        mode = info.get("mode")
        if mode is None:
            self.ctl.initialize_manual()
            info = self.ctl.control.mode_info()
            mode = info.get("mode")
        if self.ctl.session is not None:
            self.run_id = self.ctl.session.run_id
            self._started = True
            if self.workspace.base is None:
                self.ctl.sync()
            return self
        if mode == "manual":
            if info.get("owner") is not None:
                raise Locked("manual mode has an unexpected owner; recovery required")
            self.ctl.run_id = self.run_id
            self.ctl.acquire(self.run_id, ttl=self.ttl, keepalive=self.keepalive)
        elif mode == f"managed:{self.run_id}":
            if info.get("owner") is not None:
                raise Locked(f"run {self.run_id!r} is already managed by a live controller")
            self.ctl.takeover(self.run_id, ttl=self.ttl, keepalive=self.keepalive, expected_mode_revision=info.get("mode_revision"))
        else:
            raise Locked(f"environment is {mode!r}, cannot start Standard controller")
        self.ctl.sync()
        self._started = True
        self._handed_off = False
        return self

    def wait_ready(self, timeout: float = 30.0, nodes: int = 1) -> None:
        if not self._started:
            self.start()
        deadline = time.monotonic() + float(timeout)
        last_error = None
        while time.monotonic() < deadline:
            try:
                self.ctl.sync()
                if len(self.nodes.list()) >= int(nodes):
                    return
            except Exception as exc:
                last_error = exc
            time.sleep(0.2)
        raise TimeoutError(f"platform not ready: {last_error}" if last_error else "platform not ready")

    def steps(self, interval: float = 5.0) -> _Steps:
        if not self._started:
            self.start()
        return _Steps(self, interval)

    def _ensure_capacity(self, keys) -> None:
        keys = set(keys)
        if not keys:
            return
        new_count = sum(1 for key in keys if key not in self.workspace.draft.entries)
        if self.workspace.dirty and len(self.workspace.draft.entries) + new_count > self.max_stage_keys:
            self.flush()

    def flush(self):
        if not self.workspace.dirty:
            return None
        plan = self.ctl.plan()
        result = self.ctl.commit(plan, op_id=plan.id)
        if result.unknown:
            result = self.ctl.resolve(plan.id)
        result.require_complete_or_no_changes()
        return result

    def handoff(self):
        if not self._started:
            return None
        if self.ctl.session is not None:
            try:
                self.flush()
            except Exception:
                raise
            result = self.ctl.handoff()
            self._handed_off = True
            return result
        return None

    def close(self) -> None:
        if self._owned_controller:
            self.ctl.close()

    def __enter__(self) -> "StandardSession":
        self.start()
        return self

    def __exit__(self, exc_type, exc, tb):
        if exc_type is None and self._started:
            try:
                self.handoff()
            except Exception:
                pass
        self.close()

    # ---- 草稿写操作 ----
    def stage_instance_config(self, inst: InstanceView, content) -> None:
        key = f"/instance_config/node_{int(inst.node_index)}/{inst.instance_id}"
        self._ensure_capacity([key])
        self.workspace.declare_replace(key, content)

    def stage_link_update(self, link: _Link, fields: Dict[str, Any]) -> None:
        if not link._records:
            raise NotFound("link", link.link_id)
        self._ensure_capacity([record_key for record_key, _n, _r in link._records])
        for record_key, _node_index, raw in link._records:
            patch = dict(fields)
            # 顶层单条记录的 node_index 不被公共字段覆盖
            if "node_index" in patch:
                patch.pop("node_index")
            self.workspace.declare_patch(record_key, patch)

    def stage_link_parameters(
        self,
        link: _Link,
        *,
        delay_s=None,
        loss_ratio=None,
        bandwidth_bps=None,
        connect=None,
        side=None,
    ) -> None:
        node_indexes = link._node_indexes(side)
        self._ensure_capacity([f"/node_{node_index}/link_parameter/{link.link_id}" for node_index in node_indexes])
        for node_index in node_indexes:
            key = f"/node_{node_index}/link_parameter/{link.link_id}"
            raw = self.workspace.view.obj(key)
            if raw is None:
                raw = dict(link.parameter or {})
            table = {str(k): int(v) for k, v in raw.items()}
            if delay_s is not None:
                table["delay"] = delay_us(delay_s)
            if loss_ratio is not None:
                table["loss"] = loss_raw(loss_ratio)
            if bandwidth_bps is not None:
                table["bandwidth"] = bandwidth_bytes(bandwidth_bps)
            if connect is not None:
                table["connect"] = 1 if connect else 0
            for name, value in table.items():
                if isinstance(value, bool) or not isinstance(value, int):
                    raise ValidationError("link_parameter", (name, value), "values must be integers")
            self.workspace.declare_replace(key, table)

    def stage_link_remove(self, link: _Link) -> None:
        if not link._records:
            raise NotFound("link", link.link_id)
        keys = []
        for record_key, node_index, _raw in link._records:
            keys.extend([record_key, f"/node_{node_index}/link_parameter/{link.link_id}"])
        for end in link.end_infos:
            keys.append(f"/node_{int(end.end_node_index)}/instances/{end.instance_id}")
        self._ensure_capacity(keys)
        for record_key, node_index, _raw in link._records:
            self.workspace.declare_delete(record_key)
            self.workspace.declare_delete(f"/node_{node_index}/link_parameter/{link.link_id}")
        for end in link.end_infos:
            inst_key = f"/node_{int(end.end_node_index)}/instances/{end.instance_id}"
            raw = self.workspace.view.obj(inst_key)
            if not isinstance(raw, dict):
                continue
            connections = dict(raw.get("connections") or {})
            if link.link_id in connections:
                del connections[link.link_id]
                self.workspace.declare_patch(inst_key, {"connections": connections})

    def _alloc_link_index(self) -> int:
        raw = self.workspace.view.raw("/next_link_index")
        if raw is None:
            start = 1
        else:
            try:
                start = int(raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw)
            except Exception:
                start = 1
        self.workspace.declare_replace("/next_link_index", str(start + 1))
        return start

    def stage_link_create(
        self,
        a: InstanceView,
        b: InstanceView,
        *,
        link_type: str = "vlink",
        address_infos=None,
        init_parameter=None,
        extra=None,
        enable=None,
    ) -> _Link:
        if not link_type:
            raise ValidationError("type", link_type, "link type must not be empty")
        emu_raw = self.workspace.view.obj("/emulation_config") or {}
        running = bool(emu_raw.get("running", False))
        if address_infos is None:
            address_infos = [{}, {}]
        if len(address_infos) != 2:
            raise ValidationError("address_infos", address_infos, "must be a 2-element array")
        link_id = _new_id()
        cross = int(a.node_index) != int(b.node_index)
        planned_keys = ["/next_link_index"]
        planned_keys.append(f"/node_{int(a.node_index)}/links/{link_id}")
        if cross:
            planned_keys.append(f"/node_{int(b.node_index)}/links/{link_id}")
        planned_keys.extend([
            f"/node_{int(a.node_index)}/instances/{a.instance_id}",
            f"/node_{int(b.node_index)}/instances/{b.instance_id}",
        ])
        self._ensure_capacity(planned_keys)
        link_index = self._alloc_link_index()
        end_infos = [
            {"instance_id": a.instance_id, "instance_type": a.type, "end_node_index": int(a.node_index)},
            {"instance_id": b.instance_id, "instance_type": b.type, "end_node_index": int(b.node_index)},
        ]
        record = {
            "link_id": link_id,
            "enable": running if enable is None else bool(enable),
            "end_infos": end_infos,
            "type": link_type,
            "address_infos": [dict(address_infos[0] or {}), dict(address_infos[1] or {})],
            "link_index": int(link_index),
            "cross_machine": cross,
            "parameter": {k: int(v) for k, v in (init_parameter or {}).items()},
            "node_index": int(a.node_index),
            "extra": {k: str(v) for k, v in (extra or {}).items()},
        }
        records = [(f"/node_{int(a.node_index)}/links/{link_id}", int(a.node_index), dict(record))]
        if cross:
            second = dict(record)
            second["node_index"] = int(b.node_index)
            records.append((f"/node_{int(b.node_index)}/links/{link_id}", int(b.node_index), second))
        for record_key, _node_index, payload in records:
            self.workspace.declare_replace(record_key, payload)
        # 回填两端 connections（每条记录按所在实例保留各自 node_index）
        for inst, peer in ((a, b), (b, a)):
            inst_key = f"/node_{int(inst.node_index)}/instances/{inst.instance_id}"
            raw = self.workspace.view.obj(inst_key)
            if not isinstance(raw, dict):
                continue
            connections = dict(raw.get("connections") or {})
            connections[link_id] = {
                "link_id": link_id,
                "instance_id": peer.instance_id,
                "instance_type": peer.type,
                "end_node_index": int(peer.node_index),
            }
            self.workspace.declare_patch(inst_key, {"connections": connections})
        return _Link(self, record, records)
