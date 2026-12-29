"""etcd v3 存储适配层。

控制器只依赖本模块的 :class:`Store` 协议：带版本比较的原子 Txn、按
revision 的 Range 读取、以及 Lease 管理。真实环境使用 python-etcd3 的
v3 gRPC 绑定；测试使用 :class:`opensn.declarative.memory_etcd.MemoryEtcd`。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple, Union

from ..errors import EtcdError, NotReady, Unsupported

COMPARE_FIELDS = ("version", "create_revision", "mod_revision", "value", "lease")


@dataclass(frozen=True)
class KeyMeta:
    key: str = ""
    mod_revision: int = 0
    create_revision: int = 0
    version: int = 0
    lease_id: int = 0


@dataclass(frozen=True)
class Compare:
    key: str
    field: str
    target: Any
    op: str = "="

    def __post_init__(self):
        if self.field not in COMPARE_FIELDS:
            raise ValueError(f"unsupported compare field {self.field!r}")


def version(key: str, value: int) -> Compare:
    return Compare(key, "version", int(value))


def create(key: str, value: int) -> Compare:
    return Compare(key, "create_revision", int(value))


def mod(key: str, value: int) -> Compare:
    return Compare(key, "mod_revision", int(value))


def value(key: str, target: Union[bytes, str]) -> Compare:
    return Compare(key, "value", target)


def lease(key: str, lease_id: int) -> Compare:
    return Compare(key, "lease", int(lease_id))


@dataclass(frozen=True)
class Put:
    key: str
    value: bytes
    lease_id: int = 0


@dataclass(frozen=True)
class Delete:
    key: str


@dataclass
class TxnResult:
    succeeded: bool
    revision: int = 0
    responses: Tuple[Any, ...] = ()


def to_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, bytearray):
        return bytes(value)
    return str(value).encode("utf-8")


def parse_endpoints(endpoints: Optional[Sequence[str]] = None) -> List[Tuple[str, int]]:
    if not endpoints:
        env = os.environ.get("OPENSN_ETCD_ENDPOINTS", "")
        if not env:
            host = os.environ.get("ETCD_ADDR", "127.0.0.1")
            port = os.environ.get("ETCD_PORT", "2379")
            endpoints = [f"{host}:{port}"]
        else:
            endpoints = [e.strip() for e in env.split(",") if e.strip()]
    if isinstance(endpoints, str):
        endpoints = [endpoints]
    out = []
    for item in endpoints:
        item = item.strip()
        if "://" in item:
            item = item.split("://", 1)[1]
        if ":" in item:
            host, port = item.rsplit(":", 1)
            out.append((host, int(port)))
        elif item:
            out.append((item, 2379))
    if not out:
        raise NotReady("no etcd endpoint configured")
    return out


def prefix_end(prefix: bytes) -> bytes:
    data = bytearray(prefix)
    while data:
        if data[-1] < 0xFF:
            data[-1] += 1
            return bytes(data[:])
        data.pop()
    return b"\x00"


class PythonEtcdStore:
    """python-etcd3 适配器（真实 etcd v3 协议）。

    说明：python-etcd3 0.12 的 transaction() 只返回 (succeeded, responses)
    且丢弃顶层 header，高层的 Range 构造也会忽略 revision/limit 参数；
    因此读取直接用 KVStub.Range 构造带 revision 的请求，事务成功后的版本
    通过响应或持久回执键回读确认，不依赖子响应头。
    """

    def __init__(self, endpoints=None, client=None, timeout: float = 10.0, user=None, password=None):
        self._endpoints = parse_endpoints(endpoints) if client is None else []
        self._client = client
        self._timeout = timeout
        self._user = user
        self._password = password
        self.rpc_count = 0

    @property
    def client(self):
        if self._client is None:
            try:
                import etcd3  # type: ignore
            except Exception as exc:  # pragma: no cover
                raise Unsupported(
                    "etcd3 is not installed; run `pip install -r requirements.txt` "
                    f"(import error: {exc})"
                )
            host, port = self._endpoints[0]
            kwargs = {"host": host, "port": port, "timeout": self._timeout}
            if self._user is not None:
                kwargs["user"] = self._user
                kwargs["password"] = self._password
            self._client = etcd3.client(**kwargs)
        return self._client

    def close(self) -> None:
        client = self._client
        if client is not None and hasattr(client, "close"):
            try:
                client.close()
            except Exception:
                pass
        self._client = None

    # ---- 读取 ----
    def _range(
        self,
        start: bytes,
        end: Optional[bytes],
        revision: Optional[int] = None,
        *,
        keys_only: bool = False,
        limit: int = 0,
    ):
        client = self.client
        self.rpc_count += 1
        try:
            if hasattr(client, "kvstub") and hasattr(client, "_build_get_range_request"):
                req = client._build_get_range_request(
                    key=start,
                    range_end=end,
                    keys_only=keys_only,
                    limit=(int(limit) if limit else None),
                    sort_order="ascend",
                    sort_target="key",
                )
                if revision is not None:
                    req.revision = int(revision)
                return client.kvstub.Range(
                    req,
                    getattr(client, "timeout", self._timeout),
                    credentials=getattr(client, "call_credentials", None),
                    metadata=getattr(client, "metadata", None),
                )
            # 其它兼容客户端（如更新 fork）可能已支持 get_range_response
            kwargs = {}
            if revision is not None:
                kwargs["revision"] = int(revision)
            if keys_only:
                kwargs["keys_only"] = True
            if limit:
                kwargs["limit"] = int(limit)
            kwargs.setdefault("sort_order", "ascend")
            return client.get_range_response(start, end, **kwargs)
        except Exception as exc:
            raise EtcdError(str(exc)) from exc

    @staticmethod
    def _kv_to_entry(kv) -> Tuple[str, bytes, KeyMeta]:
        key = kv.key.decode("utf-8", "replace") if isinstance(kv.key, bytes) else str(kv.key)
        value = kv.value if isinstance(kv.value, bytes) else bytes(kv.value or b"")
        meta = KeyMeta(
            key=key,
            mod_revision=int(getattr(kv, "mod_revision", 0) or 0),
            create_revision=int(getattr(kv, "create_revision", 0) or 0),
            version=int(getattr(kv, "version", 0) or 0),
            lease_id=int(getattr(kv, "lease", 0) or 0),
        )
        return key, value, meta

    def get(self, key: str, revision: Optional[int] = None) -> Tuple[Optional[bytes], Optional[KeyMeta]]:
        key_b = to_bytes(key)
        resp = self._range(key_b, key_b + b"\x00", revision)
        kvs = list(getattr(resp, "kvs", []) or [])
        kvs.sort(key=lambda kv: getattr(kv, "key", b""))
        if not kvs:
            return None, None
        _k, value, meta = self._kv_to_entry(kvs[0])
        return value, meta

    def get_prefix(self, prefix: str, revision: Optional[int] = None) -> List[Tuple[str, bytes, KeyMeta]]:
        if prefix == "":
            # etcd 全键空间：[\x00, \x00) 表示从 \x00 到无穷
            resp = self._range(b"\x00", b"\x00", revision)
        else:
            prefix_b = to_bytes(prefix)
            resp = self._range(prefix_b, prefix_end(prefix_b), revision)
        items = [self._kv_to_entry(kv) for kv in list(getattr(resp, "kvs", []) or [])]
        items.sort(key=lambda item: item[0].encode("utf-8"))
        return items

    def iter_prefix_keys(self, prefix: str, revision: Optional[int] = None, page_limit: int = 128) -> List[str]:
        """按分页只读键名，避免单个 Range 响应超过 etcd 4 MiB 限制。"""
        page_limit = max(1, int(page_limit))
        if prefix == "":
            cursor: bytes = b"\x00"
            end: Optional[bytes] = b"\x00"
        else:
            prefix_b = to_bytes(prefix)
            cursor = prefix_b
            end = prefix_end(prefix_b)
        keys: List[str] = []
        seen = set()
        while True:
            resp = self._range(cursor, end, revision, keys_only=True, limit=page_limit)
            kvs = list(getattr(resp, "kvs", []) or [])
            if not kvs:
                break
            last_key = None
            for kv in kvs:
                raw_key = getattr(kv, "key", b"")
                key = raw_key.decode("utf-8", "replace") if isinstance(raw_key, bytes) else str(raw_key)
                if key not in seen:
                    seen.add(key)
                    keys.append(key)
                last_key = raw_key if isinstance(raw_key, bytes) else key.encode("utf-8")
            more = bool(getattr(resp, "more", False))
            if not more and len(kvs) < page_limit:
                break
            if last_key is None or last_key + b"\x00" == cursor:
                break
            cursor = last_key + b"\x00"
            if end is not None and end != b"\x00" and cursor >= end:
                break
        return keys

    def current_revision(self, anchor: str = "/opensn/control/v1/mode") -> int:
        anchor_b = to_bytes(anchor)
        resp = self._range(anchor_b, anchor_b + b"\x00", None)
        header = getattr(resp, "header", None)
        if header is None:
            raise EtcdError("response has no header; cannot obtain cluster revision")
        return int(getattr(header, "revision", 0) or 0)

    # ---- 事务 ----
    def _build_compare(self, item: Compare, txns):
        target = item.target
        if item.field == "version":
            return txns.version(item.key) == int(target)
        if item.field == "create_revision":
            return txns.create(item.key) == int(target)
        if item.field == "mod_revision":
            return txns.mod(item.key) == int(target)
        if item.field == "value":
            return txns.value(item.key) == (target if isinstance(target, bytes) else str(target))
        if item.field == "lease":
            try:
                import etcd3.etcdrpc as etcdrpc  # type: ignore
                from etcd3.transactions import BaseCompare  # type: ignore

                class _LeaseCompare(BaseCompare):
                    def build_compare(self, compare):
                        compare.target = etcdrpc.Compare.LEASE
                        compare.lease = int(self.value)

                return _LeaseCompare(item.key) == int(target)
            except Exception as exc:
                raise Unsupported(f"etcd3 client has no lease compare support: {exc}") from exc
        raise Unsupported(f"unsupported compare field {item.field}")

    def txn(
        self,
        compares: Sequence[Compare],
        success: Sequence[Union[Put, Delete]],
        failure: Sequence[Union[Put, Delete]] = (),
    ) -> TxnResult:
        client = self.client
        txns = client.transactions
        self.rpc_count += 1
        try:
            compares_built = [self._build_compare(item, txns) for item in compares]
            success_ops = []
            for op in success:
                if isinstance(op, Put):
                    success_ops.append(txns.put(op.key, op.value, lease=(op.lease_id or None)))
                elif isinstance(op, Delete):
                    success_ops.append(txns.delete(op.key))
                else:
                    raise ValueError(f"unknown txn op {op!r}")
            failure_ops = []
            for op in failure:
                if isinstance(op, Put):
                    failure_ops.append(txns.put(op.key, op.value, lease=(op.lease_id or None)))
                elif isinstance(op, Delete):
                    failure_ops.append(txns.delete(op.key))
            resp = client.transaction(compare=compares_built, success=success_ops, failure=failure_ops)
            if isinstance(resp, tuple):
                succeeded = bool(resp[0])
                responses = tuple(resp[1] or ())
            else:
                succeeded = bool(getattr(resp, "succeeded", False))
                responses = tuple(getattr(resp, "responses", ()) or ())
            revision = 0
            # 优先尝试响应内的 header；python-etcd3 0.12 丢弃了顶层 header
            for item in responses:
                for attr in ("header",):
                    header = getattr(item, attr, None)
                    if header is not None:
                        revision = int(getattr(header, "revision", 0) or revision)
                for sub in ("response_put", "response_delete_range", "response_txn"):
                    inner = getattr(item, sub, None)
                    header = getattr(inner, "header", None) if inner is not None else None
                    if header is not None:
                        revision = int(getattr(header, "revision", 0) or revision)
            if succeeded and not revision:
                # 回读一个本事务写入的键的 mod_revision 以确认提交版本。
                hint_key = None
                for op in success:
                    if isinstance(op, Put):
                        hint_key = op.key
                        break
                if hint_key is not None:
                    _value, meta = self.get(hint_key)
                    revision = int(meta.mod_revision) if meta is not None else 0
                else:
                    revision = self.current_revision()
            return TxnResult(succeeded=succeeded, revision=revision, responses=responses)
        except (EtcdError, Unsupported):
            raise
        except Exception as exc:
            raise EtcdError(str(exc)) from exc

    # ---- Lease ----
    def lease_grant(self, ttl: int) -> int:
        client = self.client
        self.rpc_count += 1
        try:
            lease = client.lease(int(ttl))
            return int(getattr(lease, "id", lease))
        except Exception as exc:
            raise EtcdError(str(exc)) from exc

    def lease_keepalive(self, lease_id: int) -> Optional[int]:
        client = self.client
        self.rpc_count += 1
        try:
            responses = list(client.refresh_lease(int(lease_id)))
            if not responses:
                return None
            return int(getattr(responses[0], "TTL", 0) or 0)
        except Exception as exc:
            raise EtcdError(str(exc)) from exc

    def lease_revoke(self, lease_id: int) -> None:
        client = self.client
        self.rpc_count += 1
        try:
            client.revoke_lease(int(lease_id))
        except Exception as exc:
            raise EtcdError(str(exc)) from exc


# 兼容常用命名
EtcdStore = PythonEtcdStore
