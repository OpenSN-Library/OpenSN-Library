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
from types import MappingProxyType
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

from ..errors import (
    CommitFailed,
    Conflict,
    DirtyWorkspace,
    EtcdError,
    FieldConflict,
    Locked,
    NotSynced,
    OpenSNError,
    RebaseConflict,
    TooLarge,
    UnknownResult,
    ValidationError,
)
from .etcdstore import Compare, Delete, Put, TxnResult, create, mod, to_bytes, version


MISSING = object()
INT64_MAX = 2 ** 63 - 1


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


def freeze_meta(value: Any) -> Any:
    if isinstance(value, Mapping):
        return MappingProxyType({str(k): freeze_meta(v) for k, v in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(freeze_meta(v) for v in value)
    if isinstance(value, (set, frozenset)):
        return frozenset(freeze_meta(v) for v in value)
    return copy.deepcopy(value)


def thaw_meta(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {k: thaw_meta(v) for k, v in value.items()}
    if isinstance(value, (tuple, list)):
        return [thaw_meta(v) for v in value]
    if isinstance(value, (set, frozenset)):
        return sorted(thaw_meta(v) for v in value)
    return value


def _canonical_json(obj: Any) -> bytes:
    return json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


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

    def apply_writes(self, writes, tx_revision: int, skip_keys: Optional[Set[str]] = None) -> None:
        skip_keys = skip_keys or set()
        touched = False
        for write in writes:
            if write.key in skip_keys:
                continue
            old = self.entries.get(write.key)
            if write.delete:
                if old is not None:
                    self.entries.pop(write.key, None)
                    touched = True
                continue
            target = write.value or b""
            if old is not None and old.mod_revision == int(tx_revision or 0) and old.value == target:
                continue
            if old is None:
                self.entries[write.key] = BaseEntry(
                    value=target,
                    mod_revision=int(tx_revision or 0),
                    create_revision=int(tx_revision or 0),
                    version=1,
                )
            else:
                if old.value == target and old.mod_revision >= int(tx_revision or 0):
                    continue
                self.entries[write.key] = BaseEntry(
                    value=target,
                    mod_revision=int(tx_revision or 0),
                    create_revision=old.create_revision or old.mod_revision,
                    version=old.version + 1,
                )
            touched = True
        if (writes and (touched or skip_keys)) and tx_revision:
            self.last_write_revision = max(self.last_write_revision, int(tx_revision or 0))

    def apply_plan(self, plan: "Plan", tx_revision: int, skip_keys: Optional[Set[str]] = None) -> None:
        self.apply_writes(plan.writes, tx_revision, skip_keys=skip_keys)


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
        return [(key, self.obj(key)) for key in self.keys(prefix)]


@dataclass(frozen=True)
class PlanWrite:
    key: str
    value: Optional[bytes]
    delete: bool
    expected_kind: str  # create / mod
    expected_revision: int


def _meta_semantic(meta: Mapping[str, Any]) -> Dict[str, Any]:
    keys = (
        "seq",
        "offset_ns",
        "event_id",
        "kind",
        "checkpoint",
        "checkpoint_index",
        "input_version",
        "binding_version",
        "requires_ack",
        "generation",
    )
    return {k: meta.get(k) for k in keys if meta.get(k) is not None}


def _semantic_payload(
    run_id: str,
    writes: Sequence[PlanWrite],
    meta: Mapping[str, Any],
    input_version: Any = None,
    binding_version: Any = None,
) -> Dict[str, Any]:
    items = [
        {
            "key": write.key,
            "delete": bool(write.delete),
            "value": None if write.value is None else write.value.hex(),
        }
        for write in writes
    ]
    return {
        "run": run_id,
        "writes": items,
        "meta": _meta_semantic(meta),
        "input_version": input_version,
        "binding_version": binding_version,
    }


def _operation_identity(
    run_id: str,
    meta: Mapping[str, Any],
    progress_token: int,
    draft_generation: int,
    input_version: Any,
    binding_version: Any,
) -> Dict[str, Any]:
    if meta.get("checkpoint"):
        return {
            "v": 3,
            "kind": "checkpoint",
            "run": run_id,
            "input_version": input_version,
            "binding_version": binding_version,
            "checkpoint_index": meta.get("checkpoint_index"),
            "seq": meta.get("seq"),
        }
    if meta.get("seq") is not None:
        return {
            "v": 3,
            "kind": "trace",
            "run": run_id,
            "input_version": input_version,
            "binding_version": binding_version,
            "seq": meta.get("seq"),
            "event_id": meta.get("event_id"),
        }
    return {
        "v": 3,
        "kind": "operation",
        "run": run_id,
        "progress_token": int(progress_token),
        "draft_generation": int(draft_generation),
        "input_version": input_version,
        "binding_version": binding_version,
    }


def _plan_integrity(
    writes: Sequence[PlanWrite],
    compares: Sequence[Compare],
    dependencies: Sequence[str],
    base_revision: int,
    draft_generation: int,
    progress_token: int,
    run_id: str,
    client_id: str,
    epoch: int,
    session_id: str,
    meta: Mapping[str, Any],
    plan_id: str,
    intent: str,
) -> str:
    payload = {
        "writes": [
            {
                "key": w.key,
                "value": None if w.value is None else w.value.hex(),
                "delete": bool(w.delete),
                "kind": w.expected_kind,
                "rev": int(w.expected_revision),
            }
            for w in writes
        ],
        "compares": [
            {
                "key": c.key,
                "field": c.field,
                "op": c.op,
                "target": c.target.hex() if isinstance(c.target, bytes) else (
                    c.target.hex() if isinstance(c.target, bytearray) else c.target
                ),
            }
            for c in compares
        ],
        "deps": list(dependencies),
        "base_rev": int(base_revision),
        "draft_gen": int(draft_generation),
        "progress_token": int(progress_token),
        "run": run_id,
        "client": client_id,
        "epoch": int(epoch),
        "session": session_id,
        "meta": thaw_meta(meta),
        "plan_id": plan_id,
        "intent": intent,
    }
    return hashlib.sha256(_canonical_json(payload)).hexdigest()


@dataclass(frozen=True)
class Plan:
    writes: Tuple[PlanWrite, ...]
    compares: Tuple[Compare, ...]
    dependencies: Tuple[str, ...]
    base_revision: int
    draft_generation: int
    progress_token: int = 0
    run_id: str = ""
    client_id: str = ""
    epoch: int = 0
    session_id: str = ""
    meta: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    plan_id: str = ""
    intent: str = ""
    total_bytes: int = 0
    op_count: int = 0
    integrity: str = ""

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

    def verify_integrity(self) -> None:
        expected = _plan_integrity(
            self.writes,
            self.compares,
            self.dependencies,
            self.base_revision,
            self.draft_generation,
            self.progress_token,
            self.run_id,
            self.client_id,
            self.epoch,
            self.session_id,
            self.meta,
            self.plan_id,
            self.intent,
        )
        if expected != self.integrity:
            raise Conflict("<plan-integrity>", 1)

    def summary(self) -> Dict[str, Any]:
        return {
            "id": self.plan_id,
            "writes": [
                {"key": w.key, "delete": w.delete, "expected": [w.expected_kind, w.expected_revision]}
                for w in self.writes
            ],
            "meta": thaw_meta(self.meta),
            "op_count": self.op_count,
        }


@dataclass
class CommitResult:
    status: str  # complete / no_changes / unknown / failed
    op_id: str = ""
    revision: int = 0
    intent: str = ""
    idempotent: bool = False
    superseded: bool = False
    event_id: Optional[str] = None
    writes: int = 0
    reason: str = ""
    frame_seq: Optional[int] = None
    offset_ns: Optional[int] = None
    confirmed_parts: Tuple[int, ...] = ()
    unknown_parts: Tuple[int, ...] = ()
    unsent_parts: Tuple[int, ...] = ()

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
        self.progress_token = 0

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
    def _fetch_entries_at_revision(self, store, prefixes: Sequence[str], revision: int) -> Dict[str, BaseEntry]:
        entries: Dict[str, BaseEntry] = {}
        for prefix in prefixes:
            if hasattr(store, "iter_prefix_keys"):
                keys = store.iter_prefix_keys(prefix, revision=revision, page_limit=128)
                for key in keys:
                    value, meta = store.get(key, revision=revision)
                    if meta is None:
                        continue
                    if meta.mod_revision > revision:
                        raise EtcdError("inconsistent revision during snapshot")
                    entries[key] = BaseEntry(
                        value=value or b"",
                        mod_revision=meta.mod_revision,
                        create_revision=meta.create_revision,
                        version=meta.version,
                    )
            else:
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
        return entries

    def _fetch_base(self, store, prefixes: Sequence[str], retries: int = 4) -> BaseState:
        last_exc = None
        for _attempt in range(max(1, retries)):
            revision = int(store.current_revision())
            try:
                entries = self._fetch_entries_at_revision(store, prefixes, revision)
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
                self.progress_token = new_base.revision
                return self.base
            merged_draft = self._three_way_rebase(self.base, new_base, self.draft)
            self.base = new_base
            self.progress_token = new_base.revision
            self.draft = merged_draft
            if not self.draft.entries:
                self._generation += 1
            self.draft.generation = self._generation
            return self.base
        self.base = self._fetch_base(store, prefixes)
        self.progress_token = self.base.revision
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
        meta: Optional[Mapping[str, Any]] = None,
        client_id: Optional[str] = None,
        run_id: Optional[str] = None,
        epoch: Optional[int] = None,
        session_id: Optional[str] = None,
        max_ops: Optional[int] = None,
        max_bytes: Optional[int] = None,
        input_version: Any = None,
        binding_version: Any = None,
        progress_token: Optional[int] = None,
    ) -> Plan:
        if self.base is None:
            raise NotSynced("workspace is not synced; call sync() first")
        meta_copy = copy.deepcopy(dict(meta or {}))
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
            else:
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
        effective_progress = self.progress_token if progress_token is None else int(progress_token)
        semantic = _semantic_payload(effective_run, writes, meta_copy, input_version, binding_version)
        intent = hashlib.sha256(_canonical_json(semantic)).hexdigest()
        identity = _operation_identity(
            effective_run,
            meta_copy,
            effective_progress,
            self.draft.generation,
            input_version,
            binding_version,
        )
        plan_id = hashlib.sha256(_canonical_json(identity)).hexdigest()[:32]
        meta_frozen = freeze_meta(meta_copy)
        writes_t = tuple(writes)
        compares_t = tuple(compares)
        deps_t = tuple(deps)
        integrity = _plan_integrity(
            writes_t,
            compares_t,
            deps_t,
            self.base.revision,
            self.draft.generation,
            effective_progress,
            effective_run,
            effective_client,
            effective_epoch,
            effective_session,
            meta_frozen,
            plan_id,
            intent,
        )
        return Plan(
            writes=writes_t,
            compares=compares_t,
            dependencies=deps_t,
            base_revision=self.base.revision,
            draft_generation=self.draft.generation,
            progress_token=effective_progress,
            run_id=effective_run,
            client_id=effective_client,
            epoch=effective_epoch,
            session_id=effective_session,
            meta=meta_frozen,
            plan_id=plan_id,
            intent=intent,
            total_bytes=total_bytes,
            op_count=op_count,
            integrity=integrity,
        )

    # ---- 提交后的本地确认 ----
    def apply_partial_writes(self, writes, tx_revision: int) -> None:
        if self.base is None:
            raise NotSynced("workspace is not synced")
        self.base.apply_writes(writes, tx_revision)

    def confirm_plan(self, plan: Plan, tx_revision: int, skip_keys: Optional[Set[str]] = None) -> None:
        if self.base is None:
            raise NotSynced("workspace is not synced")
        plan.verify_integrity()
        self.base.apply_plan(plan, tx_revision, skip_keys=skip_keys)
        if tx_revision:
            self.progress_token = int(tx_revision)
        if plan.draft_generation == self.draft.generation:
            self.draft = Draft()
            self._generation += 1
            self.draft.generation = self._generation

    def validate_plan_frozen(self, plan: Plan) -> None:
        if self.base is None:
            raise NotSynced("workspace is not synced")
        plan.verify_integrity()
        if (
            plan.base_revision != self.base.revision
            or plan.draft_generation != self.draft.generation
            or plan.progress_token != self.progress_token
        ):
            raise Conflict("workspace", 0)

    # ---- 无控制面的简单事务提交：仍受 manual 模式守卫保护 ----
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
        from .control import MODE_KEY, OWNER_KEY, _decode_text

        mode_raw, mode_meta = store.get(MODE_KEY)
        mode = _decode_text(mode_raw)
        if mode is None:
            raise Locked("control mode is not initialized; run initialize_manual first")
        if mode != "manual":
            raise Locked(f"environment is {mode!r}; standalone workspace writes are read-only")
        owner_raw, owner_meta = store.get(OWNER_KEY)
        if owner_meta is not None:
            raise Locked("manual mode has an unexpected writer owner; recovery required")
        guard = [
            Compare(MODE_KEY, "value", "manual"),
            mod(MODE_KEY, mode_meta.mod_revision),
            version(OWNER_KEY, 0),
        ]
        success = []
        for write in plan.writes:
            if write.delete:
                success.append(Delete(write.key))
            else:
                success.append(Put(write.key, write.value or b""))
        result = store.txn(guard + list(plan.compares), success)
        if not result.succeeded:
            mode2, _ = store.get(MODE_KEY)
            owner2, owner2_meta = store.get(OWNER_KEY)
            if _decode_text(mode2) != "manual" or owner2_meta is not None:
                raise Locked("mode/owner changed during commit")
            changed = next((w.key for w in plan.writes), "<plan>")
            raise Conflict(changed, 1)
        self.confirm_plan(plan, result.revision)
        return CommitResult(
            status="complete",
            op_id=op_id,
            revision=result.revision,
            intent=plan.intent,
            writes=len(plan.writes),
            event_id=plan.meta.get("event_id"),
        )
