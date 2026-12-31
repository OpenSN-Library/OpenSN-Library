"""控制面协议与实验控制器。

实现 DESIGN.md 第 2、3、4 节的单写者协议：
`/opensn/control/v1/mode`、`/owner`（带 Lease）、`/runs/<run>/head`、
`/runs/<run>/receipts/<op_id>`。每个最终写事务都核对模式版本、任期、
owner session、head 版本、回执不存在与受影响数据版本。控制器和页面
手工写共用同一套比较规则。
"""

from __future__ import annotations

import copy
import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from .. import keys
from ..errors import (
    CommitFailed,
    Conflict,
    ContractError,
    EtcdError,
    FieldConflict,
    IdReuse,
    Locked,
    NotSynced,
    OpenSNError,
    TooLarge,
    UnknownResult,
    Unsupported,
    ValidationError,
)
from .contract import (
    Binding,
    FrameCandidate,
    FrameUpdate,
    Scenario,
    TraceValidator,
    convert_link_row,
    parse_binding,
    parse_scenario,
    physical_link_keys,
)
from .etcdstore import (
    Compare,
    Delete,
    PythonEtcdStore,
    Put,
    TxnResult,
    create,
    mod,
    to_bytes,
    value as cmp_value,
    version,
)
from .workspace import (
    BaseState,
    CommitResult,
    Plan,
    PlanWrite,
    Workspace,
    decode_value,
    encode_value,
    freeze_meta,
    thaw_meta,
)

CONTROL_ROOT = "/opensn/control/v1"
MODE_KEY = CONTROL_ROOT + "/mode"
OWNER_KEY = CONTROL_ROOT + "/owner"


def head_key(run_id: str) -> str:
    return f"{CONTROL_ROOT}/runs/{run_id}/head"


def receipt_key(run_id: str, op_id: str) -> str:
    return f"{CONTROL_ROOT}/runs/{run_id}/receipts/{op_id}"


def shard_manifest_key(run_id: str, op_id: str) -> str:
    return f"{CONTROL_ROOT}/runs/{run_id}/shards/{op_id}"


def shard_receipt_key(run_id: str, op_id: str, part: int) -> str:
    return receipt_key(run_id, f"{op_id}#p{int(part)}")


def _target_to_json(target: Any) -> Any:
    if isinstance(target, (bytes, bytearray)):
        return {"bytes_hex": bytes(target).hex()}
    return target


def _target_from_json(value: Any) -> Any:
    if isinstance(value, Mapping) and "bytes_hex" in value:
        return bytes.fromhex(str(value["bytes_hex"]))
    return value


def _compare_to_dict(item: Compare) -> Dict[str, Any]:
    return {"key": item.key, "field": item.field, "op": item.op, "target": _target_to_json(item.target)}


def _compare_from_dict(data: Mapping[str, Any]) -> Compare:
    return Compare(str(data["key"]), str(data["field"]), _target_from_json(data.get("target")), str(data.get("op", "=")))


def _write_to_dict(write: PlanWrite) -> Dict[str, Any]:
    return {
        "key": write.key,
        "value": None if write.value is None else write.value.hex(),
        "delete": bool(write.delete),
        "expected_kind": write.expected_kind,
        "expected_revision": int(write.expected_revision),
    }


def _write_from_dict(data: Mapping[str, Any]) -> PlanWrite:
    raw = data.get("value")
    return PlanWrite(
        key=str(data["key"]),
        value=None if raw is None else bytes.fromhex(str(raw)),
        delete=bool(data.get("delete")),
        expected_kind=str(data["expected_kind"]),
        expected_revision=int(data.get("expected_revision", 0)),
    )


def ack_prefix(run_id: str) -> str:
    return f"{CONTROL_ROOT}/runs/{run_id}/acks/"


def ack_key(run_id: str, node_index: int, op_id: str) -> str:
    return f"{ack_prefix(run_id)}{node_index}/{op_id}"


def binding_key(run_id: str) -> str:
    return f"{CONTROL_ROOT}/runs/{run_id}/binding"


def _check_segment(label: str, text: str) -> str:
    if not isinstance(text, str) or not text or "/" in text or " " in text:
        raise ValidationError(label, text, "must be a non-empty path segment without / or spaces")
    return text


def _canonical(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _json_or_none(raw: Optional[bytes]) -> Optional[Any]:
    if raw is None:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return None


def _decode_text(raw: Optional[bytes]) -> Optional[str]:
    if raw is None:
        return None
    return raw.decode("utf-8", "replace")


@dataclass
class SessionLease:
    store: Any
    run_id: str
    session_id: str
    epoch: int
    mode_revision: int
    lease_id: int
    ttl: int
    head_mod_revision: int = 0
    head_version: int = 0
    head_value: Dict[str, Any] = field(default_factory=dict)
    keepalive_enabled: bool = False
    _stop: threading.Event = field(default_factory=threading.Event, repr=False)
    _thread: Optional[threading.Thread] = field(default=None, repr=False)
    lease_lost: bool = False
    renew_error: Optional[str] = None

    def start_keepalive(self, interval: Optional[float] = None) -> None:
        if self._thread is not None:
            return
        self.keepalive_enabled = True
        period = float(interval if interval is not None else max(0.2, self.ttl / 3.0))

        def loop():
            while not self._stop.wait(period):
                try:
                    ttl = self.store.lease_keepalive(self.lease_id)
                except Exception as exc:
                    self.renew_error = str(exc)
                    continue
                if not ttl:
                    self.lease_lost = True
                    return
                self.renew_error = None

        self._thread = threading.Thread(target=loop, name=f"opensn-lease-{self.run_id}", daemon=True)
        self._thread.start()

    def stop_keepalive(self) -> None:
        self._stop.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        self._thread = None


@dataclass
class _PendingCommit:
    plan: Plan
    op_id: str
    receipt_value: Dict[str, Any]
    candidate: Optional[FrameCandidate]


class ControlPlane:
    def __init__(self, store):
        self.store = store
        self.sleep_fn = time.sleep

    # ---- 状态读取 ----
    def read_mode(self):
        raw, meta = self.store.get(MODE_KEY)
        return _decode_text(raw), meta

    def read_owner(self):
        raw, meta = self.store.get(OWNER_KEY)
        return _decode_text(raw), meta

    def read_head(self, run_id: str, revision: Optional[int] = None):
        if revision is None:
            raw, meta = self.store.get(head_key(run_id))
        else:
            raw, meta = self.store.get(head_key(run_id), revision=int(revision))
        return _json_or_none(raw), meta

    def read_receipt(self, run_id: str, op_id: str):
        raw, meta = self.store.get(receipt_key(run_id, op_id))
        if raw is None:
            return None, None
        return _json_or_none(raw), meta

    def mode_info(self) -> Dict[str, Any]:
        mode, meta = self.read_mode()
        owner, owner_meta = self.read_owner()
        run_id = None
        if mode and mode.startswith("managed:"):
            run_id = mode.split(":", 1)[1]
        editable = mode == "manual" and owner is None
        return {
            "mode": mode,
            "mode_revision": meta.mod_revision if meta else 0,
            "owner": owner,
            "owner_epoch": owner_meta.create_revision if owner_meta else 0,
            "run_id": run_id,
            "editable": editable,
            "reason": None
            if editable
            else ("mode missing" if meta is None else ("manual mode has unexpected owner" if owner else "managed")),
        }

    # ---- 初始化与手工写 ----
    def initialize_manual(self) -> TxnResult:
        return self.store.txn([version(MODE_KEY, 0)], [Put(MODE_KEY, b"manual")])

    def manual_guard(self, expected_mode_revision: int):
        return [
            cmp_value(MODE_KEY, "manual"),
            mod(MODE_KEY, int(expected_mode_revision)),
            version(OWNER_KEY, 0),
        ]

    def manual_write(
        self,
        expected_mode_revision: int,
        data_compares: Sequence[Compare],
        puts: Sequence[Put] = (),
        deletes: Sequence[Delete] = (),
    ) -> TxnResult:
        """页面/HTTP 手工写的最终事务守卫。旧 mode 版本或接管期间一律拒绝。"""
        compares = self.manual_guard(expected_mode_revision) + list(data_compares)
        result = self.store.txn(compares, list(puts) + list(deletes))
        if not result.succeeded:
            raise Locked("manual write rejected: mode changed, owner appeared, or data revision stale")
        return result

    # ---- 获取 / 接替 ----
    def acquire(
        self,
        run_id: str,
        ttl: int = 15,
        session_id: Optional[str] = None,
        keepalive: bool = False,
        sleep_fn: Optional[Callable[[float], None]] = None,
    ) -> SessionLease:
        _check_segment("run_id", run_id)
        mode, mode_meta = self.read_mode()
        if mode is None or mode_meta is None:
            raise Locked("control mode is not initialized; run initialize_manual first")
        if mode != "manual":
            raise Locked(f"environment is {mode!r}, not manual")
        owner, owner_meta = self.read_owner()
        if owner is not None:
            raise Locked("manual mode has an unexpected owner; recovery required")
        head_raw, head_meta = self.store.get(head_key(run_id))
        if head_meta is not None:
            raise Locked(f"run_id {run_id!r} has already been used")
        lease = int(self.store.lease_grant(int(ttl)))
        if not lease:
            raise EtcdError("lease grant returned zero")
        session = session_id or uuid.uuid4().hex
        initial_head = {
            "run": run_id,
            "state": "acquired",
            "seq": 0,
            "offset_ns": 0,
            "event_id": None,
            "commit_seq": 0,
            "checkpoint_index": 0,
            "input_version": None,
            "binding_version": None,
        }
        compares = [
            cmp_value(MODE_KEY, "manual"),
            mod(MODE_KEY, mode_meta.mod_revision),
            version(OWNER_KEY, 0),
            version(head_key(run_id), 0),
        ]
        puts = [
            Put(MODE_KEY, f"managed:{run_id}".encode("utf-8")),
            Put(OWNER_KEY, session.encode("utf-8"), lease),
            Put(head_key(run_id), _canonical(initial_head)),
        ]
        try:
            result = self.store.txn(compares, puts)
        except Exception:
            try:
                self.store.lease_revoke(lease)
            except Exception:
                pass
            raise
        if not result.succeeded:
            try:
                self.store.lease_revoke(lease)
            except Exception:
                pass
            cur_mode, _ = self.read_mode()
            cur_owner, _ = self.read_owner()
            if cur_mode != "manual":
                raise Locked(f"environment was taken over as {cur_mode!r}")
            if cur_owner is not None:
                raise Locked("manual mode has an unexpected owner")
            raise Locked("run_id or mode state changed during acquire")
        revision = int(result.revision)
        if not revision:
            owner_raw, owner_meta2 = self.store.get(OWNER_KEY)
            revision = int(owner_meta2.create_revision) if owner_meta2 else 0
        lease_obj = SessionLease(
            store=self.store,
            run_id=run_id,
            session_id=session,
            epoch=revision,
            mode_revision=revision,
            lease_id=lease,
            ttl=int(ttl),
            head_mod_revision=revision,
            head_version=1,
            head_value=dict(initial_head),
        )
        if keepalive:
            lease_obj.start_keepalive()
        return lease_obj

    def takeover(
        self,
        run_id: str,
        ttl: int = 15,
        session_id: Optional[str] = None,
        keepalive: bool = False,
        expected_mode_revision: Optional[int] = None,
    ) -> SessionLease:
        """owner Lease 过期后的显式接替：模式保持 managed:<run>，签发新任期。"""
        _check_segment("run_id", run_id)
        mode, mode_meta = self.read_mode()
        if mode != f"managed:{run_id}" or mode_meta is None:
            raise Locked("takeover requires durable managed:<run> mode")
        if expected_mode_revision is not None and int(expected_mode_revision) != mode_meta.mod_revision:
            raise Locked("mode revision changed before takeover")
        owner, owner_meta = self.read_owner()
        if owner is not None:
            raise Locked("owner still alive; cannot take over")
        head, head_meta = self.read_head(run_id)
        if head_meta is None or head is None:
            raise Locked("run head metadata is missing")
        lease = int(self.store.lease_grant(int(ttl)))
        if not lease:
            raise EtcdError("lease grant returned zero")
        session = session_id or uuid.uuid4().hex
        compares = [
            cmp_value(MODE_KEY, f"managed:{run_id}"),
            mod(MODE_KEY, mode_meta.mod_revision),
            version(OWNER_KEY, 0),
            mod(head_key(run_id), head_meta.mod_revision),
        ]
        puts = [
            Put(MODE_KEY, f"managed:{run_id}".encode("utf-8")),
            Put(OWNER_KEY, session.encode("utf-8"), lease),
        ]
        try:
            result = self.store.txn(compares, puts)
        except Exception:
            try:
                self.store.lease_revoke(lease)
            except Exception:
                pass
            raise
        if not result.succeeded:
            try:
                self.store.lease_revoke(lease)
            except Exception:
                pass
            raise Locked("takeover failed: mode/owner/head changed concurrently")
        revision = int(result.revision)
        lease_obj = SessionLease(
            store=self.store,
            run_id=run_id,
            session_id=session,
            epoch=revision,
            mode_revision=revision,
            lease_id=lease,
            ttl=int(ttl),
            head_mod_revision=int(head_meta.mod_revision),
            head_version=int(head_meta.version),
            head_value=dict(head if isinstance(head, dict) else {}),
        )
        if keepalive:
            lease_obj.start_keepalive()
        return lease_obj

    # ---- 守卫 ----
    @staticmethod
    def guard_compares(session: SessionLease) -> List[Compare]:
        return [
            cmp_value(MODE_KEY, f"managed:{session.run_id}"),
            mod(MODE_KEY, session.mode_revision),
            create(OWNER_KEY, session.epoch),
            cmp_value(OWNER_KEY, session.session_id),
        ]

    def verify_owner(self, session: SessionLease) -> Tuple[bool, str]:
        mode, mode_meta = self.read_mode()
        if mode != f"managed:{session.run_id}":
            return False, f"mode is {mode!r}"
        if mode_meta is None or mode_meta.mod_revision != session.mode_revision:
            return False, "mode revision changed"
        owner, owner_meta = self.read_owner()
        if owner is None:
            return False, "owner lease missing/expired"
        if owner_meta.create_revision != session.epoch:
            return False, "owner epoch changed"
        if owner != session.session_id:
            return False, "owner session changed"
        return True, ""

    # ---- 交还 ----
    def handoff(self, session: SessionLease, head_mod_revision: int) -> TxnResult:
        compares = self.guard_compares(session) + [mod(head_key(session.run_id), int(head_mod_revision))]
        puts = [Put(MODE_KEY, b"manual")]
        deletes = [Delete(OWNER_KEY)]
        result = self.store.txn(compares, puts + deletes)
        if not result.succeeded:
            valid, reason = self.verify_owner(session)
            if not valid:
                raise Locked(f"handoff rejected: {reason}")
            raise Locked("handoff rejected: head changed or pending operation")
        return result


class Controller:
    """实验控制器：持有显式租约，本地草稿计划，原子提交并处理未知结果。"""

    def __init__(
        self,
        store=None,
        endpoints=None,
        *,
        client_id: Optional[str] = None,
        run_id: str = "",
        ttl: int = 15,
        keepalive: bool = True,
        prefixes: Optional[Sequence[str]] = None,
        max_txn_ops: Optional[int] = 120,
        max_txn_bytes: Optional[int] = 1_500_000,
        supports_acks: bool = False,
        strict_acks: bool = False,
        allow_shards: bool = False,
        sleep_fn: Callable[[float], None] = time.sleep,
    ):
        self._owns_store = store is None
        if store is None:
            store = PythonEtcdStore(endpoints=endpoints)
        self.store = store
        self.control = ControlPlane(store)
        self.sleep_fn = sleep_fn
        self.client_id = client_id or uuid.uuid4().hex[:12]
        self.run_id = run_id
        self.ttl = int(ttl)
        self.keepalive = bool(keepalive)
        self.supports_acks = bool(supports_acks)
        self.strict_acks = bool(strict_acks)
        self.allow_shards = bool(allow_shards)
        if prefixes is None:
            prefixes = list(keys.SNAPSHOT_PREFIXES)
        self.workspace = Workspace(
            store=store,
            prefixes=list(prefixes),
            client_id=self.client_id,
            max_txn_ops=None,
            max_txn_bytes=None,
        )
        self.max_txn_ops = max_txn_ops
        self.max_txn_bytes = max_txn_bytes
        self.session: Optional[SessionLease] = None
        self._head_mod = 0
        self._head_version = 0
        self._head_value: Dict[str, Any] = {}
        self._memory_progress: Dict[str, Any] = {"seq": 0, "offset_ns": 0, "event_id": None}
        self._candidate: Optional[FrameCandidate] = None
        self._pending_commits: Dict[str, _PendingCommit] = {}
        self._checkpoint_index = 0
        self._scenario: Optional[Scenario] = None
        self._binding: Optional[Binding] = None
        self._validator: Optional[TraceValidator] = None
        self._binding_version: Optional[str] = None
        self._max_generation: int = 0
        self._committed_seq = 0
        self._needs_recovery = False
        self._shard_states: Dict[str, Dict[str, Any]] = {}
        self._plan_allows_shards = False

    @classmethod
    def connect_etcd(cls, endpoints=None, **kwargs) -> "Controller":
        return cls(store=None, endpoints=endpoints, **kwargs)

    @classmethod
    def from_env(cls, **kwargs) -> "Controller":
        return cls(endpoints=None, **kwargs)

    def initialize_manual(self) -> TxnResult:
        result = self.control.initialize_manual()
        if not result.succeeded:
            mode, _ = self.control.read_mode()
            if mode == "manual":
                return result
            raise Locked(f"control mode already initialized as {mode!r}")
        return result

    # ---- 生命周期 ----
    @property
    def view(self):
        return self.workspace.view

    @property
    def committed_seq(self) -> int:
        return int(self._committed_seq)

    @property
    def has_pending_commits(self) -> bool:
        return bool(self._pending_commits)

    def _require_session(self) -> SessionLease:
        if self.session is None:
            raise Locked("no active write session; call acquire(run_id) or takeover(run_id)")
        return self.session

    def _load_head_progress(self, head: Optional[Mapping[str, Any]]) -> None:
        head = dict(head or {})
        self._head_value = head
        self._memory_progress = {
            "seq": int(head.get("seq", 0) or 0),
            "offset_ns": int(head.get("offset_ns", 0) or 0),
            "event_id": head.get("event_id"),
        }
        self._checkpoint_index = int(head.get("checkpoint_index", 0) or 0)
        self._committed_seq = int(head.get("seq", 0) or 0)

    def acquire(self, run_id: str, *, ttl: Optional[int] = None, session_id: Optional[str] = None, keepalive: Optional[bool] = None) -> "Controller":
        _check_segment("run_id", run_id)
        lease = self.control.acquire(
            run_id,
            ttl=self.ttl if ttl is None else int(ttl),
            session_id=session_id,
            keepalive=self.keepalive if keepalive is None else bool(keepalive),
        )
        self.session = lease
        self.run_id = run_id
        self._head_mod = lease.head_mod_revision
        self._head_version = lease.head_version
        self._load_head_progress(lease.head_value)
        self.workspace.run_id = run_id
        self.workspace.epoch = lease.epoch
        self.workspace.session_id = lease.session_id
        self.workspace.progress_token = self._head_mod
        return self

    def takeover(self, run_id: str, *, ttl: Optional[int] = None, session_id: Optional[str] = None, keepalive: Optional[bool] = None, expected_mode_revision: Optional[int] = None) -> "Controller":
        lease = self.control.takeover(
            run_id,
            ttl=self.ttl if ttl is None else int(ttl),
            session_id=session_id,
            keepalive=self.keepalive if keepalive is None else bool(keepalive),
            expected_mode_revision=expected_mode_revision,
        )
        self.session = lease
        self.run_id = run_id
        self._head_mod = lease.head_mod_revision
        self._head_version = lease.head_version
        self._load_head_progress(lease.head_value)
        self.workspace.run_id = run_id
        self.workspace.epoch = lease.epoch
        self.workspace.session_id = lease.session_id
        self.workspace.progress_token = self._head_mod
        return self

    def _hydrate_validator_from_head(self) -> None:
        if self._validator is None or self._scenario is None or self._binding is None:
            return
        head = self._head_value or {}
        progress_seq = int(head.get("seq", 0) or 0)
        vmeta = head.get("validator_state")
        if not vmeta:
            if progress_seq > 0:
                self._needs_recovery = True
                self._committed_seq = max(self._committed_seq, progress_seq)
            else:
                self._needs_recovery = False
                self._committed_seq = 0
            return
        if not isinstance(vmeta, Mapping):
            raise ContractError("InvalidField", "head validator_state is invalid")
        sid = vmeta.get("scenario_id")
        bv = vmeta.get("binding_version")
        gen = vmeta.get("generation")
        if sid != self._scenario.scenario_id or bv != self._binding_version:
            raise ContractError("BindingMismatch", "persisted progress does not match scenario/binding")
        if gen is not None and int(gen) != int(self._max_generation):
            raise ContractError("StaleGeneration", "persisted progress generation does not match binding")
        state = vmeta.get("state", vmeta)
        self._validator.load_state(state)
        self._committed_seq = self._validator.expected_seq - 1
        expected_head_seq = int(head.get("seq", 0) or 0)
        if expected_head_seq > 0 and self._committed_seq != expected_head_seq:
            raise Locked("persisted validator state does not match head progress")
        self._needs_recovery = False

    def sync(self, *, allow_rebase: bool = False, prefixes: Optional[Sequence[str]] = None) -> BaseState:
        base = self.workspace.sync(store=self.store, prefixes=prefixes, allow_rebase=allow_rebase)
        run_id = self.session.run_id if self.session is not None else self.run_id
        if run_id:
            raw, meta = self.store.get(head_key(run_id), revision=base.revision)
            if meta is not None:
                self._head_mod = meta.mod_revision
                self._head_version = meta.version
                self._load_head_progress(_json_or_none(raw))
            if self.session is not None:
                self.session.head_mod_revision = self._head_mod
                self.session.head_version = self._head_version
                self.session.head_value = dict(self._head_value)
        self.workspace.progress_token = self._head_mod
        if self._validator is not None:
            self._hydrate_validator_from_head()
        return base

    def declare(
        self,
        *,
        initial_state: Any = None,
        binding: Any = None,
        patches: Optional[Dict[str, Dict[str, Any]]] = None,
        replaces: Optional[Dict[str, Any]] = None,
        deletes: Optional[Iterable[str]] = None,
    ) -> None:
        if initial_state is not None and binding is not None:
            scenario = initial_state if isinstance(initial_state, Scenario) else parse_scenario(initial_state)
            bound = binding if isinstance(binding, Binding) else parse_binding(binding, scenario)
            self._scenario = scenario
            self._binding = bound
            self._validator = TraceValidator(scenario, bound)
            self._binding_version = bound.binding_version
            self._max_generation = max((link.generation for link in scenario.links.values()), default=0)
            self._candidate = None
            if self._head_value or self._memory_progress.get("seq", 0):
                self._hydrate_validator_from_head()
            if self._committed_seq == 0 and not self._needs_recovery:
                for logical_id, link in scenario.links.items():
                    keys_info = physical_link_keys(scenario, bound, logical_id)
                    for side, (_endpoint, _node, physical_key) in enumerate(keys_info):
                        desired = convert_link_row(link.initial[side])
                        if self.workspace.view.obj(physical_key) != desired:
                            self.workspace.declare_replace(physical_key, desired)
        elif initial_state is not None:
            desired = getattr(initial_state, "initial", initial_state)
            if isinstance(desired, dict):
                for key, val in desired.items():
                    self.workspace.declare_replace(key, val)
            else:
                raise ValidationError("initial_state", type(initial_state), "expect scenario/binding or mapping")
        if patches:
            for key, fields in patches.items():
                self.workspace.declare_patch(key, fields)
        if replaces:
            for key, val in replaces.items():
                self.workspace.declare_replace(key, val)
        if deletes:
            for key in deletes:
                self.workspace.declare_delete(key)

    def recover_frames(self, frames: Sequence[Dict[str, Any]]) -> None:
        """持久状态缺失时，用本地帧历史重演到已确认进度；不发任何业务写。"""
        self._require_contract()
        if not self._needs_recovery:
            return
        target = int(self._committed_seq)
        for frame in frames:
            seq = frame.get("seq") if isinstance(frame, Mapping) else None
            if isinstance(seq, int) and seq <= target:
                candidate = self._validator.preview(frame)
                self._validator.commit_candidate(candidate)
        if self._validator.expected_seq - 1 < target:
            raise Locked("history frames do not reach persisted progress")
        self._committed_seq = self._validator.expected_seq - 1
        self._needs_recovery = False

    def declare_patch(self, key: str, fields: Dict[str, Any]) -> None:
        self.workspace.declare_patch(key, fields)

    def declare_replace(self, key: str, value: Any) -> None:
        self.workspace.declare_replace(key, value)

    def declare_delete(self, key: str) -> None:
        self.workspace.declare_delete(key)

    def declare_lifecycle(self, running: bool = True) -> None:
        flag = bool(running)
        config_key = keys.EMULATION_CONFIG
        if self.workspace.view.exists(config_key):
            self.workspace.declare_patch(config_key, {"running": flag})
        else:
            self.workspace.declare_replace(config_key, {"running": flag, "type_config": {}})
        for key in self.workspace.view.keys("/node_"):
            if "/instances/" in key:
                obj = self.workspace.view.obj(key)
                if isinstance(obj, dict):
                    self.workspace.declare_patch(key, {"start": flag})
            elif "/links/" in key:
                obj = self.workspace.view.obj(key)
                if isinstance(obj, dict):
                    self.workspace.declare_patch(key, {"enable": flag})

    # ---- 轨迹 stage / plan ----
    def _require_contract(self):
        if self._scenario is None or self._binding is None or self._validator is None:
            raise ValidationError("contract", None, "call declare(initial_state=scenario, binding=binding) first")

    def _candidate_meta(self) -> Dict[str, Any]:
        if self._candidate is None:
            return {}
        update = self._candidate.update
        state_export = self._validator.export_candidate_state(self._candidate)
        return {
            "seq": update.seq,
            "offset_ns": update.offset_ns,
            "event_id": update.event_id,
            "kind": update.kind,
            "requires_ack": bool(update.event_id is not None),
            "input_version": getattr(self._scenario, "scenario_id", None),
            "binding_version": self._binding_version,
            "generation": self._max_generation,
            "validator_state": {
                "scenario_id": getattr(self._scenario, "scenario_id", None),
                "binding_version": self._binding_version,
                "generation": self._max_generation,
                "state": state_export,
            },
        }

    def stage(self, frame: Dict[str, Any]) -> FrameUpdate:
        self._require_contract()
        if self.workspace.base is None:
            raise NotSynced("workspace is not synced; call sync() before stage()")
        if self._pending_commits or self._has_unresolved_shards():
            raise Locked("unresolved pending commit; resolve it before staging a new frame")
        if self._candidate is not None:
            raise Conflict("stage", 0)
        if self._needs_recovery:
            raise Locked("controller needs history frames to recover before staging")
        candidate = self._validator.preview(frame)
        for key, value in candidate.update.puts.items():
            self.workspace.declare_replace(key, value)
        self._candidate = candidate
        return candidate.update

    def _plan_limits(self):
        return self.max_txn_ops, self.max_txn_bytes

    def _plan_over_budget(self, plan: Plan) -> bool:
        max_ops, max_bytes = self._plan_limits()
        if max_ops is not None and plan.op_count > int(max_ops):
            return True
        if max_bytes is not None and plan.total_bytes > int(max_bytes):
            return True
        return False

    def _is_splittable(self, plan: Plan) -> bool:
        if plan.meta.get("event_id") or plan.meta.get("checkpoint"):
            return False
        for write in plan.writes:
            if not write.key.startswith("/position/"):
                return False
        return bool(plan.writes)

    def plan(self, *, dependencies: Sequence[str] = (), allow_shards: Optional[bool] = None) -> Plan:
        if self.workspace.base is None:
            raise NotSynced("workspace is not synced; call sync() first")
        meta = self._candidate_meta()
        plan = self.workspace.plan(
            dependencies=dependencies,
            meta=meta,
            input_version=meta.get("input_version"),
            binding_version=meta.get("binding_version"),
            progress_token=self._head_mod,
        )
        effective_shards = self.allow_shards if allow_shards is None else bool(allow_shards)
        self._plan_allows_shards = effective_shards
        over = self._plan_over_budget(plan)
        if over:
            if not effective_shards:
                max_ops, max_bytes = self._plan_limits()
                if max_ops is not None and plan.op_count > int(max_ops):
                    raise TooLarge(plan.op_count, int(max_ops), "ops")
                raise TooLarge(plan.total_bytes, int(max_bytes or 0), "bytes")
            # 提前验证可拆分预算，不可拆分时在发网络前失败。
            self._split_plan_operations(plan)
        return plan

    def _has_unresolved_shards(self) -> bool:
        return any(state.get("unknown_part") is not None for state in self._shard_states.values())

    def discard(self) -> None:
        if self._pending_commits or self._has_unresolved_shards():
            raise Locked("cannot discard while a commit result is unresolved")
        self._candidate = None
        self.workspace.discard()

    # ---- 提交 ----
    def _head_from_meta(self, base_head: Optional[Mapping[str, Any]], meta: Mapping[str, Any], op_id: str, run_id: str) -> Dict[str, Any]:
        head = dict(base_head or {})
        head.pop("pending_shards", None)
        meta = thaw_meta(meta) if not isinstance(meta, dict) else meta
        if meta.get("seq") is not None:
            head["seq"] = int(meta["seq"])
            head["offset_ns"] = int(meta.get("offset_ns", 0) or 0)
            head["event_id"] = meta.get("event_id")
        elif "seq" not in head:
            head["seq"] = 0
            head["offset_ns"] = 0
            head["event_id"] = None
        if meta.get("checkpoint"):
            head["checkpoint_index"] = int(meta.get("checkpoint_index", 0) or 0)
        if meta.get("validator_state") is not None:
            head["validator_state"] = thaw_meta(meta.get("validator_state"))
        head["commit_seq"] = int(head.get("commit_seq", 0) or 0) + 1
        head["last_op_id"] = op_id
        head["run"] = run_id
        if meta.get("input_version") is not None or "input_version" not in head:
            head["input_version"] = meta.get("input_version", head.get("input_version"))
        if meta.get("binding_version") is not None or "binding_version" not in head:
            head["binding_version"] = meta.get("binding_version", head.get("binding_version"))
        if meta.get("generation") is not None:
            head["generation"] = int(meta.get("generation") or 0)
        if meta.get("kind"):
            head["last_kind"] = meta.get("kind")
        head["state"] = "event_committed" if meta.get("event_id") else "committed"
        return head

    def _next_head_value(self, plan: Plan, op_id: str) -> Dict[str, Any]:
        return self._head_from_meta(
            self._head_value,
            thaw_meta(plan.meta or {}),
            op_id,
            self.session.run_id if self.session else self.run_id,
        )

    def _validate_plan_binding(self, plan: Plan) -> None:
        session = self._require_session()
        plan.verify_integrity()
        if not plan.client_id or plan.client_id != self.workspace.client_id:
            raise Locked("plan belongs to another client")
        if plan.run_id != session.run_id:
            raise Locked("plan belongs to a different run")
        if plan.epoch != session.epoch:
            raise Locked("plan epoch does not match current lease epoch")
        if plan.session_id != session.session_id:
            raise Locked("plan session does not match current owner session")
        if plan.base_revision != self.workspace.base.revision or plan.draft_generation != self.workspace.draft.generation:
            raise Conflict("workspace", 0)
        token_ok = (plan.progress_token == self._head_mod) or (plan.progress_token == self.workspace.progress_token)
        if not token_ok:
            for pending in self._pending_commits.values():
                if pending.plan.integrity == plan.integrity and pending.plan.progress_token == plan.progress_token:
                    token_ok = True
                    break
        if not token_ok:
            raise Conflict("head", 0)
        meta = plan.meta or {}
        if meta.get("seq") is not None and not meta.get("checkpoint"):
            if self._candidate is None or int(meta.get("seq")) != self._candidate.update.seq:
                raise Conflict("stage", 0)

    def _check_no_control_writes(self, plan: Plan) -> None:
        for write in plan.writes:
            if write.key.startswith(CONTROL_ROOT):
                raise Locked("plans may not write reserved control keys")

    def _affected_nodes(self, plan: Plan) -> List[int]:
        import re

        nodes = set()
        pattern = re.compile(r"^/node_(\d+)/")
        for write in plan.writes:
            m = pattern.match(write.key)
            if m:
                nodes.add(int(m.group(1)))
                continue
            if write.key.startswith("/position/") and self.workspace.base is not None:
                inst_id = write.key[len("/position/"):]
                for key in self.workspace.view.keys("/node_"):
                    if key.endswith("/instances/" + inst_id):
                        m = pattern.match(key)
                        if m:
                            nodes.add(int(m.group(1)))
                        obj = self.workspace.view.obj(key)
                        if isinstance(obj, dict) and isinstance(obj.get("node_index"), int):
                            nodes.add(int(obj["node_index"]))
        return sorted(nodes)

    def _confirm_success(
        self,
        plan: Plan,
        op_id: str,
        head_value: Dict[str, Any],
        revision: int,
        *,
        idempotent: bool = False,
        candidate: Optional[FrameCandidate] = None,
        skip_keys: Optional[Set[str]] = None,
        confirmed_parts: Tuple[int, ...] = (),
    ) -> CommitResult:
        self._head_mod = int(revision)
        self._head_version = int(self._head_version) + 1
        self._head_value = dict(head_value)
        if self.session is not None:
            self.session.head_mod_revision = int(revision)
            self.session.head_version = self._head_version
            self.session.head_value = dict(head_value)
        self.workspace.progress_token = int(revision)
        self.workspace.confirm_plan(plan, int(revision), skip_keys=skip_keys)
        meta = plan.meta or {}
        cand = self._candidate if candidate is None else candidate
        if cand is not None and meta.get("seq") is not None and int(meta.get("seq")) == cand.update.seq:
            self._validator.commit_candidate(cand)
            self._committed_seq = self._validator.expected_seq - 1
            self._candidate = None
        if meta.get("seq") is not None:
            self._memory_progress = {
                "seq": int(meta.get("seq", 0) or 0),
                "offset_ns": int(meta.get("offset_ns", 0) or 0),
                "event_id": meta.get("event_id"),
            }
            self._committed_seq = max(self._committed_seq, int(meta.get("seq", 0) or 0))
        if meta.get("checkpoint"):
            self._checkpoint_index = max(self._checkpoint_index, int(meta.get("checkpoint_index", 0) or 0))
        self._pending_commits.pop(op_id, None)
        return CommitResult(
            status="complete",
            op_id=op_id,
            revision=int(revision),
            intent=plan.intent,
            idempotent=idempotent,
            writes=len(plan.writes),
            event_id=meta.get("event_id"),
            frame_seq=meta.get("seq"),
            offset_ns=meta.get("offset_ns"),
            confirmed_parts=confirmed_parts,
        )

    def _head_matches_receipt(self, head: Optional[Mapping[str, Any]], receipt: Mapping[str, Any], op_id: str) -> bool:
        if not isinstance(head, Mapping):
            return False
        return head.get("last_op_id") == op_id and int(head.get("commit_seq", -1) or -1) == int(receipt.get("commit_seq", -2) or -2)

    def _confirm_from_receipt(
        self,
        plan: Optional[Plan],
        op_id: str,
        receipt: Mapping[str, Any],
        revision: int,
        current_head: Optional[Mapping[str, Any]],
    ) -> CommitResult:
        if not self._head_matches_receipt(current_head, receipt, op_id):
            # 历史回执已被后续提交取代：不得覆盖当前 Base / 进度
            if plan is not None:
                self._pending_commits.pop(op_id, None)
            return CommitResult(
                status="complete",
                op_id=op_id,
                revision=int(revision),
                intent=receipt.get("intent", ""),
                idempotent=True,
                superseded=True,
                writes=int(receipt.get("writes", 0) or 0),
                event_id=receipt.get("event_id"),
                frame_seq=receipt.get("seq"),
                offset_ns=receipt.get("offset_ns"),
            )
        head_value = dict(current_head or {})
        pending = self._pending_commits.get(op_id)
        candidate = pending.candidate if pending is not None else self._candidate
        if plan is not None and self.workspace.base is not None:
            can_confirm = (
                plan.base_revision == self.workspace.base.revision
                and plan.draft_generation == self.workspace.draft.generation
            )
            if can_confirm:
                head_value["last_op_id"] = op_id
                result = self._confirm_success(
                    plan,
                    op_id,
                    head_value,
                    revision,
                    idempotent=True,
                    candidate=candidate,
                )
                head_now = dict(current_head or {})
                self._head_value = head_now
                if self.session is not None:
                    self.session.head_value = dict(head_now)
                return result
        if plan is not None:
            self._pending_commits.pop(op_id, None)
        return CommitResult(
            status="complete",
            op_id=op_id,
            revision=int(revision),
            intent=receipt.get("intent", ""),
            idempotent=True,
            writes=int(receipt.get("writes", 0) or 0),
            event_id=receipt.get("event_id"),
            frame_seq=receipt.get("seq"),
            offset_ns=receipt.get("offset_ns"),
        )

    def commit(self, plan: Plan, op_id: Optional[str] = None) -> CommitResult:
        session = self._require_session()
        op_id = _check_segment("op_id", op_id or plan.plan_id)
        self._validate_plan_binding(plan)
        self._check_no_control_writes(plan)

        if self._pending_commits:
            pending = self._pending_commits.get(op_id)
            if (
                pending is None
                or pending.plan.plan_id != plan.plan_id
                or pending.plan.intent != plan.intent
                or pending.plan.integrity != plan.integrity
            ):
                raise Locked("unresolved pending operation; only resolve or resend the same transaction")

        # 空状态提交：0 次业务/存储请求，不声称仍持锁或远端最新。
        if plan.empty:
            meta = plan.meta or {}
            candidate = self._candidate
            if candidate is not None and meta.get("seq") is not None and int(meta.get("seq")) == candidate.update.seq:
                self._validator.commit_candidate(candidate)
                self._committed_seq = self._validator.expected_seq - 1
                self._candidate = None
            self._memory_progress = {
                "seq": int(meta.get("seq", self._memory_progress.get("seq", 0)) or 0),
                "offset_ns": int(meta.get("offset_ns", self._memory_progress.get("offset_ns", 0)) or 0),
                "event_id": meta.get("event_id", self._memory_progress.get("event_id")),
            }
            if plan.draft_generation == self.workspace.draft.generation:
                self.workspace.discard()
            return CommitResult(
                status="no_changes",
                op_id=op_id,
                intent=plan.intent,
                writes=0,
                frame_seq=meta.get("seq"),
                offset_ns=meta.get("offset_ns"),
                event_id=meta.get("event_id"),
            )

        if self._plan_over_budget(plan):
            if self.allow_shards or self._plan_allows_shards:
                return self._commit_sharded(plan, op_id)
            max_ops, max_bytes = self._plan_limits()
            if max_ops is not None and plan.op_count > int(max_ops):
                raise TooLarge(plan.op_count, int(max_ops), "ops")
            raise TooLarge(plan.total_bytes, int(max_bytes or 0), "bytes")

        if self.strict_acks and plan.meta.get("requires_ack") and not self.supports_acks:
            raise Unsupported("strict mode requires daemon execution acknowledgements")

        if session.lease_lost:
            raise Locked("lease keepalive reported lost; resolve pending operations and sync/takeover")

        meta = plan.meta or {}
        head_value = self._next_head_value(plan, op_id)
        head_bytes = _canonical(head_value)
        affected_nodes = self._affected_nodes(plan)
        receipt_value = {
            "version": 2,
            "op_id": op_id,
            "run": session.run_id,
            "intent": plan.intent,
            "seq": meta.get("seq"),
            "offset_ns": meta.get("offset_ns"),
            "event_id": meta.get("event_id"),
            "kind": meta.get("kind"),
            "commit_seq": head_value.get("commit_seq"),
            "writes": len(plan.writes),
            "generation": meta.get("generation"),
            "affected_nodes": affected_nodes,
        }
        receipt_bytes = _canonical(receipt_value)
        rkey = receipt_key(session.run_id, op_id)
        compares = (
            self.control.guard_compares(session)
            + [mod(head_key(session.run_id), int(self._head_mod)), version(rkey, 0)]
            + list(plan.compares)
        )
        success: List[Any] = []
        for write in plan.writes:
            if write.delete:
                success.append(Delete(write.key))
            else:
                success.append(Put(write.key, write.value or b""))
        success.append(Put(head_key(session.run_id), head_bytes))
        success.append(Put(rkey, receipt_bytes))

        try:
            result = self.store.txn(compares, success)
        except Exception as exc:
            self._pending_commits[op_id] = _PendingCommit(
                plan=plan,
                op_id=op_id,
                receipt_value=receipt_value,
                candidate=self._candidate,
            )
            return CommitResult(
                status="unknown",
                op_id=op_id,
                intent=plan.intent,
                writes=len(plan.writes),
                event_id=meta.get("event_id"),
                reason=str(exc),
                frame_seq=meta.get("seq"),
                offset_ns=meta.get("offset_ns"),
            )

        if result.succeeded:
            revision = int(result.revision or 0)
            if not revision:
                _r, rmeta = self.control.read_receipt(session.run_id, op_id)
                revision = int(rmeta.mod_revision) if rmeta else 0
            return self._confirm_success(plan, op_id, head_value, revision)

        # 事务失败：先核对当前持有关系；旧任期一律拒绝（即使存在历史回执）。
        valid, reason = self.control.verify_owner(session)
        if not valid:
            self._pending_commits.pop(op_id, None)
            raise Locked(f"commit rejected: {reason}")
        receipt, rmeta = self.control.read_receipt(session.run_id, op_id)
        if receipt is not None:
            if receipt.get("intent") != plan.intent:
                raise IdReuse(op_id)
            revision = int(rmeta.mod_revision) if rmeta else 0
            head_now, head_meta = self.control.read_head(session.run_id)
            if head_meta is not None:
                self._head_mod = head_meta.mod_revision
                self._head_version = head_meta.version
            return self._confirm_from_receipt(plan, op_id, receipt, revision, head_now)
        head_now, head_meta = self.control.read_head(session.run_id)
        if head_meta is not None and head_meta.mod_revision != self._head_mod:
            self._pending_commits.pop(op_id, None)
            raise Conflict(head_key(session.run_id), 1)
        changed = self._first_changed_key(plan)
        self._pending_commits.pop(op_id, None)
        if changed is not None:
            raise Conflict(changed, 1)
        raise Conflict(head_key(session.run_id), 1)

    def _split_plan_operations(self, plan: Plan) -> List[Tuple[List[PlanWrite], List[Compare]]]:
        max_ops = int(self.max_txn_ops) if self.max_txn_ops is not None else 10 ** 9
        max_bytes = int(self.max_txn_bytes) if self.max_txn_bytes is not None else 10 ** 12
        meta = plan.meta or {}
        if meta.get("event_id") or meta.get("checkpoint"):
            raise TooLarge(plan.op_count, max_ops, "ops")
        write_keys = {w.key for w in plan.writes}
        compare_map: Dict[str, List[Compare]] = {}
        dep_compares: List[Compare] = []
        for cmp in plan.compares:
            if cmp.key in write_keys:
                compare_map.setdefault(cmp.key, []).append(cmp)
            else:
                dep_compares.append(cmp)

        def cmp_bytes(c: Compare) -> int:
            if c.field == "value":
                return len(c.key.encode("utf-8")) + len(to_bytes(c.target))
            return len(c.key.encode("utf-8")) + 8

        def cost(writes: Sequence[PlanWrite], comps: Sequence[Compare]) -> Tuple[int, int]:
            ops = len(writes) + len(comps)
            nbytes = sum(len(w.key.encode("utf-8")) + len(w.value or b"") for w in writes)
            nbytes += sum(cmp_bytes(c) for c in comps)
            return ops, nbytes

        def check_fit(writes: Sequence[PlanWrite], comps: Sequence[Compare]) -> None:
            ops, nbytes = cost(writes, comps)
            if ops > max_ops:
                raise TooLarge(ops, max_ops, "ops")
            if nbytes > max_bytes:
                raise TooLarge(nbytes, max_bytes, "bytes")

        units: List[Tuple[List[PlanWrite], List[Compare]]] = []
        # 结构类业务写（实例/链路记录/配置等）保持为一个原子组
        other_writes = [
            w for w in plan.writes
            if not w.key.startswith("/position/") and "/link_parameter/" not in w.key
        ]
        if other_writes:
            other_compares = [c for w in other_writes for c in compare_map.get(w.key, [])]
            units.append((list(other_writes), other_compares))
        # 同一逻辑链路的两端 link_parameter 成对更新保持原子，不同链路可独立分片
        link_groups: Dict[str, List[PlanWrite]] = {}
        for w in plan.writes:
            if "/link_parameter/" in w.key:
                link_id = w.key.split("/link_parameter/", 1)[1]
                link_groups.setdefault(link_id, []).append(w)
        for link_id in sorted(link_groups, key=lambda k: k.encode("utf-8")):
            ws = list(link_groups[link_id])
            comps = [c for w in ws for c in compare_map.get(w.key, [])]
            units.append((ws, comps))
        # 位置更新逐条独立可分片
        for w in plan.writes:
            if w.key.startswith("/position/"):
                units.append(([w], list(compare_map.get(w.key, []))))
        if not units:
            raise TooLarge(plan.op_count, max_ops, "ops")
        if dep_compares:
            if other_writes:
                units[0][1].extend(dep_compares)
            else:
                units[0][1].extend(dep_compares)

        shards: List[Tuple[List[PlanWrite], List[Compare]]] = []
        cur_writes: List[PlanWrite] = []
        cur_compares: List[Compare] = []
        cur_ops = 0
        cur_bytes = 0
        for ws, comps in units:
            check_fit(ws, comps)
            ops, nbytes = cost(ws, comps)
            if cur_writes and (cur_ops + ops > max_ops or cur_bytes + nbytes > max_bytes):
                shards.append((cur_writes, cur_compares))
                cur_writes, cur_compares, cur_ops, cur_bytes = [], [], 0, 0
            cur_writes.extend(ws)
            cur_compares.extend(comps)
            cur_ops += ops
            cur_bytes += nbytes
        if cur_writes:
            shards.append((cur_writes, cur_compares))
        if not shards:
            raise TooLarge(plan.op_count, max_ops, "ops")
        return shards

    @staticmethod
    def _serialize_parts(parts: Sequence[Tuple[Sequence[PlanWrite], Sequence[Compare]]]) -> List[Dict[str, Any]]:
        return [
            {
                "index": idx,
                "writes": [_write_to_dict(w) for w in writes],
                "compares": [_compare_to_dict(c) for c in compares],
            }
            for idx, (writes, compares) in enumerate(parts)
        ]

    @staticmethod
    def _deserialize_parts(parts_json: Sequence[Mapping[str, Any]]) -> List[Tuple[List[PlanWrite], List[Compare]]]:
        parts: List[Tuple[List[PlanWrite], List[Compare]]] = []
        for item in sorted(parts_json, key=lambda p: int(p.get("index", 0))):
            writes = [_write_from_dict(w) for w in item.get("writes", [])]
            compares = [_compare_from_dict(c) for c in item.get("compares", [])]
            parts.append((writes, compares))
        return parts

    def _build_manifest(self, plan: Plan, parts: Sequence[Tuple[Sequence[PlanWrite], Sequence[Compare]]], op_id: str, run_id: str):
        manifest = {
            "version": 1,
            "op_id": op_id,
            "run": run_id,
            "plan_id": plan.plan_id,
            "intent": plan.intent,
            "meta": thaw_meta(plan.meta or {}),
            "write_count": len(plan.writes),
            "total_parts": len(parts),
            "affected_nodes": self._affected_nodes(plan),
            "parts": self._serialize_parts(parts),
        }
        return manifest, _canonical(manifest)

    def _apply_shard_local(self, state: Dict[str, Any], part_index: int, revision: int) -> None:
        part_writes = state["parts"][part_index][0]
        applied_keys: Set[str] = state.setdefault("applied_keys", set())
        new_writes = [w for w in part_writes if w.key not in applied_keys]
        if new_writes and self.workspace.base is not None:
            self.workspace.apply_partial_writes(new_writes, revision)
        applied_keys.update(w.key for w in part_writes)
        state.setdefault("confirmed", set()).add(part_index)

    def _finalize_sharded_no_plan(self, op_id: str, state: Dict[str, Any], head_value: Dict[str, Any], revision: int, idempotent: bool) -> CommitResult:
        session = self.session
        self._head_mod = int(revision)
        self._head_version += 1
        self._head_value = dict(head_value)
        if session is not None:
            session.head_mod_revision = int(revision)
            session.head_version = self._head_version
            session.head_value = dict(head_value)
        self.workspace.progress_token = int(revision)
        meta = state.get("meta") or {}
        if meta.get("seq") is not None:
            self._memory_progress = {
                "seq": int(meta.get("seq", 0) or 0),
                "offset_ns": int(meta.get("offset_ns", 0) or 0),
                "event_id": meta.get("event_id"),
            }
            self._committed_seq = max(self._committed_seq, int(meta.get("seq", 0) or 0))
        if meta.get("checkpoint"):
            self._checkpoint_index = max(self._checkpoint_index, int(meta.get("checkpoint_index", 0) or 0))
        self._shard_states.pop(op_id, None)
        self._pending_commits.pop(op_id, None)
        if self._validator is not None and head_value.get("validator_state"):
            self._hydrate_validator_from_head()
        return CommitResult(
            status="complete",
            op_id=op_id,
            revision=int(revision),
            intent=state["manifest"]["intent"],
            idempotent=idempotent,
            writes=int(state.get("write_count", 0) or 0),
            event_id=meta.get("event_id"),
            frame_seq=meta.get("seq"),
            offset_ns=meta.get("offset_ns"),
            confirmed_parts=tuple(range(len(state["parts"]))),
        )

    def _run_sharded_state(self, op_id: str, state: Dict[str, Any]) -> CommitResult:
        session = self._require_session()
        run_id = session.run_id
        parts = state["parts"]
        n = len(parts)
        meta = state.get("meta") or {}
        manifest = state["manifest"]
        manifest_bytes = state["manifest_bytes"]
        plan: Optional[Plan] = state.get("plan")
        manifest_key = shard_manifest_key(run_id, op_id)
        primary_receipt_key = receipt_key(run_id, op_id)

        head_raw, head_meta = self.control.read_head(run_id)
        if head_meta is not None:
            self._head_mod = head_meta.mod_revision
            self._head_version = head_meta.version
            self._head_value = dict(head_raw or {})
            session.head_mod_revision = head_meta.mod_revision
            session.head_version = head_meta.version
            session.head_value = dict(self._head_value)
        pending_head = (self._head_value or {}).get("pending_shards")
        if pending_head and pending_head.get("op_id") not in (None, op_id):
            raise Locked("another sharded operation is pending in head")

        primary_raw, primary_meta = self.control.read_receipt(run_id, op_id)
        if primary_raw is not None:
            primary_rec = _json_or_none(primary_raw) or {}
            if primary_rec.get("intent") not in (None, manifest["intent"]):
                raise IdReuse(op_id)

        confirmed: Set[int] = set()
        for i in range(n):
            raw, rmeta = self.store.get(shard_receipt_key(run_id, op_id, i))
            if raw is None:
                continue
            rec = _json_or_none(raw) or {}
            if rec.get("op_id") != op_id or int(rec.get("part", -1)) != i or rec.get("intent") not in (None, manifest["intent"]):
                raise IdReuse(op_id)
            confirmed.add(i)
            self._apply_shard_local(state, i, int(rmeta.mod_revision if rmeta else 0))
        state["confirmed"] = confirmed
        self._shard_states[op_id] = state

        if len(confirmed) == n and n > 0:
            head_raw, head_meta = self.control.read_head(run_id)
            head_value = dict(head_raw or {})
            if head_meta is not None:
                self._head_mod = head_meta.mod_revision
                self._head_value = head_value
            rev = int(head_meta.mod_revision if head_meta else 0)
            if primary_meta is not None:
                rev = int(primary_meta.mod_revision)
            self._shard_states.pop(op_id, None)
            self._pending_commits.pop(op_id, None)
            if plan is not None:
                return self._confirm_success(
                    plan,
                    op_id,
                    head_value,
                    rev,
                    idempotent=True,
                    candidate=state.get("candidate"),
                    skip_keys=set(state.get("applied_keys", set())),
                    confirmed_parts=tuple(range(n)),
                )
            return self._finalize_sharded_no_plan(op_id, state, head_value, rev, idempotent=True)

        for i in range(n):
            if i in confirmed:
                continue
            part_writes, part_compares = parts[i]
            is_final = (i == n - 1)
            if is_final:
                head_value = self._head_from_meta(self._head_value, meta, op_id, run_id)
                head_value.pop("pending_shards", None)
                primary_receipt_value = {
                    "version": 2,
                    "op_id": op_id,
                    "run": run_id,
                    "intent": manifest["intent"],
                    "seq": meta.get("seq"),
                    "offset_ns": meta.get("offset_ns"),
                    "event_id": meta.get("event_id"),
                    "kind": meta.get("kind"),
                    "commit_seq": head_value.get("commit_seq"),
                    "writes": int(state.get("write_count", 0) or 0),
                    "generation": meta.get("generation"),
                    "affected_nodes": manifest.get("affected_nodes", []),
                    "total_parts": n,
                }
                primary_receipt_bytes = _canonical(primary_receipt_value)
            else:
                primary_receipt_bytes = None
                head_value = dict(self._head_value or {})
                completed = sorted(set(confirmed) | {i})
                head_value["pending_shards"] = {
                    "op_id": op_id,
                    "total_parts": n,
                    "completed_parts": completed,
                    "next_part": i + 1,
                    "manifest_key": manifest_key,
                }
            head_bytes = _canonical(head_value)
            shard_rec_key = shard_receipt_key(run_id, op_id, i)
            shard_rec_value = {
                "version": 2,
                "op_id": op_id,
                "part": i,
                "total_parts": n,
                "run": run_id,
                "intent": manifest["intent"],
                "plan_id": manifest.get("plan_id"),
                "seq": meta.get("seq"),
                "offset_ns": meta.get("offset_ns"),
                "event_id": meta.get("event_id"),
                "kind": meta.get("kind"),
                "writes": len(part_writes),
            }
            shard_rec_bytes = _canonical(shard_rec_value)
            compares = (
                self.control.guard_compares(session)
                + [mod(head_key(run_id), int(self._head_mod)), version(shard_rec_key, 0)]
            )
            if i == 0:
                compares.append(version(manifest_key, 0))
            if is_final:
                compares.append(version(primary_receipt_key, 0))
            compares.extend(part_compares)
            ops: List[Any] = []
            for write in part_writes:
                ops.append(Delete(write.key) if write.delete else Put(write.key, write.value or b""))
            ops.append(Put(shard_rec_key, shard_rec_bytes))
            if i == 0:
                ops.append(Put(manifest_key, manifest_bytes))
            ops.append(Put(head_key(run_id), head_bytes))
            if is_final:
                ops.append(Put(primary_receipt_key, primary_receipt_bytes))

            try:
                result = self.store.txn(compares, ops)
            except Exception as exc:
                state["unknown_part"] = i
                self._shard_states[op_id] = state
                if plan is not None:
                    self._pending_commits[op_id] = _PendingCommit(plan, op_id, {}, self._candidate)
                return CommitResult(
                    status="unknown",
                    op_id=op_id,
                    intent=manifest["intent"],
                    writes=len(part_writes),
                    event_id=meta.get("event_id"),
                    reason=str(exc),
                    frame_seq=meta.get("seq"),
                    offset_ns=meta.get("offset_ns"),
                    confirmed_parts=tuple(sorted(confirmed)),
                    unknown_parts=(i,),
                    unsent_parts=tuple(range(i + 1, n)),
                )

            if not result.succeeded:
                raw2, meta2 = self.store.get(shard_rec_key)
                rec2 = _json_or_none(raw2) if raw2 else None
                if rec2 is not None and int(rec2.get("part", -1)) == i and rec2.get("intent") == manifest["intent"]:
                    rev = int(meta2.mod_revision if meta2 else 0)
                    self._apply_shard_local(state, i, rev)
                    confirmed.add(i)
                    state["confirmed"] = confirmed
                    hraw, hmeta = self.control.read_head(run_id)
                    if hmeta is not None:
                        self._head_mod = hmeta.mod_revision
                        self._head_version = hmeta.version
                        self._head_value = dict(hraw or {})
                        session.head_mod_revision = hmeta.mod_revision
                        session.head_version = hmeta.version
                        session.head_value = dict(self._head_value)
                    if is_final:
                        self._shard_states.pop(op_id, None)
                        self._pending_commits.pop(op_id, None)
                        if plan is not None:
                            return self._confirm_success(
                                plan, op_id, dict(hraw or {}), rev,
                                idempotent=True, candidate=state.get("candidate"),
                                skip_keys=set(state.get("applied_keys", set())),
                                confirmed_parts=tuple(range(n)),
                            )
                        return self._finalize_sharded_no_plan(op_id, state, dict(hraw or {}), rev, idempotent=True)
                    continue
                valid, reason = self.control.verify_owner(session)
                self._shard_states.pop(op_id, None)
                self._pending_commits.pop(op_id, None)
                if not valid:
                    raise Locked(f"commit rejected: {reason}")
                return CommitResult(
                    status="failed",
                    op_id=op_id,
                    intent=manifest["intent"],
                    writes=len(part_writes),
                    event_id=meta.get("event_id"),
                    reason="shard transaction conflict",
                    frame_seq=meta.get("seq"),
                    offset_ns=meta.get("offset_ns"),
                    confirmed_parts=tuple(sorted(confirmed)),
                    unknown_parts=(),
                    unsent_parts=tuple(range(i, n)),
                )

            rev = int(result.revision or 0)
            if not rev:
                _r, rmeta = self.store.get(shard_rec_key)
                rev = int(rmeta.mod_revision) if rmeta else 0
            self._apply_shard_local(state, i, rev)
            confirmed.add(i)
            state["confirmed"] = confirmed
            self._head_mod = rev
            self._head_version += 1
            self._head_value = head_value
            session.head_mod_revision = rev
            session.head_version = self._head_version
            session.head_value = dict(head_value)
            if is_final:
                self._shard_states.pop(op_id, None)
                self._pending_commits.pop(op_id, None)
                if plan is not None:
                    return self._confirm_success(
                        plan, op_id, head_value, rev,
                        idempotent=False, candidate=state.get("candidate"),
                        skip_keys=set(state.get("applied_keys", set())),
                        confirmed_parts=tuple(range(n)),
                    )
                return self._finalize_sharded_no_plan(op_id, state, head_value, rev, idempotent=False)

        return CommitResult(
            status="complete",
            op_id=op_id,
            revision=int(self._head_mod),
            intent=manifest["intent"],
            idempotent=True,
            writes=int(state.get("write_count", 0) or 0),
            confirmed_parts=tuple(range(n)),
        )

    def _commit_sharded(self, plan: Plan, op_id: str) -> CommitResult:
        session = self._require_session()
        run_id = session.run_id
        manifest_key = shard_manifest_key(run_id, op_id)
        if any(other != op_id for other in self._shard_states):
            raise Locked("another sharded operation is pending; resolve it first")
        state = self._shard_states.get(op_id)
        if state is None:
            raw, _meta = self.store.get(manifest_key)
            if raw is not None:
                manifest = _json_or_none(raw)
                if not isinstance(manifest, dict) or manifest.get("intent") != plan.intent or manifest.get("plan_id") != plan.plan_id:
                    raise IdReuse(op_id)
                parts = self._deserialize_parts(manifest.get("parts", []))
                meta = manifest.get("meta") or {}
                state = {
                    "op_id": op_id,
                    "plan": plan,
                    "parts": parts,
                    "meta": meta,
                    "manifest": manifest,
                    "manifest_bytes": raw,
                    "confirmed": set(),
                    "applied_keys": set(),
                    "unknown_part": None,
                    "write_count": int(manifest.get("write_count", len(plan.writes)) or len(plan.writes)),
                    "candidate": self._candidate,
                }
            else:
                parts = self._split_plan_operations(plan)
                manifest, manifest_bytes = self._build_manifest(plan, parts, op_id, run_id)
                state = {
                    "op_id": op_id,
                    "plan": plan,
                    "parts": parts,
                    "meta": thaw_meta(plan.meta or {}),
                    "manifest": manifest,
                    "manifest_bytes": manifest_bytes,
                    "confirmed": set(),
                    "applied_keys": set(),
                    "unknown_part": None,
                    "write_count": len(plan.writes),
                    "candidate": self._candidate,
                }
            self._shard_states[op_id] = state
        else:
            if state.get("plan") is not None and state["plan"].integrity != plan.integrity:
                raise IdReuse(op_id)
        return self._run_sharded_state(op_id, state)

    def _resume_sharded(self, op_id: str) -> CommitResult:
        session = self._require_session()
        run_id = session.run_id
        state = self._shard_states.get(op_id)
        if state is not None and state.get("plan") is not None:
            return self._run_sharded_state(op_id, state)
        raw, _meta = self.store.get(shard_manifest_key(run_id, op_id))
        if raw is None:
            if state is not None:
                return self._run_sharded_state(op_id, state)
            return CommitResult(
                status="unknown",
                op_id=op_id,
                intent="",
                reason="receipt not found; request outcome still unknown",
            )
        manifest = _json_or_none(raw)
        if not isinstance(manifest, dict) or manifest.get("op_id") != op_id or manifest.get("run") != run_id:
            raise IdReuse(op_id)
        if state is None:
            parts = self._deserialize_parts(manifest.get("parts", []))
            meta = manifest.get("meta") or {}
            state = {
                "op_id": op_id,
                "plan": None,
                "parts": parts,
                "meta": meta,
                "manifest": manifest,
                "manifest_bytes": raw,
                "confirmed": set(),
                "applied_keys": set(),
                "unknown_part": None,
                "write_count": int(manifest.get("write_count", sum(len(p.get("writes", [])) for p in manifest.get("parts", []))) or 0),
                "candidate": None,
            }
            self._shard_states[op_id] = state
        return self._run_sharded_state(op_id, state)

    def _commit_sharded_stub_removed(self, plan: Plan, op_id: str) -> CommitResult:
        raise TooLarge(plan.op_count, int(self.max_txn_ops or 0), "ops")

    def _first_changed_key(self, plan: Plan) -> Optional[str]:
        for write in plan.writes:
            raw, meta = self.store.get(write.key)
            if write.expected_kind == "create":
                if meta is not None:
                    return write.key
            else:
                if meta is None or meta.mod_revision != write.expected_revision:
                    return write.key
        for compare in plan.compares:
            if compare.field in ("mod_revision", "version"):
                raw, meta = self.store.get(compare.key)
                if compare.field == "mod_revision":
                    actual = meta.mod_revision if meta is not None else 0
                else:
                    actual = meta.version if meta is not None else 0
                if actual != int(compare.target):
                    return compare.key
        return None

    # ---- 未知结果与回执 ----
    def resolve(self, op_id: str) -> CommitResult:
        session = self._require_session()
        op_id = _check_segment("op_id", op_id)
        if op_id in self._shard_states:
            return self._resume_sharded(op_id)
        raw_manifest, _mm = self.store.get(shard_manifest_key(session.run_id, op_id))
        if raw_manifest is not None:
            return self._resume_sharded(op_id)
        pending = self._pending_commits.get(op_id)
        receipt, rmeta = self.control.read_receipt(session.run_id, op_id)
        if receipt is None:
            return CommitResult(
                status="unknown",
                op_id=op_id,
                intent=pending.plan.intent if pending else "",
                reason="receipt not found; request outcome still unknown",
            )
        if pending is not None and receipt.get("intent") != pending.plan.intent:
            raise IdReuse(op_id)
        revision = int(rmeta.mod_revision) if rmeta else 0
        head_now, head_meta = self.control.read_head(session.run_id)
        if head_meta is not None:
            self._head_mod = head_meta.mod_revision
            self._head_version = head_meta.version
        plan = pending.plan if pending is not None else None
        return self._confirm_from_receipt(plan, op_id, receipt, revision, head_now)

    def write_ack(self, op_id: str, node_index: int, status: str = "ok", elapsed_ms: float = 0.0, target_generation: Optional[int] = None) -> None:
        session = self._require_session()
        payload = {
            "op_id": op_id,
            "node_index": int(node_index),
            "status": status,
            "elapsed_ms": elapsed_ms,
            "target_generation": target_generation,
        }
        self.store.txn([], [Put(ack_key(session.run_id, node_index, op_id), _canonical(payload))])

    def wait_applied(
        self,
        op_id: str,
        *,
        deadline: Optional[float] = None,
        nodes: Optional[Sequence[int]] = None,
        poll_interval: float = 0.05,
    ) -> Dict[int, Dict[str, Any]]:
        session = self._require_session()
        if not self.supports_acks:
            raise Unsupported("configured daemon has no execution acknowledgement channel")
        receipt, _rmeta = self.control.read_receipt(session.run_id, op_id)
        expected_generation = receipt.get("generation") if receipt else None
        expected_nodes = None
        if nodes is not None:
            expected_nodes = set(int(n) for n in nodes)
        elif receipt is not None and receipt.get("affected_nodes") is not None:
            expected_nodes = set(int(n) for n in receipt.get("affected_nodes") or [])
        prefix = ack_prefix(session.run_id)
        stop_at = float(deadline) if deadline is not None else None
        collected: Dict[int, Dict[str, Any]] = {}
        while True:
            items = self.store.get_prefix(prefix)
            for key, raw, _meta in items:
                if not key.endswith("/" + op_id):
                    continue
                obj = _json_or_none(raw) or {}
                if obj.get("op_id") not in (None, op_id):
                    continue
                try:
                    node = int(key[len(prefix):].split("/", 1)[0])
                except Exception:
                    node = int(obj.get("node_index", -1))
                if expected_nodes is not None and node not in expected_nodes:
                    continue
                if expected_generation is not None:
                    ack_gen = obj.get("target_generation")
                    if ack_gen is not None and int(ack_gen) != int(expected_generation):
                        raise CommitFailed(f"node {node} acknowledged wrong generation {ack_gen}", op_id)
                if obj.get("status") != "ok":
                    raise CommitFailed(f"node {node} reported {obj.get('status')!r}", op_id)
                collected[node] = obj
            if expected_nodes is not None:
                if expected_nodes.issubset(collected.keys()):
                    return collected
            elif collected:
                return collected
            if stop_at is not None and time.monotonic() >= stop_at:
                raise CommitFailed("acknowledgement deadline exceeded", op_id)
            self.sleep_fn(poll_interval)

    # ---- 显式检查点 ----
    def checkpoint(self, op_id: Optional[str] = None) -> CommitResult:
        self._require_session()
        if self.workspace.base is None:
            raise NotSynced("workspace is not synced")
        if self._pending_commits or self._has_unresolved_shards():
            raise Locked("cannot checkpoint while a commit result is unresolved")
        if self._candidate is not None:
            raise Conflict("stage", 0)
        persisted_seq = int((self._head_value or {}).get("seq", 0) or 0)
        memory_seq = int(self._memory_progress.get("seq", 0) or 0)
        seq = max(persisted_seq, memory_seq, int(self._committed_seq))
        offset_ns = int(self._memory_progress.get("offset_ns", 0) or 0)
        event_id = self._memory_progress.get("event_id")
        next_index = max(self._checkpoint_index, int((self._head_value or {}).get("checkpoint_index", 0) or 0)) + 1
        meta = {
            "checkpoint": True,
            "checkpoint_index": next_index,
            "seq": seq,
            "offset_ns": offset_ns,
            "event_id": event_id,
            "kind": "checkpoint",
            "input_version": getattr(self._scenario, "scenario_id", None) if self._scenario else None,
            "binding_version": self._binding_version,
            "generation": self._max_generation,
        }
        plan = self.workspace.plan(meta=meta, progress_token=self._head_mod)
        result = self.commit(plan, op_id=op_id or plan.plan_id)
        return result

    # ---- 交还 / 关闭 ----
    def handoff(self) -> TxnResult:
        session = self._require_session()
        if self._pending_commits or self._has_unresolved_shards():
            raise Locked("cannot handoff with unresolved pending commits; resolve them first")
        if self._candidate is not None:
            raise Locked("cannot handoff with an uncommitted staged frame; commit or discard it first")
        result = self.control.handoff(session, self._head_mod)
        session.stop_keepalive()
        try:
            self.store.lease_revoke(session.lease_id)
        except Exception:
            pass
        self.session = None
        self.workspace.run_id = ""
        self.workspace.epoch = 0
        self.workspace.session_id = ""
        return result

    def close(self) -> None:
        if self.session is not None:
            self.session.stop_keepalive()
        if self._owns_store:
            try:
                self.store.close()
            except Exception:
                pass

    def __enter__(self) -> "Controller":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
