"""建拓扑 / 单条增删的服务端逻辑复刻（原子容量分配与受控写入版）。"""

from __future__ import annotations

import json
import uuid
import warnings
from typing import Dict, Iterable, List, Optional, Tuple

from . import keys
from .errors import Conflict, NotFound, ValidationError
from .schema.configs import LinkSpec
from .schema.entities import (
    Connection,
    DeviceRequire,
    EmulationConfig,
    EndInfo,
    Instance,
    InstanceTypeConfig,
    Link,
    Node,
    ResourceLimit,
)
from .transport import CREATE
from .write import WriteBatch, encode

KNOWN_LINK_TYPES = ("vlink", "fplink")
LINK_INDEX_LIMIT = 2 ** 24


def read_emulation_config(ctx) -> EmulationConfig:
    raw = ctx.store.obj(keys.EMULATION_CONFIG)
    if raw is None:
        return EmulationConfig(running=False, type_config={})
    return EmulationConfig.from_json(raw)


def _node_entries(ctx) -> List[Tuple[str, Node]]:
    entries = []
    for key, raw in ctx.store.items(keys.NODES + "/"):
        try:
            node = Node.from_json(raw)
        except Exception:
            continue
        entries.append((key, node))
    entries.sort(key=lambda item: item[0].encode("utf-8"))
    return entries


def valid_nodes(ctx, allowed: Optional[Iterable[int]] = None) -> List[Tuple[str, Node]]:
    allowed_set = set(allowed) if allowed is not None else None
    out = []
    for key, node in _node_entries(ctx):
        if node.node_index < 0 or node.cpu_core <= 0:
            continue
        if node.free_instance <= 0:
            continue
        if allowed_set is not None and node.node_index not in allowed_set:
            continue
        out.append((key, node))
    return out


def _node_valid(node: Node, inst: Instance) -> bool:
    if node.free_instance <= 0:
        return False
    devices = node.node_link_device_info or {}
    for dev, need in (inst.device_need or {}).items():
        if dev not in devices or devices[dev] < need.need_num:
            return False
    for dev, need in (inst.device_need or {}).items():
        if need.is_mutex:
            devices[dev] -= need.need_num
    return True


def place(ctx, instances: List[Instance], nodes: Optional[Iterable[int]] = None) -> List[Tuple[str, Node]]:
    entries = valid_nodes(ctx, nodes)
    if not entries and instances:
        raise ValidationError("nodes", None, "no node with free capacity")
    order = list(range(len(entries)))
    touched: Dict[str, Node] = {}
    for inst in instances:
        placed = False
        for pos in list(order):
            key, node = entries[pos]
            if _node_valid(node, inst):
                inst.node_index = node.node_index
                node.free_instance -= 1
                order.remove(pos)
                order.insert(0, pos)
                touched[key] = node
                placed = True
                break
        if not placed:
            raise ValidationError("topology", inst.type, "unable to allocate instances on any node")
    return [(key, node) for key, node in touched.items()]


def _charge_instance_to_node(node: Node, inst: Instance) -> None:
    if node.cpu_core <= 0 or node.free_instance <= 0:
        raise ValidationError("node_index", node.node_index, "node has no free instance capacity")
    for dev, need in (inst.device_need or {}).items():
        avail = (node.node_link_device_info or {}).get(dev, 0)
        if avail < need.need_num:
            raise ValidationError("device_need", dev, f"insufficient device capacity on node {node.node_index}")
    node.free_instance -= 1
    for dev, need in (inst.device_need or {}).items():
        if need.is_mutex:
            node.node_link_device_info[dev] = max(0, int(node.node_link_device_info[dev]) - int(need.need_num))


def _allocate_nodes(ctx, instances: List[Instance], specs, allowed_nodes, placement, charge_capacity):
    node_entries = _node_entries(ctx)
    by_index: Dict[int, Tuple[str, int, Node]] = {}
    for key, node in node_entries:
        raw_now, meta_now = ctx.transport.get(key)
        current_node = Node.from_json(json.loads(raw_now.decode("utf-8")) if raw_now else node.to_dict())
        rev = meta_now.mod_revision if meta_now is not None else ctx.store.mod_revision(key)
        by_index[current_node.node_index] = (key, int(rev if rev is not None else 0), current_node)
    touched: Dict[int, Tuple[str, Node, int]] = {}

    def touch(node: Node) -> None:
        key, rev, _ = by_index[node.node_index]
        touched[node.node_index] = (key, node, rev)

    explicit_specs = []
    pending = []
    for inst, spec in zip(instances, specs):
        if getattr(spec, "node_index", None) is not None:
            explicit_specs.append((inst, int(spec.node_index)))
        else:
            pending.append(inst)

    allowed_set = set(allowed_nodes) if allowed_nodes is not None else None
    for inst, node_index in explicit_specs:
        if allowed_set is not None and node_index not in allowed_set:
            raise ValidationError("node_index", node_index, "node not in allowed list")
        if node_index not in by_index:
            raise NotFound("node", keys.node(node_index))
        _key, _rev, node = by_index[node_index]
        inst.node_index = node_index
        if charge_capacity:
            _charge_instance_to_node(node, inst)
            touch(node)

    if pending:
        ordered = sorted(by_index.values(), key=lambda item: item[0].encode("utf-8"))
        filtered = [
            item for item in ordered
            if (allowed_set is None or item[2].node_index in allowed_set)
            and item[2].cpu_core > 0
            and (not charge_capacity or item[2].free_instance > 0)
        ]
        if not filtered:
            raise ValidationError("nodes", None, "no node with free capacity")
        if placement is not None:
            placement(pending, [item[2] for item in filtered])
            for inst in pending:
                if inst.node_index < 0:
                    raise ValidationError("node_index", None, "placement did not assign a node")
                if inst.node_index not in by_index:
                    raise NotFound("node", keys.node(inst.node_index))
                _key, _rev, node = by_index[inst.node_index]
                if charge_capacity:
                    _charge_instance_to_node(node, inst)
                    touch(node)
        else:
            order = list(range(len(filtered)))
            for inst in pending:
                placed = False
                for pos in list(order):
                    _key, _rev, node = filtered[pos]
                    if charge_capacity:
                        try:
                            _charge_instance_to_node(node, inst)
                        except ValidationError:
                            continue
                        inst.node_index = node.node_index
                        touch(node)
                        order.remove(pos)
                        order.insert(0, pos)
                        placed = True
                        break
                    else:
                        if node.cpu_core > 0:
                            inst.node_index = node.node_index
                            placed = True
                            break
                if not placed:
                    raise ValidationError("topology", inst.type, "unable to allocate instances on any node")
    return [(node_key, node, rev) for (node_key, node, rev) in touched.values()]


def alloc_link_index_block(ctx, count: int) -> int:
    if count <= 0:
        return 0
    limit = LINK_INDEX_LIMIT
    attempts = 0
    while True:
        attempts += 1
        raw = ctx.store.raw(keys.NEXT_LINK_INDEX)
        expect = None
        if raw is None:
            start = 1
            expect = CREATE
        else:
            try:
                start = int(raw.decode("utf-8"))
            except ValueError:
                raise ValidationError("next_link_index", raw, "not an integer")
            expect = ctx.store.mod_revision(keys.NEXT_LINK_INDEX)
        if start + count > limit:
            raise ValidationError("link_index", start + count, "exceeds 24-bit VXLAN id space")
        new_value = str(start + count).encode("utf-8")
        try:
            revision = ctx.transport.txn_puts([(keys.NEXT_LINK_INDEX, new_value, expect)])
        except Exception:
            revision = 0
        if revision:
            ctx.store.apply_local(keys.NEXT_LINK_INDEX, new_value, revision)
            return start
        ctx.transport.check_control_permission()
        if attempts >= ctx.cas_retries:
            raise Conflict(keys.NEXT_LINK_INDEX, attempts)
        value, meta = ctx.transport.get(keys.NEXT_LINK_INDEX)
        ctx.store.apply_local(keys.NEXT_LINK_INDEX, value, meta.mod_revision if meta is not None else 0)


def new_id() -> str:
    return uuid.uuid4().hex[:8]


def build_instance(spec_type: str, type_config: InstanceTypeConfig, extra, device_need, node_index: int, running: bool) -> Instance:
    instance_id = new_id()
    return Instance(
        instance_id=instance_id,
        name=f"{spec_type}_{instance_id}",
        type=spec_type,
        image=type_config.image,
        extra=dict(extra or {}),
        device_need={
            k: (v if isinstance(v, DeviceRequire) else DeviceRequire.from_json(v))
            for k, v in (device_need or {}).items()
        },
        resource=ResourceLimit(type_config.resource_limit.nano_cpu, type_config.resource_limit.memory_byte),
        node_index=node_index,
        connections={},
        start=running,
    )


def make_link_records(link_id: str, link_index: int, a: Instance, b: Instance, spec: LinkSpec, running: bool, addrs) -> List[Link]:
    end_infos = [
        EndInfo(instance_id=a.instance_id, instance_type=a.type, end_node_index=a.node_index),
        EndInfo(instance_id=b.instance_id, instance_type=b.type, end_node_index=b.node_index),
    ]
    base = Link(
        link_id=link_id,
        enable=bool(running),
        end_infos=[EndInfo(**end_infos[0].to_dict()), EndInfo(**end_infos[1].to_dict())],
        type=spec.type,
        address_infos=[dict(addrs[0]), dict(addrs[1])],
        link_index=int(link_index),
        cross_machine=a.node_index != b.node_index,
        parameter=dict(spec.init_parameter or {}),
        node_index=a.node_index,
        extra=dict(spec.extra or {}),
    )
    records = [base]
    if base.cross_machine:
        copy = Link.from_json(base.to_dict())
        copy.node_index = b.node_index
        records.append(copy)
    return records


def backfill_connections(records: List[Link], instances: List[Instance]) -> None:
    by_id = {inst.instance_id: inst for inst in instances}
    for link in records:
        a = by_id.get(link.end_infos[0].instance_id)
        b = by_id.get(link.end_infos[1].instance_id)
        if a is None or b is None:
            continue
        a.connections[link.link_id] = Connection(
            link_id=link.link_id,
            instance_id=b.instance_id,
            instance_type=b.type,
            end_node_index=b.node_index,
        )
        b.connections[link.link_id] = Connection(
            link_id=link.link_id,
            instance_id=a.instance_id,
            instance_type=a.type,
            end_node_index=a.node_index,
        )


def link_parameter_key(node_index: int, link_id: str) -> str:
    return keys.link_parameter(node_index, link_id)


def _commit_atomic(ctx, entries: List[Tuple[str, bytes, Optional[int]]]) -> int:
    if not entries:
        return 0
    revision = ctx.transport.txn_puts(entries)
    if not revision:
        ctx.transport.check_control_permission()
        raise Conflict(entries[0][0], 1)
    for key, raw, _expect in entries:
        ctx.store.apply_local(key, raw, revision)
    return revision


def commit_creates(ctx, instances: List[Instance], records: List[Link], nodes, dry_run: bool = False) -> Dict[str, dict]:
    plan: Dict[str, dict] = {}
    node_items = []
    for item in nodes or []:
        if len(item) == 3:
            key, node, expected = item
        else:
            key, node = item
            expected = ctx.store.mod_revision(key)
        node_items.append((key, node, expected))
        plan[key] = node.to_dict()
    for inst in instances:
        plan[keys.instance(inst.node_index, inst.instance_id)] = inst.to_dict()
    for rec in records:
        plan[keys.link(rec.node_index, rec.link_id)] = rec.to_dict()
    if dry_run:
        return plan

    entries: List[Tuple[str, bytes, Optional[int]]] = []
    for key, node, expected in node_items:
        entries.append((key, encode(node), expected if expected is not None else 0))
    for inst in instances:
        entries.append((keys.instance(inst.node_index, inst.instance_id), encode(inst), CREATE))
    for rec in records:
        entries.append((keys.link(rec.node_index, rec.link_id), encode(rec), CREATE))
    _commit_atomic(ctx, entries)
    for inst in instances:
        inst._ctx = ctx
    for rec in records:
        rec._ctx = ctx
    return plan


def _node_capacity_write(ctx, node_index: int, delta: int) -> None:
    key = keys.node(node_index)
    raw, meta = ctx.transport.get(key)
    if raw is None:
        raise NotFound("node", key)
    node = Node.from_json(json.loads(raw.decode("utf-8")))
    node.free_instance = max(0, node.free_instance + delta)
    expect = meta.mod_revision if meta is not None else 0
    _commit_atomic(ctx, [(key, encode(node), expect)])


def deploy_topology(
    ctx,
    instances_specs,
    link_specs,
    nodes=None,
    placement=None,
    charge_capacity: bool = True,
    dry_run: bool = False,
):
    emu = read_emulation_config(ctx)
    types = emu.type_config
    for spec in instances_specs:
        if spec.type not in types:
            raise ValidationError("type", spec.type, "not in /emulation_config.type_config")
    instances = [
        build_instance(spec.type, types[spec.type], spec.extra, spec.device_need, -1, emu.running)
        for spec in instances_specs
    ]
    nodes_touched = _allocate_nodes(ctx, instances, instances_specs, nodes, placement, charge_capacity)
    records: List[Link] = []
    if link_specs:
        if dry_run:
            raw_next = ctx.store.raw(keys.NEXT_LINK_INDEX)
            start_index = int(raw_next.decode("utf-8")) if raw_next else 1
        else:
            start_index = alloc_link_index_block(ctx, len(link_specs))
    else:
        start_index = 0
    for offset, spec in enumerate(link_specs):
        if not (0 <= spec.a < len(instances)) or not (0 <= spec.b < len(instances)):
            raise ValidationError("end_indexes", [spec.a, spec.b], "out of range")
        if not spec.type:
            raise ValidationError("type", spec.type, "link type must not be empty")
        if spec.type not in KNOWN_LINK_TYPES:
            warnings.warn(f"link type {spec.type!r} is not known to daemon; it will be ignored silently")
        a, b = instances[spec.a], instances[spec.b]
        link_id = new_id()
        addrs = list(spec.address_infos) if spec.address_infos is not None else [{}, {}]
        if len(addrs) != 2:
            raise ValidationError("address_infos", addrs, "must be a 2-element array")
        records.extend(make_link_records(link_id, start_index + offset, a, b, spec, emu.running, addrs))
    backfill_connections(records, instances)
    plan = commit_creates(ctx, instances, records, nodes_touched, dry_run=dry_run)
    return instances, records, plan


def create_instance(
    ctx,
    type_name: str,
    extra=None,
    device_need=None,
    node_index: Optional[int] = None,
    charge_capacity: bool = True,
) -> Instance:
    emu = read_emulation_config(ctx)
    if type_name not in emu.type_config:
        raise ValidationError("type", type_name, "not in /emulation_config.type_config")
    inst = build_instance(type_name, emu.type_config[type_name], extra, device_need, -1, emu.running)
    class _Spec:
        pass

    spec = _Spec()
    spec.node_index = int(node_index) if node_index is not None else None
    if spec.node_index is None and not charge_capacity:
        raise ValidationError("node_index", None, "node_index is required when charge_capacity=False")
    nodes_touched = _allocate_nodes(ctx, [inst], [spec], None, None, charge_capacity)
    commit_creates(ctx, [inst], [], nodes_touched)
    return inst


def create_link(ctx, a: Instance, b: Instance, init_parameter=None, address_infos=None, extra=None, link_type: str = "vlink", enable: Optional[bool] = None) -> Link:
    if not link_type:
        raise ValidationError("type", link_type, "link type must not be empty")
    if link_type not in KNOWN_LINK_TYPES:
        warnings.warn(f"link type {link_type!r} is not known to daemon; it will be ignored silently")
    emu = read_emulation_config(ctx)
    if address_infos is None:
        address_infos = [{}, {}]
    start = alloc_link_index_block(ctx, 1)
    link_id = new_id()
    spec = LinkSpec(a=0, b=0, type=link_type, init_parameter=init_parameter or {}, address_infos=address_infos, extra=extra or {})
    records = make_link_records(link_id, start, a, b, spec, emu.running if enable is None else enable, address_infos)
    commit_creates(ctx, [], records, [])
    for inst, peer in ((a, b), (b, a)):
        raw = ctx.store.obj(keys.instance(inst.node_index, inst.instance_id))
        if raw is None:
            continue
        fresh = Instance.from_json(raw)
        fresh.connections[link_id] = Connection(
            link_id=link_id, instance_id=peer.instance_id, instance_type=peer.type, end_node_index=peer.node_index
        )
        expect = ctx.store.mod_revision(keys.instance(inst.node_index, inst.instance_id))
        _commit_atomic(ctx, [(keys.instance(inst.node_index, inst.instance_id), encode(fresh), expect if expect is not None else 0)])
    if init_parameter:
        link = records[0]
        link._ctx = ctx
        link.set(**{
            "delay_s": init_parameter.get("delay", 0) / 1e6 if "delay" in init_parameter else None,
            "loss_ratio": init_parameter.get("loss", 0) / 10000 if "loss" in init_parameter else None,
            "bandwidth_bps": init_parameter.get("bandwidth", 0) * 8 if "bandwidth" in init_parameter else None,
            "connect": bool(init_parameter.get("connect", 1)),
        })
    return records[0]


def remove_link(ctx, link: Link) -> None:
    records = []
    for key in ctx.store.keys(keys.node_prefix()):
        if key.endswith(f"/links/{link.link_id}"):
            records.append((key, ctx.store.obj(key) or {}))
    if not records:
        raise NotFound("link", link.link_id)
    node_indexes = {int(raw.get("node_index", -1)) for _key, raw in records}
    batch = WriteBatch(ctx)
    for key, _raw in records:
        batch.delete(key)
    for node_index in node_indexes:
        batch.delete(link_parameter_key(node_index, link.link_id))
    for end in link.end_infos:
        inst_key = keys.instance(end.end_node_index, end.instance_id)
        raw = ctx.store.obj(inst_key)
        if raw is None:
            continue
        fresh = Instance.from_json(raw)
        if link.link_id in fresh.connections:
            del fresh.connections[link.link_id]
            expect = ctx.store.mod_revision(inst_key)
            batch.put(inst_key, fresh, expect if expect is not None else CREATE)
    batch.commit()


def remove_instance(ctx, inst: Instance) -> None:
    key = keys.instance(inst.node_index, inst.instance_id)
    raw = ctx.store.obj(key)
    if raw is None:
        raise NotFound("instance", key)
    fresh = Instance.from_json(raw)
    batch = WriteBatch(ctx)
    for link_id in list(fresh.connections.keys()):
        for node_key in ctx.store.keys(keys.node_prefix()):
            if node_key.endswith(f"/links/{link_id}"):
                batch.delete(node_key)
        for node_key in ctx.store.keys(keys.node_prefix()):
            if node_key.endswith(f"/link_parameter/{link_id}"):
                batch.delete(node_key)
        peer = fresh.connections[link_id]
        peer_key = keys.instance(peer.end_node_index, peer.instance_id)
        peer_raw = ctx.store.obj(peer_key)
        if peer_raw is None:
            continue
        peer_inst = Instance.from_json(peer_raw)
        if link_id in peer_inst.connections:
            del peer_inst.connections[link_id]
            expect = ctx.store.mod_revision(peer_key)
            batch.put(peer_key, peer_inst, expect if expect is not None else CREATE)
    batch.delete(key)
    batch.delete(keys.instance_config(inst.node_index, inst.instance_id))
    batch.delete(keys.position(inst.instance_id))
    batch.commit()
    _node_capacity_write(ctx, inst.node_index, +1)


def reset(ctx, clean: bool = False, keep_running: bool = False) -> None:
    emu = read_emulation_config(ctx)
    node_counts: Dict[int, int] = {}
    batch = WriteBatch(ctx)
    for key in list(ctx.store.keys(keys.node_prefix())):
        if "/links/" in key:
            raw = ctx.store.obj(key) or {}
            batch.delete(key)
            if clean and raw.get("link_id"):
                batch.delete(link_parameter_key(int(raw.get("node_index", -1)), raw["link_id"]))
        elif "/instances/" in key:
            raw = ctx.store.obj(key) or {}
            node_index = int(raw.get("node_index", -1))
            node_counts[node_index] = node_counts.get(node_index, 0) + 1
            batch.delete(key)
            if raw.get("instance_id"):
                if clean:
                    batch.delete(keys.instance_config(node_index, raw["instance_id"]))
                    batch.delete(keys.position(raw["instance_id"]))
    batch.commit()
    for node_index, count in node_counts.items():
        node_key = keys.node(node_index)
        raw, meta = ctx.transport.get(node_key)
        if raw is None:
            continue
        node = Node.from_json(json.loads(raw.decode("utf-8")))
        node.free_instance = node.free_instance + count
        expect = meta.mod_revision if meta is not None else 0
        _commit_atomic(ctx, [(node_key, encode(node), expect)])
    if not keep_running:
        config_key = keys.EMULATION_CONFIG
        raw, meta = ctx.transport.get(config_key)
        emu = EmulationConfig.from_json(json.loads(raw.decode("utf-8")) if raw else {})
        emu.running = False
        expect = meta.mod_revision if meta is not None else 0
        _commit_atomic(ctx, [(config_key, encode(emu), expect)])
