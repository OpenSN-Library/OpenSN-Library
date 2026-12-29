"""声明式合同：场景、绑定、轨迹帧校验与物理计划生成。

本模块是纯本地代码，不依赖 etcd、daemon 或星历库。输入合同与
OpenSN-contract-kit 的 cases 一致，错误码是跨语言稳定的 ContractError.code。
"""

from __future__ import annotations

import copy
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from ..errors import ContractError

LINK_SET_FIELDS = ("delay_us", "loss_1e4", "rate_Bps")
LAT_LIMIT_NRAD = int(math.pi / 2 * 1e9) + 1
LON_LIMIT_NRAD = int(math.pi * 1e9) + 1
INT64_MIN = -(2 ** 63)
INT64_MAX = 2 ** 63 - 1


def _fail(code: str, message: str = "", path=None):
    raise ContractError(code, message, path)


def _is_int(value: Any) -> bool:
    return type(value) is int


def _is_int64(value: Any) -> bool:
    return type(value) is int and INT64_MIN <= value <= INT64_MAX


@dataclass(frozen=True)
class ScenarioLink:
    logical_id: str
    generation: int
    endpoints: Tuple[str, ...]
    initial: Tuple[Dict[str, Any], ...]


@dataclass(frozen=True)
class Scenario:
    scenario_id: str
    links: Dict[str, ScenarioLink]
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class BindingInstance:
    logical_id: str
    instance_id: str
    node_index: int


@dataclass(frozen=True)
class BindingLink:
    logical_id: str
    link_id: str
    generation: int


@dataclass(frozen=True)
class Binding:
    scenario_id: str
    instances: Dict[str, BindingInstance]
    links: Dict[str, BindingLink]
    raw: Dict[str, Any] = field(default_factory=dict)
    binding_version: str = ""


@dataclass
class FrameUpdate:
    """单帧校验后得到的物理写集与事件元数据。"""

    seq: int
    offset_ns: int
    event_id: Optional[str]
    puts: Dict[str, Dict[str, Any]]
    kind: str = "state"

    def to_contract_dict(self) -> Dict[str, Any]:
        return {
            "seq": self.seq,
            "offset_ns": self.offset_ns,
            "event_id": self.event_id,
            "puts": copy.deepcopy(self.puts),
        }


@dataclass
class FrameCandidate:
    """候选帧增量：预览不修改已确认校验器状态，确认后才应用。"""

    update: FrameUpdate
    affected_tables: Dict[str, List[Dict[str, Any]]]
    positions: Dict[str, Dict[str, float]]
    event_id: Optional[str]
    previous_time: int
    next_seq: int


# ---------------------------------------------------------------------------
# 场景 / 绑定解析
# ---------------------------------------------------------------------------
def _normalize_initial_row(row: Any) -> Dict[str, Any]:
    if not isinstance(row, dict):
        _fail("InvalidField", "link initial side must be an object")
    out: Dict[str, Any] = {}
    for name in ("connect", "delay_us", "loss_1e4", "rate_Bps"):
        if name not in row:
            _fail("InvalidField", f"missing initial field {name}")
    connect = row["connect"]
    if not isinstance(connect, bool) and not (_is_int64(connect) and connect in (0, 1)):
        _fail("InvalidField", "connect must be bool or 0/1")
    out["connect"] = bool(connect)
    for name in ("delay_us", "loss_1e4", "rate_Bps"):
        value = row[name]
        if not _is_int64(value) or value < 0 or (name == "loss_1e4" and value > 10000):
            _fail("BadUnit", f"invalid {name}", ("scenario", name))
        out[name] = value
    return out


def parse_scenario(raw: Mapping[str, Any]) -> Scenario:
    if not isinstance(raw, Mapping):
        _fail("InvalidField", "scenario must be an object")
    scenario_id = raw.get("scenario_id")
    if not isinstance(scenario_id, str) or not scenario_id:
        _fail("InvalidField", "scenario_id must be a non-empty string")
    links_raw: List[Mapping[str, Any]] = []
    if "link" in raw and raw["link"] is not None:
        if not isinstance(raw["link"], Mapping):
            _fail("InvalidField", "link must be an object")
        links_raw.append(raw["link"])
    elif "links" in raw and raw["links"]:
        if isinstance(raw["links"], Mapping):
            for logical_id, item in raw["links"].items():
                if not isinstance(item, Mapping):
                    _fail("InvalidField", "links entries must be objects")
                merged = dict(item)
                merged.setdefault("logical_id", logical_id)
                links_raw.append(merged)
        elif isinstance(raw["links"], list):
            for item in raw["links"]:
                if not isinstance(item, Mapping):
                    _fail("InvalidField", "links entries must be objects")
                links_raw.append(item)
        else:
            _fail("InvalidField", "links must be object or list")
    if not links_raw:
        _fail("InvalidField", "scenario has no link declaration")

    links: Dict[str, ScenarioLink] = {}
    for item in links_raw:
        logical_id = item.get("logical_id")
        if not isinstance(logical_id, str) or not logical_id:
            _fail("InvalidField", "logical_id must be a non-empty string")
        if logical_id in links:
            _fail("InvalidField", f"duplicate logical link {logical_id}")
        generation = item.get("generation")
        if not _is_int64(generation) or generation < 0:
            _fail("InvalidField", "link generation must be a non-negative int")
        endpoints = item.get("endpoints")
        if not isinstance(endpoints, (list, tuple)) or len(endpoints) != 2:
            _fail("InvalidField", "link endpoints must contain exactly two logical ids")
        if not all(isinstance(e, str) and e for e in endpoints):
            _fail("InvalidField", "endpoints must be non-empty strings")
        endpoints_t = (endpoints[0], endpoints[1])
        if endpoints_t[0] == endpoints_t[1]:
            _fail("InvalidField", "link endpoints must be distinct")
        initial = item.get("initial")
        if not isinstance(initial, list) or len(initial) != 2:
            _fail("InvalidField", "link initial must contain two side rows")
        links[logical_id] = ScenarioLink(
            logical_id=logical_id,
            generation=generation,
            endpoints=endpoints_t,
            initial=tuple(_normalize_initial_row(row) for row in initial),
        )
    return Scenario(scenario_id=scenario_id, links=links, raw=dict(raw))


def parse_binding(raw: Mapping[str, Any], scenario: Scenario) -> Binding:
    if not isinstance(raw, Mapping):
        _fail("InvalidField", "binding must be an object")
    if raw.get("scenario_id") != scenario.scenario_id:
        _fail("BindingMismatch", "binding scenario_id does not match scenario", ("binding", "scenario_id"))
    raw_instances = raw.get("instances")
    if not isinstance(raw_instances, Mapping):
        _fail("InvalidField", "binding.instances must be an object")
    instances: Dict[str, BindingInstance] = {}
    for logical_id, info in raw_instances.items():
        if not isinstance(info, Mapping):
            _fail("InvalidField", "binding instance entry must be an object")
        inst_id = info.get("instance_id")
        node_index = info.get("node_index")
        if not isinstance(inst_id, str) or not inst_id:
            _fail("InvalidField", "instance_id must be a non-empty string")
        if not _is_int64(node_index) or node_index < 0:
            _fail("InvalidField", "node_index must be a non-negative int")
        instances[str(logical_id)] = BindingInstance(str(logical_id), inst_id, node_index)

    raw_links = raw.get("links")
    if not isinstance(raw_links, Mapping):
        _fail("InvalidField", "binding.links must be an object")
    links: Dict[str, BindingLink] = {}
    physical_keys: Dict[str, Tuple[str, str]] = {}
    for logical_id, link in scenario.links.items():
        info = raw_links.get(logical_id)
        if not isinstance(info, Mapping):
            _fail("UnknownID", f"link {logical_id} is not bound", ("binding", "links"))
        link_id = info.get("link_id")
        if not isinstance(link_id, str) or not link_id:
            _fail("InvalidField", "link_id must be a non-empty string")
        generation = info.get("generation")
        if not _is_int64(generation) or generation != link.generation:
            _fail("StaleGeneration", "binding generation does not match scenario", ("binding", "links", logical_id, "generation"))
        for endpoint in link.endpoints:
            if endpoint not in instances:
                _fail("UnknownID", f"instance {endpoint} is not bound", ("binding", "instances"))
        nodes = [instances[e].node_index for e in link.endpoints]
        if len(set(nodes)) != len(nodes):
            # 单版本仅支持跨宿主的两端链路上报；同宿主只能标记不支持。
            _fail("UnsupportedSide", "same-host link endpoints are not supported by this adapter",
                  ("binding", "instances"))
        bound = BindingLink(logical_id, link_id, generation)
        links[logical_id] = bound
        for endpoint, node_index in zip(link.endpoints, nodes):
            physical_key = f"/node_{node_index}/link_parameter/{link_id}"
            if physical_key in physical_keys:
                other = physical_keys[physical_key]
                _fail("FieldConflict", f"physical key collision {physical_key} between {other} and {(logical_id, endpoint)}")
            physical_keys[physical_key] = (logical_id, endpoint)
    binding_version = json.dumps(raw, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    import hashlib

    version = hashlib.sha256(binding_version).hexdigest()[:16]
    return Binding(
        scenario_id=scenario.scenario_id,
        instances=instances,
        links=links,
        raw=dict(raw),
        binding_version=version,
    )


def load_json(path) -> Any:
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_trace(path) -> List[Dict[str, Any]]:
    frames = []
    for line_no, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), start=1):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except Exception as exc:
            raise ContractError("InvalidField", f"bad trace json line {line_no}: {exc}") from exc
        frames.append(obj)
    return frames


def load_inputs(case_dir) -> Tuple[Scenario, Binding, List[Dict[str, Any]]]:
    root = Path(case_dir)
    scenario = parse_scenario(load_json(root / "scenario.json"))
    binding = parse_binding(load_json(root / "binding.json"), scenario)
    frames = load_trace(root / "trace.jsonl")
    return scenario, binding, frames


# ---------------------------------------------------------------------------
# 转换与单位
# ---------------------------------------------------------------------------
def convert_link_row(row: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        "delay": row["delay_us"],
        "bandwidth": row["rate_Bps"],
        "loss": row["loss_1e4"],
        "connect": int(bool(row["connect"])),
    }


def physical_link_keys(scenario: Scenario, binding: Binding, logical_id: str):
    link = scenario.links[logical_id]
    bound = binding.links[logical_id]
    keys = []
    for endpoint in link.endpoints:
        node_index = binding.instances[endpoint].node_index
        keys.append((endpoint, node_index, f"/node_{node_index}/link_parameter/{bound.link_id}"))
    return keys


# ---------------------------------------------------------------------------
# 增量校验器：已确认状态 + 可撤销候选增量
# ---------------------------------------------------------------------------
class TraceValidator:
    """按轨迹顺序校验并计算每帧物理写集。

    预览只计算受影响行/位置/事件的 delta，不推进已确认状态；确认后才提交。
    逻辑 ID 到端点、物理键、实例绑定均已索引，单条变化不扫描全部链路。
    """

    def __init__(self, scenario: Scenario, binding: Binding):
        self.scenario = scenario
        self.binding = binding
        self.tables: Dict[str, List[Dict[str, Any]]] = {
            lid: [copy.deepcopy(row) for row in link.initial]
            for lid, link in scenario.links.items()
        }
        self.positions: Dict[str, Dict[str, float]] = {}
        self.previous_time = -1
        self.expected_seq = 1
        self.seen_events = set()
        self._physical_keys: Dict[str, List[Tuple[str, int, str]]] = {
            lid: physical_link_keys(scenario, binding, lid) for lid in scenario.links
        }
        self.rows_copied = 0
        self.rows_compared = 0

    def _target_link(self, obj: Mapping[str, Any]):
        logical_id = obj.get("id")
        if not isinstance(logical_id, str):
            _fail("UnknownID", f"unknown logical id {logical_id!r}")
        link = self.scenario.links.get(logical_id)
        if link is None:
            _fail("UnknownID", f"unknown logical id {logical_id!r}")
        generation = obj.get("generation")
        if not _is_int64(generation) or generation != link.generation:
            _fail("StaleGeneration", "stale link generation")
        return link

    def preview(self, frame: Mapping[str, Any]) -> FrameCandidate:
        if not isinstance(frame, Mapping):
            _fail("InvalidField", "frame must be an object")
        seq = frame.get("seq")
        if not _is_int64(seq) or seq != self.expected_seq:
            _fail("SequenceGap", f"expected seq {self.expected_seq}, got {seq!r}")
        offset_ns = frame.get("offset_ns")
        if (
            not _is_int64(offset_ns)
            or offset_ns < 0
            or offset_ns > INT64_MAX
            or offset_ns < self.previous_time
        ):
            _fail("TimeOrder", "offset_ns must be a non-negative int64 and monotonic")

        state = frame.get("state", [])
        if state is None:
            state = []
        if not isinstance(state, list):
            _fail("InvalidField", "frame.state must be a list")
        event = frame.get("event")
        if event is not None and not isinstance(event, Mapping):
            _fail("InvalidField", "event must be an object or null")
        event_truthy = isinstance(event, Mapping) and len(event) > 0
        if event_truthy and state:
            _fail("EventMustBeSeparate", "event frame must not contain state patches")

        affected_tables: Dict[str, List[Dict[str, Any]]] = {}
        affected_order: List[str] = []
        new_positions: Dict[str, Dict[str, float]] = {}
        puts: Dict[str, Dict[str, Any]] = {}
        touched = set()

        def ensure_link(logical_id: str) -> List[Dict[str, Any]]:
            rows = affected_tables.get(logical_id)
            if rows is None:
                rows = [dict(row) for row in self.tables[logical_id]]
                self.rows_copied += len(rows)
                affected_tables[logical_id] = rows
                affected_order.append(logical_id)
            return rows

        for item in state:
            if not isinstance(item, Mapping):
                _fail("InvalidField", "state item must be an object")
            kind = item.get("kind")
            if kind == "position":
                logical_id = item.get("id")
                if not isinstance(logical_id, str) or logical_id not in self.binding.instances:
                    _fail("UnknownID", f"unknown logical instance {logical_id!r}")
                inst = self.binding.instances[logical_id]
                key = "/position/" + inst.instance_id
                if key in touched:
                    _fail("FieldConflict", f"overlapping position patch for {key}")
                touched.add(key)
                lat = item.get("lat_nrad")
                lon = item.get("lon_nrad")
                alt = item.get("alt_mm")
                if (
                    not _is_int64(lat)
                    or not _is_int64(lon)
                    or not _is_int64(alt)
                    or abs(lat) > LAT_LIMIT_NRAD
                    or abs(lon) > LON_LIMIT_NRAD
                ):
                    _fail("BadUnit", "invalid position units")
                value = {
                    "latitude": lat / 1e9,
                    "longitude": lon / 1e9,
                    "altitude": alt / 1e3,
                }
                current = new_positions.get(key, self.positions.get(key))
                if current != value:
                    new_positions[key] = value
                    puts[key] = value
                continue
            if kind != "link":
                _fail("UnsupportedKind", f"unsupported state kind {kind!r}")
            link = self._target_link(item)
            side = item.get("side")
            if not _is_int64(side) or side not in (0, 1) or side >= len(link.endpoints):
                _fail("InvalidSide", f"invalid side {side!r}")
            patch = item.get("set")
            if not isinstance(patch, Mapping):
                _fail("InvalidField", "link state.set must be an object")
            rows = ensure_link(link.logical_id)
            for name, value in patch.items():
                if name not in LINK_SET_FIELDS:
                    _fail("InvalidField", f"invalid link field {name!r}")
                marker = (link.logical_id, side, name)
                if marker in touched:
                    _fail("FieldConflict", f"overlapping write to {link.logical_id} side {side} field {name}")
                touched.add(marker)
                if not _is_int64(value) or value < 0 or (name == "loss_1e4" and value > 10000):
                    _fail("BadUnit", f"invalid {name} value {value!r}")
                rows[side][name] = value

        event_id = None
        if event_truthy:
            link = self._target_link(event)
            if event.get("kind") != "link.connectivity":
                _fail("UnsupportedEvent", f"unsupported event kind {event.get('kind')!r}")
            event_id = event.get("event_id")
            if not isinstance(event_id, str) or not event_id:
                _fail("InvalidField", "event_id must be a non-empty string")
            if event_id in self.seen_events:
                _fail("DuplicateEvent", f"duplicate event_id {event_id!r}")
            connect = event.get("connect")
            if type(connect) is not bool:
                _fail("InvalidField", "connect must be bool")
            rows = ensure_link(link.logical_id)
            for row in rows:
                row["connect"] = connect

        for logical_id in affected_order:
            rows = affected_tables[logical_id]
            base_rows = self.tables[logical_id]
            for side, (_endpoint, _node_index, key) in enumerate(self._physical_keys[logical_id]):
                self.rows_compared += 1
                if rows[side] != base_rows[side]:
                    puts[key] = convert_link_row(rows[side])

        kind = "event" if event_id is not None else "state"
        update = FrameUpdate(
            seq=seq,
            offset_ns=offset_ns,
            event_id=event_id,
            puts=puts,
            kind=kind,
        )
        return FrameCandidate(
            update=update,
            affected_tables=affected_tables,
            positions=new_positions,
            event_id=event_id,
            previous_time=offset_ns,
            next_seq=self.expected_seq + 1,
        )

    def commit_candidate(self, candidate: FrameCandidate) -> None:
        for logical_id, rows in candidate.affected_tables.items():
            self.tables[logical_id] = [dict(row) for row in rows]
            self.rows_copied += len(rows)
        for key, value in candidate.positions.items():
            self.positions[key] = dict(value)
        if candidate.event_id is not None:
            self.seen_events.add(candidate.event_id)
        self.previous_time = candidate.previous_time
        self.expected_seq = candidate.next_seq

    def apply(self, frame: Mapping[str, Any]) -> FrameUpdate:
        candidate = self.preview(frame)
        self.commit_candidate(candidate)
        return candidate.update

    def export_state(self) -> Dict[str, Any]:
        return {
            "tables": {
                lid: [dict(row) for row in rows] for lid, rows in self.tables.items()
            },
            "positions": {k: dict(v) for k, v in self.positions.items()},
            "previous_time": int(self.previous_time),
            "expected_seq": int(self.expected_seq),
            "seen_events": sorted(self.seen_events),
        }

    def export_candidate_state(self, candidate: FrameCandidate) -> Dict[str, Any]:
        tables = {lid: [dict(row) for row in rows] for lid, rows in self.tables.items()}
        for lid, rows in candidate.affected_tables.items():
            tables[lid] = [dict(row) for row in rows]
        positions = {k: dict(v) for k, v in self.positions.items()}
        for key, val in candidate.positions.items():
            positions[key] = dict(val)
        seen = set(self.seen_events)
        if candidate.event_id is not None:
            seen.add(candidate.event_id)
        return {
            "tables": tables,
            "positions": positions,
            "previous_time": int(candidate.previous_time),
            "expected_seq": int(candidate.next_seq),
            "seen_events": sorted(seen),
        }

    def load_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            _fail("InvalidField", "validator state must be an object")
        tables_raw = state.get("tables")
        if not isinstance(tables_raw, Mapping) or set(tables_raw.keys()) != set(self.scenario.links.keys()):
            _fail("BindingMismatch", "validator state does not match scenario links")
        tables: Dict[str, List[Dict[str, Any]]] = {}
        for logical_id, rows_raw in tables_raw.items():
            if not isinstance(rows_raw, list) or len(rows_raw) != 2:
                _fail("InvalidField", "validator state rows invalid")
            rows = []
            for row_raw in rows_raw:
                if not isinstance(row_raw, Mapping):
                    _fail("InvalidField", "validator state row invalid")
                row = {}
                for name in ("connect", "delay_us", "loss_1e4", "rate_Bps"):
                    if name not in row_raw:
                        _fail("InvalidField", "validator state row missing field")
                if type(row_raw["connect"]) is not bool:
                    _fail("InvalidField", "validator state connect invalid")
                row["connect"] = row_raw["connect"]
                for name in ("delay_us", "loss_1e4", "rate_Bps"):
                    value = row_raw[name]
                    if not _is_int64(value) or value < 0 or (name == "loss_1e4" and value > 10000):
                        _fail("BadUnit", "validator state number invalid")
                    row[name] = value
                rows.append(row)
            tables[str(logical_id)] = rows
        positions_raw = state.get("positions", {})
        if not isinstance(positions_raw, Mapping):
            _fail("InvalidField", "validator state positions invalid")
        positions: Dict[str, Dict[str, float]] = {}
        for key, val in positions_raw.items():
            if not isinstance(key, str) or not isinstance(val, Mapping):
                _fail("InvalidField", "validator state position invalid")
            try:
                positions[key] = {
                    "latitude": float(val["latitude"]),
                    "longitude": float(val["longitude"]),
                    "altitude": float(val["altitude"]),
                }
            except (KeyError, TypeError, ValueError):
                _fail("InvalidField", "validator state position invalid")
        previous_time = state.get("previous_time")
        if not _is_int64(previous_time):
            _fail("InvalidField", "validator state time invalid")
        expected_seq = state.get("expected_seq")
        if not _is_int64(expected_seq) or expected_seq < 1:
            _fail("InvalidField", "validator state seq invalid")
        seen_raw = state.get("seen_events", [])
        if not isinstance(seen_raw, list) or not all(isinstance(x, str) for x in seen_raw):
            _fail("InvalidField", "validator state events invalid")
        self.tables = tables
        self.positions = positions
        self.previous_time = previous_time
        self.expected_seq = expected_seq
        self.seen_events = set(seen_raw)

    def clone(self) -> "TraceValidator":
        other = TraceValidator(self.scenario, self.binding)
        other.load_state(self.export_state())
        return other


def plan_trace(
    scenario_raw: Mapping[str, Any],
    binding_raw: Mapping[str, Any],
    frames: Sequence[Mapping[str, Any]],
) -> List[Dict[str, Any]]:
    """参考实现：校验合同并返回按帧的物理写集（与 expected.json 对齐）。"""
    scenario = parse_scenario(scenario_raw)
    binding = parse_binding(binding_raw, scenario)
    validator = TraceValidator(scenario, binding)
    out = []
    for frame in frames:
        update = validator.apply(frame)
        out.append(update.to_contract_dict())
    return out


def check_cases(case_dir, verbose: bool = True) -> List[FrameUpdate]:
    """运行合同目录中的 scenario/binding/trace 与 expected/invalid 校验。"""
    root = Path(case_dir)
    scenario_raw = load_json(root / "scenario.json")
    binding_raw = load_json(root / "binding.json")
    frames = load_trace(root / "trace.jsonl")
    expected = load_json(root / "expected.json")
    result = plan_trace(scenario_raw, binding_raw, frames)
    if result != expected:
        raise AssertionError("plan_trace output does not match expected.json")
    if verbose:
        print("PASS", len(result), "frames match expected physical payloads")
    invalid = load_json(root / "invalid.json") if (root / "invalid.json").exists() else []
    for case in invalid:
        mutated_scenario = copy.deepcopy(scenario_raw)
        mutated_binding = copy.deepcopy(binding_raw)
        mutated_frames = copy.deepcopy(frames)
        root_case = {"scenario": mutated_scenario, "binding": mutated_binding, "frames": mutated_frames}
        cursor = root_case
        for part in case["path"][:-1]:
            cursor = cursor[part]
        cursor[case["path"][-1]] = case["value"]
        try:
            plan_trace(root_case["scenario"], root_case["binding"], root_case["frames"])
        except ContractError as exc:
            if exc.code != case["error"]:
                raise AssertionError(f"{case['name']}: expected {case['error']}, got {exc.code}")
            if verbose:
                print("PASS", case["name"], "->", exc.code)
        except ValueError as exc:
            if str(exc) != case["error"]:
                raise AssertionError(f"{case['name']}: expected {case['error']}, got {exc}")
            if verbose:
                print("PASS", case["name"], "->", exc)
        else:
            raise AssertionError(f"invalid input accepted: {case['name']}")
    return []
