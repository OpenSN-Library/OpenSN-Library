"""内存 etcd v3 语义桩：支持 revision、历史版本读取、Txn 比较、Lease TTL 与故障注入。"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

from ..errors import EtcdError
from .etcdstore import Compare, Delete, KeyMeta, Put, TxnResult, to_bytes


@dataclass
class _Entry:
    value: bytes
    create_revision: int
    mod_revision: int
    version: int
    lease_id: int = 0


@dataclass
class _History:
    mod_revision: int
    entry: Optional[_Entry]


@dataclass
class _Lease:
    lease_id: int
    ttl: int
    deadline: float


class MemoryEtcd:
    def __init__(self, time_source: Optional[Callable[[], float]] = None):
        self.lock = threading.RLock()
        self._data: Dict[str, _Entry] = {}
        self._history: Dict[str, List[_History]] = {}
        self._revision = 0
        self._leases: Dict[int, _Lease] = {}
        self._next_lease = 1000
        self._now = time_source or time.monotonic

        # 观测与故障注入
        self.rpc_count = 0
        self.txn_count = 0
        self.get_count = 0
        self.put_count = 0
        self.fail_next_txn_before_apply = False
        self.drop_next_txn_response = False
        self.fail_next_txn_message = "simulated etcd failure"
        self.on_get_prefix: Optional[Callable[[str, Optional[int]], None]] = None
        self.on_txn_before: Optional[Callable[["MemoryEtcd", Sequence[Compare], Sequence[Any]], None]] = None

    # ---- 统计 ----
    def reset_rpc_count(self) -> None:
        self.rpc_count = 0
        self.txn_count = 0
        self.get_count = 0
        self.put_count = 0

    # ---- 内部 ----
    def _expire_locked(self) -> None:
        now = self._now()
        expired = [lid for lid, lease in self._leases.items() if lease.deadline <= now]
        if not expired:
            return
        for lid in expired:
            self._leases.pop(lid, None)
        keys = [k for k, e in self._data.items() if e.lease_id in expired]
        if keys:
            rev = self._revision + 1
            self._revision = rev
            for key in keys:
                self._data.pop(key, None)
                self._history.setdefault(key, []).append(_History(rev, None))

    def _history_lookup_locked(self, key: str, revision: int) -> Optional[_Entry]:
        records = self._history.get(key)
        if not records:
            entry = self._data.get(key)
            if entry is not None and entry.mod_revision <= revision:
                return entry
            return None
        latest = None
        for record in records:
            if record.mod_revision <= revision:
                latest = record
            else:
                break
        return None if latest is None else latest.entry

    def _meta(self, key: str, entry: _Entry) -> KeyMeta:
        return KeyMeta(
            key=key,
            mod_revision=entry.mod_revision,
            create_revision=entry.create_revision,
            version=entry.version,
            lease_id=entry.lease_id,
        )

    def _compare_ok_locked(self, item: Compare) -> bool:
        entry = self._data.get(item.key)
        if item.field == "version":
            actual: Any = entry.version if entry else 0
        elif item.field == "create_revision":
            actual = entry.create_revision if entry else 0
        elif item.field == "mod_revision":
            actual = entry.mod_revision if entry else 0
        elif item.field == "value":
            actual = entry.value if entry else b""
        elif item.field == "lease":
            actual = entry.lease_id if entry else 0
        else:
            return False
        target = item.target
        if item.field == "value":
            target = to_bytes(target)
        else:
            target = int(target)
        if item.op == "=":
            return actual == target
        if item.op == "!=":
            return actual != target
        if item.op == "<":
            return actual < target
        if item.op == ">":
            return actual > target
        return False

    def _apply_locked(self, ops: Sequence[Union[Put, Delete]]) -> bool:
        if not ops:
            return False
        # 先检查 lease 是否存在（未过期由外层先清理）
        for op in ops:
            if isinstance(op, Put) and op.lease_id and op.lease_id not in self._leases:
                raise EtcdError(f"lease {op.lease_id} not found")
        rev = self._revision + 1
        self._revision = rev
        for op in ops:
            if isinstance(op, Put):
                value = to_bytes(op.value)
                old = self._data.get(op.key)
                if old is None:
                    entry = _Entry(value, rev, rev, 1, int(op.lease_id or 0))
                else:
                    entry = _Entry(
                        value,
                        old.create_revision,
                        rev,
                        old.version + 1,
                        int(op.lease_id) if op.lease_id else 0,
                    )
                self._data[op.key] = entry
                self._history.setdefault(op.key, []).append(_History(rev, entry))
            elif isinstance(op, Delete):
                old = self._data.pop(op.key, None)
                if old is not None:
                    self._history.setdefault(op.key, []).append(_History(rev, None))
            else:
                raise ValueError(f"unknown txn op {op!r}")
        return True

    # ---- Store 协议 ----
    def get(self, key: str, revision: Optional[int] = None) -> Tuple[Optional[bytes], Optional[KeyMeta]]:
        with self.lock:
            self.rpc_count += 1
            self.get_count += 1
            self._expire_locked()
            if revision is None:
                entry = self._data.get(key)
            else:
                entry = self._history_lookup_locked(key, int(revision))
            if entry is None:
                return None, None
            return entry.value, self._meta(key, entry)

    def get_prefix(self, prefix: str, revision: Optional[int] = None) -> List[Tuple[str, bytes, KeyMeta]]:
        with self.lock:
            self.rpc_count += 1
            self.get_count += 1
            self._expire_locked()
            if revision is None:
                keys = sorted((k for k in self._data if k.startswith(prefix)), key=lambda k: k.encode("utf-8"))
                result = [(k, self._data[k].value, self._meta(k, self._data[k])) for k in keys]
            else:
                rev = int(revision)
                all_keys = set(self._history) | set(self._data)
                out = []
                for key in sorted((k for k in all_keys if k.startswith(prefix)), key=lambda k: k.encode("utf-8")):
                    entry = self._history_lookup_locked(key, rev)
                    if entry is not None:
                        out.append((key, entry.value, self._meta(key, entry)))
                result = out
            hook = self.on_get_prefix
        if hook is not None:
            hook(prefix, revision)
        return result

    def iter_prefix_keys(self, prefix: str, revision: Optional[int] = None, page_limit: int = 128) -> List[str]:
        with self.lock:
            self.rpc_count += 1
            self.get_count += 1
            self._expire_locked()
            if revision is None:
                keys = [k for k in self._data if k.startswith(prefix)]
            else:
                rev = int(revision)
                all_keys = set(self._history) | set(self._data)
                keys = [k for k in all_keys if k.startswith(prefix) and self._history_lookup_locked(k, rev) is not None]
            result = sorted(keys, key=lambda k: k.encode("utf-8"))
            hook = self.on_get_prefix
        if hook is not None:
            hook(prefix, revision)
        return result

    def current_revision(self, anchor: str = "/opensn/control/v1/mode") -> int:
        with self.lock:
            self.rpc_count += 1
            self.get_count += 1
            self._expire_locked()
            return self._revision

    def txn(
        self,
        compares: Sequence[Compare],
        success: Sequence[Union[Put, Delete]],
        failure: Sequence[Union[Put, Delete]] = (),
    ) -> TxnResult:
        with self.lock:
            self.rpc_count += 1
            self.txn_count += 1
            self._expire_locked()
            if self.on_txn_before is not None:
                self.on_txn_before(self, compares, success)
            if self.fail_next_txn_before_apply:
                self.fail_next_txn_before_apply = False
                raise EtcdError(self.fail_next_txn_message)
            ok = all(self._compare_ok_locked(item) for item in compares)
            ops = success if ok else failure
            if ok:
                self._apply_locked(ops)
            revision = self._revision
            if self.drop_next_txn_response:
                self.drop_next_txn_response = False
                raise EtcdError("simulated lost transaction response")
            return TxnResult(succeeded=ok, revision=revision)

    # ---- Lease ----
    def lease_grant(self, ttl: int) -> int:
        with self.lock:
            self.rpc_count += 1
            self._expire_locked()
            self._next_lease += 1
            self._leases[self._next_lease] = _Lease(self._next_lease, int(ttl), self._now() + int(ttl))
            return self._next_lease

    def lease_keepalive(self, lease_id: int) -> Optional[int]:
        with self.lock:
            self.rpc_count += 1
            self._expire_locked()
            lease = self._leases.get(int(lease_id))
            if lease is None:
                return 0
            lease.deadline = self._now() + lease.ttl
            return lease.ttl

    def lease_revoke(self, lease_id: int) -> None:
        with self.lock:
            self.rpc_count += 1
            self._expire_locked()
            lease = self._leases.pop(int(lease_id), None)
            if lease is None:
                return
            keys = [k for k, e in self._data.items() if e.lease_id == lease.lease_id]
            if keys:
                rev = self._revision + 1
                self._revision = rev
                for key in keys:
                    self._data.pop(key, None)
                    self._history.setdefault(key, []).append(_History(rev, None))

    def expire_lease(self, lease_id: int) -> None:
        """测试辅助：立即让某 Lease 过期。"""
        with self.lock:
            lease = self._leases.get(int(lease_id))
            if lease is not None:
                lease.deadline = self._now() - 1
            self._expire_locked()

    def expire_leases(self) -> None:
        self.expire_all_leases()

    def expire_all_leases(self) -> None:
        with self.lock:
            for lease in self._leases.values():
                lease.deadline = self._now() - 1
            self._expire_locked()

    # ---- 测试辅助 ----
    def seed(self, key: str, value: Any, lease_id: int = 0) -> int:
        with self.lock:
            self._revision += 1
            rev = self._revision
            value_b = to_bytes(value)
            old = self._data.get(key)
            if old is None:
                entry = _Entry(value_b, rev, rev, 1, lease_id)
            else:
                entry = _Entry(value_b, old.create_revision, rev, old.version + 1, lease_id)
            self._data[key] = entry
            self._history.setdefault(key, []).append(_History(rev, entry))
            return rev

    def delete_direct(self, key: str) -> int:
        with self.lock:
            self._revision += 1
            rev = self._revision
            old = self._data.pop(key, None)
            if old is not None:
                self._history.setdefault(key, []).append(_History(rev, None))
            return rev

    def dump(self, prefix: str = "") -> Dict[str, bytes]:
        with self.lock:
            self._expire_locked()
            return {k: v.value for k, v in self._data.items() if k.startswith(prefix)}

    def close(self) -> None:
        pass
