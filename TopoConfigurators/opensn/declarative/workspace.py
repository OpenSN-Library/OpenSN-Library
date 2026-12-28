"""本地声明式工作区：Base / Draft / View / Plan。

Base 只保存最近同步或已提交确认的期望状态与各键版本；Draft 保存字段补丁、
整值替换和删除标记；View 是二者叠加后的只读业务视图；Plan 是冻结后的
可审查操作集。构造、读取 View、声明、plan、discard 均不访问网络。
"""

from __future__ import annotations

import copy
import hashlib
import json
from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from ..errors import (
    Conflict,
    DirtyWorkspace,
    EtcdError,
    FieldConflict,
    NotSynced,
    OpenSNError,
    RebaseConflict,
    TooLarge,
    UnknownResult,
    CommitFailed,
    ValidationError,
)
from .etcdstore import Compare, Delete, Put, TxnResult, create, mod, to_bytes, version


MISSING = object()


def encode_value(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    if isinstance(value, str):
        return value.encode("utf-8")
    if hasattr(value, "to_dict"):
        value = value.to_dict()
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def decode_value(raw: Optional[bytes], default: Any = None) -> Any:
    if raw is None:
        return default
    try:
        return json.loads(raw.decode("utf-8"))
    except Exception:
        return raw


@dataclass
class BaseEntry:
    value: bytes
    mod_revision: int
    create_revision: int = 0
    version: int = 1

    def copy(self) -> "BaseEntry":
        return BaseEntry(self.value, self.mod_revision, self.create_revision, self.version)


@dataclass
class BaseState:
    revision: int = 0
    entries: Dict[str, BaseEntry] = field(default_factory=dict)
    last_write_revision: int = 0

    def obj(self, key: str, default=None):
        entry = self.entries.get(key)
        if entry is None:
            return default
        return decode_value(entry.value, default)

    def raw(self, key: str) -> Optional[bytes]:
        entry = self.entries.get(key)
        return None if entry is None else entry.value

    def meta(self, key: str) -> Optional[BaseEntry]:
        return self.entries.get(key)

    def exists(self, key: str) -> bool:
        return key in self.entries

    def keys(self, prefix: str = "") -> List[str]:
        return sorted((k for k in self.entries if k.startswith(prefix)), key=lambda k: k.encode("utf-8"))

    def copy(self) -> "BaseState":
        return BaseState(
            revision=self.revision,
            entries={k: v.copy() for k, v in self.entries.items()},
            last_write_revision=self.last_write_revision,
        )

    def apply_plan(self, plan: "Plan", tx_revision: int) -> None:
        for write in plan.writes:
            old = self.entries.get(write.key)
            if write.delete:
                self.entries.pop(write.key, None)
                continue
            if old is None:
                self.entries[write.key] = BaseEntry(
                    value=write.value or b"",
                    mod_revision=tx_revision,
                    create_revision=tx_revision,
                    version=1,
                )
            else:
                self.entries[write.key] = BaseEntry(
                    value=write.value or b"",
                    mod_revision=tx_revision,
                    create_revision=old.create_revision or old.mod_revision,
                    version=old.version + 1,
                )
        if plan.writes:
            self.last_write_revision = max(self.last_write_revision, int(tx_revision or 0))


@dataclass
class DraftEntry:
    kind: str  # patch / replace / delete
    fields: Dict[str, Any] = field(default_factory=dict)
    value: Any = None

    def copy(self) -> "DraftEntry":
        return DraftEntry(self.kind, copy.deepcopy(self.fields), copy.deepcopy(self.value))


@dataclass
class Draft:
    entries: Dict[str, DraftEntry] = field(default_factory=dict)
    generation: int = 0

    def is_empty(self) -> bool:
        return not self.entries


class View:
    """只读叠加视图，绝不隐式访问远端。"""

    def __init__(self, base: Optional[BaseState], draft: Optional[Draft]):
        self._base = base
        self._draft = draft or Draft()

    @property
    def base(self) -> Optional[BaseState]:
        return self._base

    @property
    def draft_generation(self) -> int:
        return self._draft.generation

    def _override_raw(self, key: str) -> Tuple[bool, Optional[bytes]]:
        entry = self._draft.entries.get(key)
        if entry is None:
            return False, None
        if entry.kind == "delete":
            return True, None
        if entry.kind == "replace":
            return True, encode_value(entry.value)
        # patch
        base_entry = None if self._base is None else self._base.entries.get(key)
        if base_entry is None:
            obj = {}
        else:
            obj = decode_value(base_entry.value, {})
            if not isinstance(obj, dict):
                raise FieldConflict(key, "", "patch on non-object value")
            obj = dict(obj)
        obj.update(entry.fields)
        return True, encode_value(obj)

    def raw(self, key: str) -> Optional[bytes]:
        overridden, value = self._override_raw(key)
        if overridden:
            return value
        return None if self._base is None else self._base.raw(key)

    def obj(self, key: str, default=None):
        raw = self.raw(key)
        if raw is None:
            return default
        return decode_value(raw, default)

    def exists(self, key: str) -> bool:
        return self.raw(key) is not None

    def keys(self, prefix: str = "") -> List[str]:
        keys: Set[str] = set()
        if self._base is not None:
            keys.update(k for k in self._base.entries if k.startswith(prefix))
        for key, entry in self._draft.entries.items():
            if not key.startswith(prefix):
                continue
            if entry.kind == "delete":
                keys.discard(key)
            else:
                keys.add(key)
        return sorted(keys, key=lambda k: k.encode("utf-8"))

    def items(self, prefix: str = "") -> List[Tuple[str, Any]]:
        out = []
        for key in self.keys(prefix):
            out.append((key, self.obj(key)))
        return out


@dataclass(frozen=True)
class PlanWrite:
    key: str
    value: Optional[bytes]
    delete: bool
    expected_kind: str  # create / mod
    expected_revision: int


@dataclass
class Plan:
    writes: Tuple[PlanWrite, ...]
    compares: Tuple[Compare, ...]
    dependencies: Tuple[str, ...]
    base_revision: int
    draft_generation: int
    run_id: str = ""
    client_id: str = ""
    epoch: int = 0
    session_id: str = ""
    meta: Dict[str, Any] = field(default_factory=dict)
    plan_id: str = ""
    intent: str = ""
    total_bytes: int = 0
    op_count: int = 0

    @property
    def id(self) -> str:
        return self.plan_id

    @property
    def empty(self) -> bool:
        """无业务写且无事件/进度/检查点记录时为空计划。"""
        if self.writes:
            return False
        if self.meta.get("event_id") or self.meta.get("checkpoint") or self.meta.get("persist_progress"):
            return False
        return True

    @property
    def has_control_record(self) -> bool:
        return bool(self.meta.get("event_id") or self.meta.get("checkpoint") or self.meta.get("persist_progress"))

    def summary(self) -> Dict[str, Any]:
        return {
            "id": self.plan_id,
            "writes": [
                {"key": w.key, "delete": w.delete, "expected": [w.expected_kind, w.expected_revision]}
                for w in self.writes
            ],
            "meta": copy.deepcopy(self.meta),
            "op_count": self.op_count,
        }


@dataclass
class CommitResult:
    status: str  # complete / no_changes / unknown / failed
    op_id: str = ""
    revision: int = 0
    intent: str = ""
    idempotent: bool = False
    event_id: Optional[str] = None
    writes: int = 0
    reason: str = ""
    frame_seq: Optional[int] = None
    offset_ns: Optional[int] = None

    @property
    def unknown(self) -> bool:
        return self.status == "unknown"

    @property
    def complete(self) -> bool:
        return self.status == "complete"

    @property
    def no_changes(self) -> bool:
        return self.status == "no_changes"

    def require_complete_or_no_changes(self) -> "CommitResult":
        if self.status in ("complete", "no_changes"):
            return self
        if self.status == "unknown":
            raise UnknownResult(self.op_id)
        raise CommitFailed(self.reason or self.status, self.op_id)


def _canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def _semantic_payload(
    run_id: str,
    writes: Sequence[PlanWrite],
    meta: Dict[str, Any],
    input_version: Any = None,
    binding_version: Any = None,
) -> Dict[str, Any]:
    items = []
    for write in writes:
        items.append(
            {
                "key": write.key,
                "delete": bool(write.delete),
                "value": None if write.value is None else write.value.hex(),
            }
        )
    semantic = {
        "run": run_id,
        "writes": items,
        "meta": {
            k: meta.get(k)
            for k in ("seq", "offset_ns", "event_id", "kind", "checkpoint", "checkpoint_index", "input_version", "binding_version", "requires_ack")
            if meta.get(k) is not None
        },
        "input_version": input_version,
        "binding_version": binding_version,
    }
    return semantic


class Workspace:
    def __init__(
        self,
        store=None,
        prefixes: Sequence[str] = (),
        client_id: Optional[str] = None,
        run_id: str = "",
        epoch: int = 0,
        session_id: str = "",
        max_txn_ops: Optional[int] = None,
        max_txn_bytes: Optional[int] = None,
    ):
        self.store = store
        self.prefixes: List[str] = list(prefixes)
        self.client_id = client_id or ""
        self.run_id = run_id
        self.epoch = epoch
        self.session_id = session_id
        self.max_txn_ops = max_txn_ops
        self.max_txn_bytes = max_txn_bytes
        self.base: Optional[BaseState] = None
        self.draft = Draft()
        self._generation = 0

    # ---- 本地构造/读取 ----
    @property
    def view(self) -> View:
        return View(self.base, self.draft)

    @property
    def synced(self) -> bool:
        return self.base is not None

    @property
    def dirty(self) -> bool:
        return bool(self.draft.entries)

    @property
    def generation(self) -> int:
        return self._generation

    def _touch(self) -> None:
        self._generation += 1
        self.draft.generation = self._generation

    # ---- 声明 ----
    def declare_patch(self, key: str, fields: Dict[str, Any], *, strict_overlap: bool = False) -> None:
        if not isinstance(fields, dict):
            raise ValidationError("fields", fields, "patch must be a dict")
        existing = self.draft.entries.get(key)
        if existing is not None and existing.kind == "delete":
            if strict_overlap:
                raise FieldConflict(key, "tombstone")
            self.draft.entries[key] = DraftEntry("patch", dict(fields))
            self._touch()
            return
        if existing is None:
            self.draft.entries[key] = DraftEntry("patch", dict(fields))
        elif existing.kind == "replace":
            if isinstance(existing.value, dict):
                merged = dict(existing.value)
                merged.update(fields)
                existing.value = merged
            elif isinstance(fields, dict) and not fields:
                pass
            else:
                raise FieldConflict(key, "", "cannot patch replaced non-object")
        else:
            if strict_overlap and any(name in existing.fields for name in fields):
                name = next(name for name in fields if name in existing.fields)
                raise FieldConflict(key, name)
            existing.fields.update(fields)
        self._touch()

    def declare_replace(self, key: str, value: Any) -> None:
        self.draft.entries[key] = DraftEntry("replace", value=copy.deepcopy(value))
        self._touch()

    def declare_delete(self, key: str) -> None:
        self.draft.entries[key] = DraftEntry("delete")
        self._touch()

    def discard(self) -> None:
        self.draft = Draft()
        self._generation += 1
        self.draft.generation = self._generation

    # ---- 同步 ----
    def _fetch_base(self, store, prefixes: Sequence[str], retries: int = 3) -> BaseState:
        last_exc = None
        for _attempt in range(max(1, retries)):
            revision = int(store.current_revision())
            try:
                entries: Dict[str, BaseEntry] = {}
                for prefix in prefixes:
                    items = store.get_prefix(prefix, revision=revision)
                    for key, value, meta in items:
                        if meta.mod_revision > revision:
                            raise EtcdError("inconsistent revision during snapshot")
                        entries[key] = BaseEntry(
                            value=value,
                            mod_revision=meta.mod_revision,
                            create_revision=meta.create_revision,
                            version=meta.version,
                        )
                return BaseState(revision=revision, entries=entries)
            except EtcdError as exc:
                last_exc = exc
                text = str(exc).lower()
                if "compact" in text or "inconsistent revision" in text:
                    continue
                raise
        if last_exc is not None:
            raise last_exc
        raise EtcdError("snapshot failed")

    def sync(self, store=None, prefixes: Optional[Sequence[str]] = None, *, allow_rebase: bool = False) -> BaseState:
        store = store or self.store
        if store is None:
            raise NotSynced("workspace has no etcd store")
        prefixes = list(prefixes) if prefixes is not None else list(self.prefixes)
        if self.dirty:
            if not allow_rebase:
                raise DirtyWorkspace("workspace has uncommitted draft; pass allow_rebase=True or discard()")
            new_base = self._fetch_base(store, prefixes)
            if self.base is None:
                self.base = new_base
                return self.base
            merged_draft = self._three_way_rebase(self.base, new_base, self.draft)
            self.base = new_base
            self.draft = merged_draft
            if not self.draft.entries:
                self._generation += 1
            self.draft.generation = self._generation
            return self.base
        self.base = self._fetch_base(store, prefixes)
        return self.base

    def _three_way_rebase(self, old_base: BaseState, new_base: BaseState, draft: Draft) -> Draft:
        conflicts: List[Dict[str, Any]] = []
        new_entries: Dict[str, DraftEntry] = {}
        for key, entry in draft.entries.items():
            old_entry = old_base.entries.get(key)
            new_entry = new_base.entries.get(key)
            old_raw = old_entry.value if old_entry is not None else None
            new_raw = new_entry.value if new_entry is not None else None
            remote_changed = (old_entry is None) != (new_entry is None) or old_raw != new_raw
            if not remote_changed:
                new_entries[key] = entry.copy()
                continue
            if entry.kind == "delete":
                if new_entry is not None:
                    conflicts.append({"key": key, "field": "", "local": "<delete>", "remote": decode_value(new_raw)})
                # 远端也已不存在则本地 tombstone 已无作用，丢弃
                continue
            if entry.kind == "replace":
                desired = encode_value(entry.value)
                if new_entry is not None and new_raw == desired:
                    continue
                if old_entry is None and new_entry is None:
                    continue
                conflicts.append(
                    {
                        "key": key,
                        "field": "",
                        "local": entry.value,
                        "remote": decode_value(new_raw) if new_entry is not None else "<absent>",
                    }
                )
                continue
            # patch: 字段级三方合并
            if old_entry is not None and new_entry is None:
                conflicts.append(
                    {
                        "key": key,
                        "field": next(iter(entry.fields), ""),
                        "local": entry.fields,
                        "remote": "<deleted>",
                    }
                )
                continue
            old_obj = decode_value(old_raw, {}) if old_entry is not None else {}
            new_obj = decode_value(new_raw, {}) if new_entry is not None else {}
            if not isinstance(old_obj, dict) or not isinstance(new_obj, dict):
                conflicts.append({"key": key, "field": "", "local": entry.fields, "remote": decode_value(new_raw)})
                continue
            merged_fields: Dict[str, Any] = {}
            for name, local_val in entry.fields.items():
                old_val = old_obj.get(name, MISSING)
                remote_val = new_obj.get(name, MISSING)
                if remote_val == old_val:
                    if local_val != remote_val:
                        merged_fields[name] = local_val
                elif local_val == old_val:
                    # 本地并未改变该字段，采用远端值（无需补丁）
                    continue
                elif local_val == remote_val:
                    continue
                else:
                    conflicts.append(
                        {
                            "key": key,
                            "field": name,
                            "local": None if local_val is MISSING else local_val,
                            "remote": None if remote_val is MISSING else remote_val,
                        }
                    )
            if merged_fields:
                new_entries[key] = DraftEntry("patch", dict(merged_fields))
        if conflicts:
            raise RebaseConflict(conflicts)
        return Draft(entries=new_entries, generation=draft.generation)

    # ---- 计划 ----
    def plan(
        self,
        *,
        dependencies: Sequence[str] = (),
        meta: Optional[Dict[str, Any]] = None,
        client_id: Optional[str] = None,
        run_id: Optional[str] = None,
        epoch: Optional[int] = None,
        session_id: Optional[str] = None,
        max_ops: Optional[int] = None,
        max_bytes: Optional[int] = None,
        input_version: Any = None,
        binding_version: Any = None,
    ) -> Plan:
        if self.base is None:
            raise NotSynced("workspace is not synced; call sync() first")
        meta = dict(meta or {})
        writes: List[PlanWrite] = []
        compares: List[Compare] = []
        compared_keys: Set[str] = set()
        for key in sorted(self.draft.entries, key=lambda k: k.encode("utf-8")):
            entry = self.draft.entries[key]
            base_entry = self.base.entries.get(key)
            if entry.kind == "delete":
                if base_entry is None:
                    continue
                expected_kind, expected_rev = "mod", base_entry.mod_revision
                value: Optional[bytes] = None
                is_delete = True
            elif entry.kind == "replace":
                target = encode_value(entry.value)
                is_delete = False
                if base_entry is not None and base_entry.value == target:
                    continue
                if base_entry is None:
                    expected_kind, expected_rev = "create", 0
                else:
                    expected_kind, expected_rev = "mod", base_entry.mod_revision
                value = target
            else:  # patch
                base_obj = decode_value(base_entry.value, {}) if base_entry is not None else {}
                if not isinstance(base_obj, dict):
                    raise FieldConflict(key, "", "cannot patch non-object remote value")
                new_obj = dict(base_obj)
                for name, val in entry.fields.items():
                    if val is MISSING:
                        new_obj.pop(name, None)
                    else:
                        new_obj[name] = copy.deepcopy(val)
                target = encode_value(new_obj)
                if base_entry is not None and (base_entry.value == target or base_obj == new_obj):
                    continue
                if base_entry is None:
                    expected_kind, expected_rev = "create", 0
                else:
                    expected_kind, expected_rev = "mod", base_entry.mod_revision
                value = target
                is_delete = False
            writes.append(
                PlanWrite(
                    key=key,
                    value=value,
                    delete=is_delete,
                    expected_kind=expected_kind,
                    expected_revision=expected_rev,
                )
            )
            if expected_kind == "create":
                compares.append(version(key, 0))
            else:
                compares.append(mod(key, expected_rev))
            compared_keys.add(key)

        deps: List[str] = []
        for dep_key in dependencies:
            if dep_key in compared_keys:
                continue
            deps.append(dep_key)
            dep_entry = self.base.entries.get(dep_key)
            if dep_entry is None:
                compares.append(version(dep_key, 0))
            else:
                compares.append(mod(dep_key, dep_entry.mod_revision))
            compared_keys.add(dep_key)

        total_bytes = 0
        for write in writes:
            total_bytes += len(write.key.encode("utf-8")) + len(write.value or b"")
        for compare in compares:
            if compare.field == "value":
                total_bytes += len(compare.key.encode("utf-8")) + len(to_bytes(compare.target))
            else:
                total_bytes += len(compare.key.encode("utf-8")) + 8
        op_count = len(compares) + len(writes)

        limit_ops = max_ops if max_ops is not None else self.max_txn_ops
        limit_bytes = max_bytes if max_bytes is not None else self.max_txn_bytes
        if limit_ops is not None and op_count > int(limit_ops):
            raise TooLarge(op_count, int(limit_ops), "ops")
        if limit_bytes is not None and total_bytes > int(limit_bytes):
            raise TooLarge(total_bytes, int(limit_bytes), "bytes")

        effective_run = self.run_id if run_id is None else run_id
        effective_client = self.client_id if client_id is None else client_id
        effective_epoch = self.epoch if epoch is None else epoch
        effective_session = self.session_id if session_id is None else session_id
        semantic = _semantic_payload(effective_run, writes, meta, input_version, binding_version)
        intent_payload = {"v": 1, "semantic": semantic}
        intent = hashlib.sha256(_canonical_json(semantic)).hexdigest()
        # plan.id / op_id 只绑定稳定语义（run、目标键值、帧序号、事件与绑定版本），
        # 不绑定 client/epoch/base draft 代次，从而跨接替重算得到同一 op_id。
        plan_id = hashlib.sha256(_canonical_json(intent_payload)).hexdigest()[:32]
        return Plan(
            writes=tuple(writes),
            compares=tuple(compares),
            dependencies=tuple(deps),
            base_revision=self.base.revision,
            draft_generation=self.draft.generation,
            run_id=effective_run,
            client_id=effective_client,
            epoch=effective_epoch,
            session_id=effective_session,
            meta=meta,
            plan_id=plan_id,
            intent=intent,
            total_bytes=total_bytes,
            op_count=op_count,
        )

    # ---- 提交后的本地确认 ----
    def confirm_plan(self, plan: Plan, tx_revision: int) -> None:
        if self.base is None:
            raise NotSynced("workspace is not synced")
        self.base.apply_plan(plan, tx_revision)
        # 只清除本计划的草稿代次；若有后来草稿则保留
        if plan.draft_generation == self.draft.generation:
            self.draft = Draft()
            self._generation += 1
            self.draft.generation = self._generation

    def validate_plan_frozen(self, plan: Plan) -> None:
        if self.base is None:
            raise NotSynced("workspace is not synced")
        if plan.base_revision != self.base.revision or plan.draft_generation != self.draft.generation:
            raise Conflict("workspace", 0)

    # ---- 无控制面的简单事务提交（本地测试/独立工作区） ----
    def commit(self, plan: Plan, op_id: Optional[str] = None, *, store=None) -> CommitResult:
        store = store or self.store
        if store is None:
            raise NotSynced("workspace has no etcd store")
        self.validate_plan_frozen(plan)
        op_id = op_id or plan.plan_id
        if plan.empty:
            if plan.draft_generation == self.draft.generation:
                self.draft = Draft()
                self._generation += 1
                self.draft.generation = self._generation
            return CommitResult(status="no_changes", op_id=op_id, intent=plan.intent, writes=0)
        success = []
        for write in plan.writes:
            if write.delete:
                success.append(Delete(write.key))
            else:
                success.append(Put(write.key, write.value or b""))
        result = store.txn(list(plan.compares), success)
        if not result.succeeded:
            raise Conflict(plan.writes[0].key if plan.writes else "<plan>", 1)
        self.confirm_plan(plan, result.revision)
        return CommitResult(
            status="complete",
            op_id=op_id,
            revision=result.revision,
            intent=plan.intent,
            writes=len(plan.writes),
            event_id=plan.meta.get("event_id"),
        )
