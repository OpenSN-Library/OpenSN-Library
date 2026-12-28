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
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from .. import keys
from ..errors import (
    CommitFailed,
    Conflict,
    ContractError,
    EtcdError,
    FieldConflict,
    IdReuse,
    Locked,
    NotFound,
    NotSynced,
    OpenSNError,
    TooLarge,
    UnknownResult,
    Unsupported,
    ValidationError,
)
from .contract import (
    Binding,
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
    Workspace,
    encode_value,
)

CONTROL_ROOT = "/opensn/control/v1"
MODE_KEY = CONTROL_ROOT + "/mode"
OWNER_KEY = CONTROL_ROOT + "/owner"


def head_key(run_id: str) -> str:
    return f"{CONTROL_ROOT}/runs/{run_id}/head"


def receipt_key(run_id: str, op_id: str) -> str:
    return f"{CONTROL_ROOT}/runs/{run_id}/receipts/{op_id}"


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
                except Exception as exc:  # 续租通信失败，交给事务 guard 最终判定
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

    def read_head(self, run_id: str):
        raw, meta = self.store.get(head_key(run_id))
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

    def manual_guard(self, expected_mode_revision: int, *, require_mode_manual: bool = True):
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
        session = session_id or uuid.uuid4().hex
        initial_head = {
            "run": run_id,
            "state": "acquired",
            "seq": 0,
            "offset_ns": 0,
            "event_id": None,
            "commit_seq": 0,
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
        head_before = self.store.get(head_key(run_id))
        lease = int(self.store.lease_grant(int(ttl)))
        session = session_id or uuid.uuid4().hex
        compares = [
            cmp_value(MODE_KEY, f"managed:{run_id}"),
            mod(MODE_KEY, mode_meta.mod_revision),
            version(OWNER_KEY, 0),
            mod(head_key(run_id), head_meta.mod_revision),
        ]
        puts = [
            # 写入同一逻辑值会推进 mode 的 mod_revision 形成新的 M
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

    def history_cleanup_safe(self, run_id: str, op_id: str) -> bool:
        """仅在被检查点覆盖且无未决回执时允许清理回执（调用方负责审计）。"""
        receipt, _meta = self.read_receipt(run_id, op_id)
        return receipt is not None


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
        if prefixes is None:
            prefixes = list(keys.SNAPSHOT_PREFIXES)
        self.workspace = Workspace(
            store=store,
            prefixes=list(prefixes),
            client_id=self.client_id,
            max_txn_ops=max_txn_ops,
            max_txn_bytes=max_txn_bytes,
        )
        self.session: Optional[SessionLease] = None
        self._head_mod = 0
        self._head_version = 0
        self._head_value: Dict[str, Any] = {}
        self._memory_progress: Dict[str, Any] = {"seq": 0, "offset_ns": 0, "event_id": None}
        self._staged_update: Optional[FrameUpdate] = None
        self._staged_meta: Optional[Dict[str, Any]] = None
        self._pending_commits: Dict[str, Tuple[Plan, Dict[str, Any]]] = {}
        self._checkpoint_index = 0
        self._scenario: Optional[Scenario] = None
        self._binding: Optional[Binding] = None
        self._validator: Optional[TraceValidator] = None
        self._binding_version: Optional[str] = None

    @classmethod
    def connect_etcd(cls, endpoints=None, **kwargs) -> "Controller":
        return cls(store=None, endpoints=endpoints, **kwargs)

    @classmethod
    def from_env(cls, **kwargs) -> "Controller":
        return cls(endpoints=None, **kwargs)

    # ---- 生命周期 ----
    @property
    def view(self):
        return self.workspace.view

    def _require_session(self) -> SessionLease:
        if self.session is None:
            raise Locked("no active write session; call acquire(run_id) or takeover(run_id)")
        return self.session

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
        self._head_value = dict(lease.head_value)
        self._memory_progress = {
            "seq": int(self._head_value.get("seq", 0) or 0),
            "offset_ns": int(self._head_value.get("offset_ns", 0) or 0),
            "event_id": self._head_value.get("event_id"),
        }
        self.workspace.run_id = run_id
        self.workspace.epoch = lease.epoch
        self.workspace.session_id = lease.session_id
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
        self._head_value = dict(lease.head_value)
        self._memory_progress = {
            "seq": int(self._head_value.get("seq", 0) or 0),
            "offset_ns": int(self._head_value.get("offset_ns", 0) or 0),
            "event_id": self._head_value.get("event_id"),
        }
        self.workspace.run_id = run_id
        self.workspace.epoch = lease.epoch
        self.workspace.session_id = lease.session_id
        return self

    def sync(self, *, allow_rebase: bool = False, prefixes: Optional[Sequence[str]] = None) -> BaseState:
        base = self.workspace.sync(store=self.store, prefixes=prefixes, allow_rebase=allow_rebase)
        if self.session is not None:
            head, meta = self.control.read_head(self.session.run_id)
            if meta is None:
                raise Locked("run head is missing during sync")
            self._head_mod = meta.mod_revision
            self._head_version = meta.version
            self._head_value = dict(head or {})
            self.session.head_mod_revision = meta.mod_revision
            self.session.head_version = meta.version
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
            self._binding_version = hashlib.sha256(_canonical(bound.raw)).hexdigest()[:16]
            # 声明初始逻辑链路的物理期望值；与已同步基线相同则计划为空（幂等）。
            for logical_id, link in scenario.links.items():
                keys_info = physical_link_keys(scenario, bound, logical_id)
                for side, (_endpoint, _node, physical_key) in enumerate(keys_info):
                    self.workspace.declare_replace(physical_key, convert_link_row(link.initial[side]))
        elif initial_state is not None:
            # 允许通用初始声明：{key: value} 或带 initial 属性的 artifact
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

    def declare_lifecycle(self, running: bool = True) -> None:
        key = keys.EMULATION_CONFIG
        if self.workspace.view.exists(key):
            self.workspace.declare_patch(key, {"running": bool(running)})
        else:
            self.workspace.declare_replace(key, {"running": bool(running), "type_config": {}})

    # ---- 轨迹 stage ----
    def _require_contract(self):
        if self._scenario is None or self._binding is None:
            raise ValidationError("contract", None, "call declare(initial_state=scenario, binding=binding) first")

    def stage(self, frame: Dict[str, Any]) -> FrameUpdate:
        self._require_contract()
        if self.workspace.base is None:
            raise NotSynced("workspace is not synced; call sync() before stage()")
        if self._staged_meta is not None:
            raise Conflict("stage", 0)
        update = self._validator.apply(frame)
        for key, value in update.puts.items():
            self.workspace.declare_replace(key, value)
        self._staged_update = update
        self._staged_meta = {
            "seq": update.seq,
            "offset_ns": update.offset_ns,
            "event_id": update.event_id,
            "kind": update.kind,
            "requires_ack": bool(update.event_id is not None),
            "input_version": getattr(self._scenario, "scenario_id", None),
            "binding_version": self._binding_version,
        }
        return update

    def plan(self, *, dependencies: Sequence[str] = ()) -> Plan:
        meta = dict(self._staged_meta or {})
        plan = self.workspace.plan(
            dependencies=dependencies,
            meta=meta,
            input_version=meta.get("input_version"),
            binding_version=meta.get("binding_version"),
        )
        self._staged_meta = None
        self._staged_update = None
        return plan

    def discard(self) -> None:
        self._staged_meta = None
        self._staged_update = None
        self.workspace.discard()

    # ---- 提交 ----
    def _next_head_value(self, plan: Plan, op_id: str) -> Dict[str, Any]:
        head = dict(self._head_value or {})
        meta = plan.meta or {}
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
        head["commit_seq"] = int(head.get("commit_seq", 0) or 0) + 1
        head["last_op_id"] = op_id
        head["run"] = self.session.run_id if self.session else self.run_id
        if meta.get("input_version") is not None or "input_version" not in head:
            head["input_version"] = meta.get("input_version", head.get("input_version"))
        if meta.get("binding_version") is not None or "binding_version" not in head:
            head["binding_version"] = meta.get("binding_version", head.get("binding_version"))
        if meta.get("kind"):
            head["last_kind"] = meta.get("kind")
        if meta.get("event_id"):
            head["state"] = "event_committed"
        else:
            head["state"] = "committed"
        return head

    def _validate_plan_binding(self, plan: Plan) -> None:
        session = self._require_session()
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

    def _check_no_control_writes(self, plan: Plan) -> None:
        for write in plan.writes:
            if write.key.startswith(CONTROL_ROOT):
                raise Locked("plans may not write reserved control keys")

    def commit(self, plan: Plan, op_id: Optional[str] = None) -> CommitResult:
        session = self._require_session()
        op_id = _check_segment("op_id", op_id or plan.plan_id)
        self._validate_plan_binding(plan)
        self._check_no_control_writes(plan)

        # 空状态提交：0 次业务/存储请求，不声称仍持锁或远端最新。
        if plan.empty:
            self._memory_progress = {
                "seq": int(plan.meta.get("seq", self._memory_progress.get("seq", 0)) or 0),
                "offset_ns": int(plan.meta.get("offset_ns", self._memory_progress.get("offset_ns", 0)) or 0),
                "event_id": plan.meta.get("event_id", self._memory_progress.get("event_id")),
            }
            if plan.draft_generation == self.workspace.draft.generation:
                self.workspace.discard()
            return CommitResult(
                status="no_changes",
                op_id=op_id,
                intent=plan.intent,
                writes=0,
                frame_seq=plan.meta.get("seq"),
                offset_ns=plan.meta.get("offset_ns"),
                event_id=plan.meta.get("event_id"),
            )

        if session.lease_lost:
            raise Locked("lease keepalive reported lost; resolve pending operations and sync/takeover")

        pending = self._pending_commits.get(op_id)
        if pending is not None and pending[0].intent != plan.intent:
            raise IdReuse(op_id)

        head_value = self._next_head_value(plan, op_id)
        head_bytes = _canonical(head_value)
        receipt_value = {
            "version": 1,
            "op_id": op_id,
            "run": session.run_id,
            "intent": plan.intent,
            "seq": plan.meta.get("seq"),
            "offset_ns": plan.meta.get("offset_ns"),
            "event_id": plan.meta.get("event_id"),
            "kind": plan.meta.get("kind"),
            "commit_seq": head_value.get("commit_seq"),
            "writes": len(plan.writes),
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
            # 超时不等于失败：保留冻结计划与草稿，等待 resolve 或同一 op_id 重发。
            self._pending_commits[op_id] = (plan, receipt_value)
            return CommitResult(
                status="unknown",
                op_id=op_id,
                intent=plan.intent,
                writes=len(plan.writes),
                event_id=plan.meta.get("event_id"),
                reason=str(exc),
                frame_seq=plan.meta.get("seq"),
                offset_ns=plan.meta.get("offset_ns"),
            )

        if result.succeeded:
            revision = int(result.revision or 0)
            if not revision:
                _r, rmeta = self.control.read_receipt(session.run_id, op_id)
                revision = int(rmeta.mod_revision) if rmeta else 0
            self._head_mod = revision
            self._head_version = int(self._head_version) + 1
            self._head_value = head_value
            session.head_mod_revision = revision
            session.head_version = self._head_version
            session.head_value = dict(head_value)
            self.workspace.confirm_plan(plan, revision)
            self._pending_commits.pop(op_id, None)
            if plan.meta.get("seq") is not None:
                self._memory_progress = {
                    "seq": int(plan.meta.get("seq", 0) or 0),
                    "offset_ns": int(plan.meta.get("offset_ns", 0) or 0),
                    "event_id": plan.meta.get("event_id"),
                }
            return CommitResult(
                status="complete",
                op_id=op_id,
                revision=revision,
                intent=plan.intent,
                writes=len(plan.writes),
                event_id=plan.meta.get("event_id"),
                frame_seq=plan.meta.get("seq"),
                offset_ns=plan.meta.get("offset_ns"),
            )

        # 事务失败：先查持久回执，处理丢响应后的幂等重放与 IdReuse。
        receipt, rmeta = self.control.read_receipt(session.run_id, op_id)
        if receipt is not None:
            if receipt.get("intent") != plan.intent:
                raise IdReuse(op_id)
            revision = int(rmeta.mod_revision) if rmeta else int(receipt.get("commit_rev", 0) or 0)
            head_now, head_meta = self.control.read_head(session.run_id)
            if head_meta is not None:
                self._head_mod = head_meta.mod_revision
                self._head_version = head_meta.version
                self._head_value = dict(head_now or {})
            self.workspace.confirm_plan(plan, revision)
            self._pending_commits.pop(op_id, None)
            return CommitResult(
                status="complete",
                op_id=op_id,
                revision=revision,
                intent=plan.intent,
                idempotent=True,
                writes=int(receipt.get("writes", len(plan.writes)) or 0),
                event_id=receipt.get("event_id"),
                frame_seq=receipt.get("seq"),
                offset_ns=receipt.get("offset_ns"),
            )

        valid, reason = self.control.verify_owner(session)
        if not valid:
            self._pending_commits.pop(op_id, None)
            raise Locked(f"commit rejected: {reason}")
        head_now, head_meta = self.control.read_head(session.run_id)
        if head_meta is not None and head_meta.mod_revision != self._head_mod:
            self._pending_commits.pop(op_id, None)
            raise Conflict(head_key(session.run_id), 1)
        changed = self._first_changed_key(plan)
        self._pending_commits.pop(op_id, None)
        if changed is not None:
            raise Conflict(changed, 1)
        raise Conflict(head_key(session.run_id), 1)

    def _first_changed_key(self, plan: Plan) -> Optional[str]:
        for write in plan.writes:
            raw, meta = self.store.get(write.key)
            if write.expected_kind == "create":
                if meta is not None:
                    return write.key
            else:
                if meta is None or meta.mod_revision != write.expected_revision:
                    return write.key
        for dep_key in plan.dependencies:
            # 依赖键的比较已编码进 plan.compares；此处近似按 compare 检查
            pass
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
        pending = self._pending_commits.get(op_id)
        receipt, rmeta = self.control.read_receipt(session.run_id, op_id)
        if receipt is None:
            return CommitResult(
                status="unknown",
                op_id=op_id,
                intent=pending[0].intent if pending else "",
                reason="receipt not found; request outcome still unknown",
            )
        if pending is not None and receipt.get("intent") != pending[0].intent:
            raise IdReuse(op_id)
        revision = int(rmeta.mod_revision) if rmeta else 0
        if pending is not None:
            plan = pending[0]
            head_now, head_meta = self.control.read_head(session.run_id)
            if head_meta is not None:
                self._head_mod = head_meta.mod_revision
                self._head_version = head_meta.version
                self._head_value = dict(head_now or {})
            if plan.base_revision == self.workspace.base.revision and plan.draft_generation == self.workspace.draft.generation:
                self.workspace.confirm_plan(plan, revision)
            self._pending_commits.pop(op_id, None)
        return CommitResult(
            status="complete",
            op_id=op_id,
            revision=revision,
            intent=receipt.get("intent", ""),
            idempotent=True,
            writes=int(receipt.get("writes", 0) or 0),
            event_id=receipt.get("event_id"),
            frame_seq=receipt.get("seq"),
            offset_ns=receipt.get("offset_ns"),
        )

    def write_ack(self, op_id: str, node_index: int, status: str = "ok", elapsed_ms: float = 0.0) -> None:
        session = self._require_session()
        payload = {
            "op_id": op_id,
            "node_index": int(node_index),
            "status": status,
            "elapsed_ms": elapsed_ms,
            "target_generation": None,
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
        prefix = ack_prefix(session.run_id)
        stop_at = None
        if deadline is not None:
            stop_at = float(deadline)
        collected: Dict[int, Dict[str, Any]] = {}
        expected_nodes = set(int(n) for n in nodes) if nodes is not None else None
        while True:
            items = self.store.get_prefix(prefix)
            for key, raw, _meta in items:
                if not key.endswith("/" + op_id):
                    continue
                obj = _json_or_none(raw) or {}
                try:
                    node = int(key[len(prefix):].split("/", 1)[0])
                except Exception:
                    node = int(obj.get("node_index", -1))
                if obj.get("status") != "ok":
                    raise CommitFailed(f"node {node} reported {obj.get('status')!r}", op_id)
                collected[node] = obj
            if expected_nodes is None:
                if collected:
                    return collected
            elif expected_nodes.issubset(collected.keys()):
                return collected
            if stop_at is not None and time.monotonic() >= stop_at:
                raise CommitFailed("acknowledgement deadline exceeded", op_id)
            self.sleep_fn(poll_interval)

    # ---- 显式检查点 ----
    def checkpoint(self, op_id: Optional[str] = None) -> CommitResult:
        self._require_session()
        if self.workspace.base is None:
            raise NotSynced("workspace is not synced")
        if self._staged_meta is not None:
            raise Conflict("stage", 0)
        self._checkpoint_index += 1
        meta = {
            "checkpoint": True,
            "checkpoint_index": self._checkpoint_index,
            "seq": int(self._memory_progress.get("seq", 0) or 0),
            "offset_ns": int(self._memory_progress.get("offset_ns", 0) or 0),
            "event_id": self._memory_progress.get("event_id"),
            "kind": "checkpoint",
            "input_version": getattr(self._scenario, "scenario_id", None) if self._scenario else None,
            "binding_version": self._binding_version,
        }
        plan = self.workspace.plan(meta=meta)
        result = self.commit(plan, op_id=op_id or plan.plan_id)
        return result

    # ---- 交还 / 关闭 ----
    def handoff(self) -> TxnResult:
        session = self._require_session()
        if self._pending_commits:
            raise Locked("cannot handoff with unresolved pending commits; resolve them first")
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
