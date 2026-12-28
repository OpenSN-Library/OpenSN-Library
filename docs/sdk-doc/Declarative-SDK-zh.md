# OpenSN 声明式 SDK（v0.2）实现说明

本实现基于 `refactor/design-new-sdk` 分支（从 `main` 签出），以现有手动版
`TopoConfigurators/opensn` SDK 为兼容基线，新增声明式核心与实验控制器能力。
核心仍只依赖 etcd v3 客户端，不调用 daemon HTTP、Docker 或 Netlink。

## 1. 现有接口与写入口盘点（工单 A）

| 模块/接口 | 是否访问网络 | 持久键 | 写者 | 复用测试 |
| --- | --- | --- | --- | --- |
| `OpenSN` / `nodes/instances/links/positions` | 读本地镜像；写时批量事务 | `/nodes`、`/node_N/{instances,links,link_parameter}`、`/position`、`/emulation_config` 等 | 手动版 SDK / daemon | `opensn/tests/test_*.py` |
| `WriteBatch` / `KV` | 写事务（可兼容模式逐条） | 任意自定义前缀 | 手动版 SDK | `test_write.py`、`test_editing.py` |
| daemon HTTP handlers | 写 etcd | 旧业务键空间 | daemon / 页面 | `TopoConfigurators/tests` |
| **新增** `declarative.workspace` | **0 次**（构造/读取 View/声明/plan/discard） | 本地 Base/Draft/View/Plan | 控制器本地草稿 | `test_declarative.py::WorkspaceTests` |
| **新增** `declarative.control` | 是（acquire/sync/commit/handoff/resolve） | `/opensn/control/v1/{mode,owner}`、`runs/<run>/head`、`runs/<run>/receipts/<op_id>` | 单写者控制器 / 页面受控手工写 | `test_declarative.py::ControlTests` |
| **新增** `declarative.replay` | 仅显式 commit | 轨迹帧映射到业务键 | 实验控制器 | `test_declarative.py::ReplayTests` |

## 2. 模块与语义

- `declarative/contract.py`：场景/绑定/轨迹校验与物理计划参考实现。兼容
  `OpenSN-contract-kit/cases` 的 5 帧期望输出与 12 个反例错误码，错误类型
  `ContractError`，`str(err) == code`。
- `declarative/workspace.py`：Base（最近同步/确认期望值与键版本，区分
  `revision` 与 `last_write_revision`）、Draft（字段补丁/整值替换/tombstone，
  带草稿代次）、View（只读叠加、不隐式远端查询）、Plan（冻结写集、比较集、依赖、
  操作/字节预算）。
- `declarative/etcdstore.py`：`Store` 协议与 `PythonEtcdStore` 适配器。真实
  环境使用 python-etcd3 的 KVStub/Txn/Lease；读取用带 revision 的 Range 固定
  快照版本；事务成功版本优先从响应获取，否则回读写入键确认。**不把 etcdctl
  子进程作为传输层。**
- `declarative/control.py`：模式 `manual` / `managed:<run>`、owner Lease、
  `acquire/takeover/handoff`、手工写最终事务守卫 `manual_write(...)`、提交
  回执、`resolve`（UNKNOWN 恢复）、`checkpoint`、可选 `wait_applied`。
- `declarative/memory_etcd.py`：测试用内存 etcd v3 桩，支持多键同 revision
  原子事务、按 revision 历史读取、真实 TTL 语义、丢响应/事务前失败注入与 RPC 计数。

### 关键行为

1. **本地零 I/O**：构造、读取本地 View、声明修改、`plan()`、`discard()` 均
   不调用存储；缺失对象不隐式远程查询。空计划提交返回 `no_changes` 且不发任何
   存储请求，不声称仍持锁。
2. **单写者互斥**：提交事务同时比较 `mode` 值/版本、`owner` 的
   create_revision/值、`head` 版本、`receipt[op_id]` 不存在以及所有受影响
   键的 version/mod_revision。页面手工写使用同一套守卫，旧模式版本、接管期间与
   交还后的 ABA 版本全部被拒。
3. **超时/丢响应**：`commit` 返回 `status="unknown"`，保留冻结计划与草稿；
   `resolve(op_id)` 读取持久回执确认。同一 op_id 同意图重放返回原结果，不重复
   写业务键/序号；不同意图返回 `IdReuse`。处置期间禁止 handoff。
4. **冲突不换版本强写**：已有键比较 `mod_revision`，新建比较 `version=0`，
   删除也检查版本。`sync(allow_rebase=True)` 做字段级三方合并；删除-修改、
   整值替换与同字段冲突返回 `RebaseConflict` 并保留草稿意图。
5. **真实 TTL**：owner 键绑定 Lease；Lease 过期只清除 owner，模式保持
   `managed:<run>`、业务数据保留；原任期写/释放失败；接替者通过
   `takeover(run_id)` 比较原模式版本、运行身份与 owner 不存在后签发新任期。
6. **快照一致性**：先取线性一致 Range 顶层 revision R，再按 R 读取所有前缀（含
   空前缀）；分页间发生的修改不会混入视图，历史压缩时放弃半成品重试。
7. **回放**：离线 `OfflineArtifact` 不导入 ephem；`ReplayRunner` 以
   `start_mono + offset_ns/speed` 调度，保留空帧/事件帧语义，关闭/异常不隐式
   提交，正常结束显式 `checkpoint()`/`handoff()`。

## 3. 错误码与兼容矩阵

| 场景 | 异常/结果 |
| --- | --- |
| 合同校验（未知实体/代次/单位/重叠写/事件等） | `ContractError(code)`，code 同 contract-kit |
| 未 sync 读取/计划 | `NotSynced` |
| 有草稿直接 sync | `DirtyWorkspace`（除非 `allow_rebase=True`） |
| 三方合并冲突 | `RebaseConflict.conflicts`（字段级） |
| 计划超预算 | `TooLarge`（发送前失败） |
| 模式/任期/owner/页面版本不匹配 | `Locked`（语义对应 HTTP 423） |
| 数据键版本竞争 | `Conflict`（不覆盖远端，保留草稿） |
| op_id 同意图已提交 | 幂等返回原回执 revision |
| op_id 不同意图 | `IdReuse` |
| 提交结果未知 | `CommitResult.status == "unknown"`；`require_complete_or_no_changes()` |
| 旧 daemon 无执行确认 | `wait_applied` 抛 `Unsupported` |

原有 `OpenSN` / `Instance` / `Link` / `WriteBatch` API 与测试保持兼容；
`TopoConfigurators/Standard/opensn` 由 `sync_sdk.sh` 从 canonical 副本同步。

## 4. 安装、运行与测试

```bash
cd TopoConfigurators
PYTHONPATH=. python3 -m unittest opensn.tests.test_declarative -v
make test                                  # 手动版 + 声明式全部单测
python3 opensn/tools/check_trace_sdk.py    # 合同样例/反例（纯本地）
python3 opensn/tools/check_etcd_sdk.py     # 需 PATH 中有 etcd 3.5.x 与 python-etcd3
```

快速示例：

```python
from opensn import Controller, OfflineArtifact, ReplayRunner

artifact = OfflineArtifact.from_case_dir("cases")
ctl = Controller.connect_etcd(["127.0.0.1:2379"], keepalive=True)
ctl.control.initialize_manual()
ctl.acquire("run-1")
ctl.sync()
result = ReplayRunner(ctl, artifact).run(checkpoint=True, handoff=True)
```

## 5. 迁移与回退

从隔离 etcd 开始：先持久初始化 `mode=manual`，再让新控制器 `acquire` 接管；
旧手动客户端必须能执行 `manual_write` 守卫事务，否则只给只读权限或隔离运行。
回退前停止发送新提交、`resolve` 所有未决 op、`sync` 对账、`commit` 显式检查点、
`handoff()` 交还 manual，再恢复旧手动操作。不要在运行中让旧写者与新控制器并存。

## 6. 尚未实现/未验证部分（明确边界）

- **daemon HTTP 写入口（Go 侧剩余接线）**：已新增纯标准库的 Go 控制库
  `daemon/pkg/control`（控制键、Guard Compare/Txn 构造、合同 Planner 与测试，
  与 Python 使用同一批向量）。但现有 Go daemon handler（含 database handler 原始
  写删除、WebShell、synchronizer 写路径等）尚未全部改为调用该库生成受保护事务；
  生产中需按设计 2.3 节继续接线并隔离旧写入证书。
- **daemon 执行确认/资源队列/逐节点回执**：协议侧 `wait_applied` 默认对旧 daemon
  返回 `Unsupported`；daemon 侧有序执行与缺失事件补读未实现。
- **Rust 回放 SDK**：按设计分工留到 Python/Go 核心稳定后实现，本次未包含。
- **大规模分片与性能实测**：当前单计划超过预算会在发送前 `TooLarge`，跨分片
  恢复清单、真实 6x11 拓扑和跨主机时钟误差测量未纳入本次验证。
- **真实 etcd 集成**：见测试命令；需要本机 etcd 3.5.x 与 python-etcd3。内存桩
  覆盖原子事务、TTL、丢响应与快照一致性；真实环境仍需按部署参数复测 Txn 预算
  与认证配置。

## 7. 本次验证记录

- Python 单元与集成测试：`make test` 共 76 项通过（手动版 40 项 + 声明式 36 项）。
- 合同参考脚本：`OpenSN-contract-kit/check_trace.py` 5 帧与 12 个反例通过，
  SDK 导出的 `plan_trace` 与 `expected.json`/`invalid.json` 一致（fixture 已随测试保存）。
- 独立 etcd 3.5.9：合同包 `check_etcd.py` 18 项 PASS；本 SDK 的
  `opensn/tools/check_etcd_sdk.py` 使用真实 python-etcd3 与临时单节点 etcd 完成
  31 项 PASS（含真实 TTL 等待、丢响应、回执、接管、交还 ABA 与固定版本读取）。
- Go 共享控制库：`daemon/pkg/control` 的键/守卫/合同 Planner 测试在 Go 1.22
  编译运行通过（合同使用同一份 fixture 与 12 个错误码向量）。
