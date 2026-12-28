"""SDK 异常。全部继承 :class:`OpenSNError`。

设计原则：
- 读不到实体 -> NotFound
- 写之前校验失败 -> ValidationError（不会带病写入）
- 版本冲突重试耗尽 -> Conflict
- etcd 连不上/超时/无节点 -> NotReady
- etcd 返回错误 -> EtcdError
- 平台不支持（例如没有 etcd 客户端） -> Unsupported
"""


class OpenSNError(Exception):
    """所有 SDK 异常的基类。"""


class NotFound(OpenSNError):
    def __init__(self, entity: str, key: str = ""):
        self.entity = entity
        self.key = key
        super().__init__(f"{entity} not found" + (f": {key}" if key else ""))


class ValidationError(OpenSNError):
    def __init__(self, field: str, value=None, reason: str = ""):
        self.field = field
        self.value = value
        self.reason = reason
        msg = f"invalid {field}"
        if value is not None:
            msg += f"={value!r}"
        if reason:
            msg += f": {reason}"
        super().__init__(msg)


class Conflict(OpenSNError):
    def __init__(self, key: str, tries: int):
        self.key = key
        self.tries = tries
        super().__init__(f"version conflict on {key} after {tries} tries")


class NotReady(OpenSNError):
    pass


class EtcdError(OpenSNError):
    def __init__(self, message: str, code: int = 0):
        self.code = code
        self.message = message
        super().__init__(f"etcd error code={code}: {message}")


class Unsupported(OpenSNError):
    pass


class ContractError(ValueError):
    """跨语言合同校验错误；str(err) 为稳定的错误码（如 UnknownID）。"""

    def __init__(self, code: str, message: str = "", path=None):
        self.code = code
        self.message = message
        self.path = tuple(path or ())
        super().__init__(code)


class NotSynced(OpenSNError):
    """本地工作区尚未 sync，不能构建计划或读取远端对象。"""


class DirtyWorkspace(OpenSNError):
    """存在未提交草稿时执行 sync；需显式 rebase 或 discard。"""


class RebaseConflict(OpenSNError):
    """三方合并出现字段级冲突，草稿意图保留。"""

    def __init__(self, conflicts):
        self.conflicts = list(conflicts)
        super().__init__("rebase conflict: " + ", ".join(sorted({str(c.get("key", "")) for c in self.conflicts})))


class FieldConflict(OpenSNError):
    def __init__(self, key: str, field: str = "", local=None, remote=None):
        self.key = key
        self.field = field
        self.local = local
        self.remote = remote
        msg = f"field conflict on {key}" + (f".{field}" if field else "")
        super().__init__(msg)


class TooLarge(OpenSNError):
    def __init__(self, planned: int, limit: int, unit: str = "ops"):
        self.planned = planned
        self.limit = limit
        self.unit = unit
        super().__init__(f"transaction too large: {planned} {unit} > {limit}")


class IdReuse(OpenSNError):
    def __init__(self, op_id: str):
        self.op_id = op_id
        super().__init__(f"op_id {op_id!r} was already used for a different intent")


class Locked(OpenSNError):
    """写权限被拒绝或模式/任期校验失败（对应 HTTP 423）。"""

    code = 423

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class CommitFailed(OpenSNError):
    def __init__(self, reason: str, op_id: str = ""):
        self.reason = reason
        self.op_id = op_id
        super().__init__(f"commit failed" + (f" {op_id}" if op_id else "") + f": {reason}")


class UnknownResult(OpenSNError):
    def __init__(self, op_id: str):
        self.op_id = op_id
        super().__init__(f"commit result unknown for op_id {op_id!r}")
