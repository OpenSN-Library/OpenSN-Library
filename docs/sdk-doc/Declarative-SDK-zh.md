# OpenSN 声明式 SDK（v0.2）实现与评审修复说明

**结论先报**：在**隔离临时 etcd 3.5.9** 上，Python 与 Go 控制器的首次获取、原子提交、
丢失回复后回执恢复、租约自然过期、接替续播、显式交还，以及 HTTP handler 层的
托管期拒绝/延迟旧请求 ABA 拒绝已通过自动化验证。**尚不能标记共享生产实验环境
接管验收完成**：完整 daemon 二进制 + 真实容器/网络命名空间 + 页面 UI 联测尚未执行，
daemon 执行回执/资源队列与 etcd 凭据隔离仍是残余集成项（见文末）。

## 1. 评审 P0 修复结果

### P0-1 操作身份与内容摘要分离
- 修改：`TopoConfigurators/opensn/declarative/{workspace,control}.py`
- `Plan.intent` 只做内容摘要；默认 `op_id/plan.id` 由操作身份生成：普通操作结合
  run、持久前序进度（head mod_revision/commit_seq）与草稿代次；轨迹操作结合 run、
  input_version、binding_version、帧 seq 与 event_id；检查点结合 checkpoint_index。
  同一操作重复预览/冻结重发保持原 ID，连续 start/stop/start 产生三个不同 ID。
- 成功、回执确认、幂等重试统一走 `_confirm_success/_confirm_from_receipt`；命中历史
  回执先检查当前 head 的 `last_op_id/commit_seq`，被后续提交取代时返回
  `superseded=True` 且不覆盖当前 Base；同 ID 不同意图返回 `IdReuse`。
- 未决操作冻结，只允许 resolve 或原样重发同一事务；未知期间禁止 stage/handoff/discard/checkpoint。
- 回归测试：`test_review_p0.py::P01OperationIdentityTests`
  （`test_start_stop_start_get_distinct_operation_ids` 等）。

### P0-2 预览只读与暂存可撤销
- 修改：`declarative/{contract,workspace,control}.py`
- `TraceValidator.preview()` 基于已确认状态计算 delta（仅受影响链路行/位置/事件），
  不推进 `tables/positions/previous_time/expected_seq/seen_events`；确认后才 commit。
- `Controller.plan()` 不再消费候选事件元数据；连续两次 `plan()` 返回等价计划且保留
  `fault-1`。`discard()` 清除候选与草稿并可重新暂存第 1 帧。
- `Plan` 为不可变 dataclass，`meta` 深度冻结为 MappingProxyType/不可变容器并带
  `integrity` 摘要；`meta.seq` 篡改被 TypeError 拒绝，`dataclasses.replace` 伪造的
  计划被完整性校验拒绝（head 不会变成 50）。未决事件期间暂存下一帧返回 Conflict。
- 回归测试：`test_review_p0.py::P02PreviewStagingTests`。

### P0-3 已提交进度恢复
- 修改：`declarative/{contract,control,replay}.py`
- head 事务内持久化 `validator_state`（逻辑表、位置、时间、序号、已见事件、scenario/
  binding/generation 标识）。`takeover -> sync` 后声明合同会校验绑定版本/代次并恢复
  校验器，不再重写初始拓扑；旧控制器写/交还都被 `Locked` 拒绝。
- 持久进度 3 时重新传入第 1 帧返回 `SequenceGap`；`ReplayRunner` 跳过已提交帧，
  仅续播剩余帧（仅传尾部帧时依靠持久状态直接续播第 4 帧）。
- `resolve()` 统一更新本地进度/校验器；第 3 帧丢失回复 `resolve()` 后立即
  `checkpoint()`，head 保持 seq=3、event=fault-1，不倒退到 2。
- 无业务变化的空状态帧仍可只在内存推进，但不越过未确认事件；真实中断耗时未由计划
  时间差冒充，仅记录为待真实容器观测项。
- 回归测试：`test_review_p0.py::P03RecoveryTests`。

### P0-4 写入权限闭合
- **Python 兼容接口**：`opensn/{transport,write,kv,client,provisioning}.py`、
  `schema/entities.py`、`resources/`。
  - 旧 `OpenSN` 批量/步骤/部署/重置/KV/位置等最终写事务校验控制面：
    `mode=managed:*`、异常 owner 或版本变化全部拒绝（`Locked`），manual 写入
    事务携带模式值/版本与 owner 不存在比较。无控制面键的旧测试替身保留兼容。
  - 通用 KV 仅允许应用前缀（默认 `/my_state`，`kv_prefixes/extra_prefixes` 可配），
    平台键/控制键/保留路径及覆盖它们的前缀删除一律关闭；`cas_update/put_if_absent`
    同样受控。
  - 独立 `Workspace.commit()` 强制要求 `mode=manual`、模式版本与 owner 守卫。
  - 实例布尔字段与文档 `inst.start()` 冲突通过可调用布尔值兼容层解决：
    `inst.start()` 可调用、`bool(inst.start)`/比较仍可用、etcd JSON 字段仍为 `start`。
  - 显式指定容量 0 节点创建失败；竞争最后一个名额原子事务最多成功一个；
    A 客户端 batch 内调用 B 写入不会落入 A 的批次。
- **Go 公共库**：`daemon/pkg/control/` 新增 `store.go`、`memory_store.go`、
  `etcdstore.go`、`controller.go` 与测试；`BuildAcquire/BuildTakeover` 接收非零
  LeaseID 并拒绝 0；`EtcdStore` 显式注入 `*clientv3.Client` 与 context，实现真实
  Get/Range/Txn/LeaseGrant/KeepAliveOnce/Revoke 与超时/冲突/交还逻辑。
- **HTTP/daemon**：`daemon/pkg/handler/control_guard.go`、`database_handler.go`、
  `daemon/pkg/module/master_node_module.go`、`pkg/synchronizer/{emulation_config,
  instance,link,webshell}.go`、`utils/etcd.go`。
  - 全局写中间件要求 mode=manual、owner 不存在，支持请求携带
    `X-OpenSN-Mode-Revision`/query/body `mode_revision` 与服务端模式版本比较；
    新增 `GET /api/control/status`、`POST /api/control/init`。
  - 数据库原始更新/删除使用受控事务并关闭平台/控制键；前缀删除校验应用前缀与数据版本；
    读配置不再自动回写默认值；synchronizer 写函数增加 manual 模式检查。
- 回归测试：`test_review_p04.py`、`daemon/pkg/control/controller_test.go`、
  `daemon/pkg/handler/control_http_test.go`（真实 HTTP + 临时 etcd）。

## 2. P1 工单结果

| 工单 | 实现与验证 |
| --- | --- |
| 生命周期 | `declare_lifecycle` 协调全局 `running`、所有实例 `start`、所有链路 `enable`；测试断言三层远端/本地值。停止按依赖逆序的实际容器执行顺序未做容器联测。 |
| 执行回执 | 回执持久化 `affected_nodes`（从业务键/位置映射推导）与 `generation`；`wait_applied` 默认等待全部受影响节点、拒绝错代次/错误操作/失败回执；`strict_acks` 与 `ReplayRunner(wait_acks=True)` 在无消费端时业务写前抛 `Unsupported`。 |
| 兼容接口 | 显式容量 0 拒绝、最后名额竞争最多一个成功、A batch/B 写入隔离、`inst.start()` 与 JSON `start` 兼容，均有测试。 |
| 快照同步 | `iter_prefix_keys` 分页 keys-only 后在固定 revision 逐键读取值，head 也在同一 revision 读取；压缩丢弃半成品重试；Memory 5×1 MiB、分页间修改/删除/重建、head 一致性及真实 etcd 5×1 MiB 均通过。 |
| 大规模提交 | 默认预算 120：60 位置键通过、61 个在发送前 `TooLarge`；`allow_shards=True` 时按持久分片清单/每片回执/完成标记提交，66 位置帧 2 片完成，丢末片回复 resolve 幂等，新控制器从 manifest 接替恢复剩余分片；非位置链路写保持同片原子，严格事件/检查点不允许拆分。 |
| 增量规划 | Python/Go `TraceValidator` 改为预览 delta + 索引物理键，仅复制/比较受影响行；基准见 `evidence/benchmark.json`，固定 1% 变化访问行数随变化数增长而非总链路数增长。 |
| 跨语言合同 | 统一 int64 范围（`offset_ns=2^63 -> TimeOrder`）、`event=false -> InvalidField`、物理键冲突 `FieldConflict`；Python/Go 共享同一 fixture 与 12 反例及新增边界测试。 |
| Python 发行 | `setup.cfg` 显式包发现（`opensn/declarative/resources/schema/tests/tools` + fixture package data），依赖 `etcd3==0.12.0`、`protobuf>=3.12,<4`；wheel 构建含完整 `opensn/`，在源码目录外 `python3 -I` 仅从 wheel 路径导入并跑合同校验成功。 |

## 3. 复现命令与原始日志

```bash
# 在包含 opensn/ 的 TopoConfigurators 目录执行
PYTHONPATH=. python3 -m unittest discover -s opensn/tests -t . -v
python3 opensn/tools/check_trace_sdk.py opensn/tests/fixtures/contract_v1
PATH=<etcd-3.5.9-dir>:$PATH python3 opensn/tools/check_etcd_sdk.py
python3 opensn/tools/benchmark_planner.py

# 在 daemon/ 目录执行（Go 1.25；网络受限时可用 GOPROXY=https://goproxy.cn,direct）
go test -count=1 ./pkg/control -v
go vet ./pkg/control
OPENSN_ETCD_TEST_ENDPOINT=http://127.0.0.1:<port> go test -count=1 ./pkg/control -run TestEtcdStoreControllerIntegration -v
OPENSN_ETCD_TEST_ENDPOINT=http://127.0.0.1:<port> go test -vet=off -count=1 ./pkg/handler -run TestHTTPManualWriteGuardAndDelayedStaleRequest -v
```

原始日志：
- `docs/sdk-doc/evidence/python-unittest.log`
- `docs/sdk-doc/evidence/check-trace-sdk.log`
- `docs/sdk-doc/evidence/check-etcd-sdk.log`（32 项 PASS）
- `docs/sdk-doc/evidence/go-control.log`
- `docs/sdk-doc/evidence/go-integration.log`（真实 etcd Go 控制器 + 真实 HTTP handler）
- `docs/sdk-doc/evidence/benchmark.json`
- `OpenSN-contract-kit/evidence/{trace.log,etcd.log}`（合同包原始参考脚本 5 帧 + 18 项）

### 验证层次

| 层次 | 状态 |
| --- | --- |
| 内存替身 | 通过：本地零 RPC、事务/租约/故障注入、分片、HTTP 之外的控制面 |
| 真实 etcd 3.5.9 | 通过：Python 32 项、Go controller 集成、HTTP handler 真实 etcd 事务 |
| 真实 HTTP | 通过（handler + httptest.NewServer + 真实 etcd）：托管拒写、保留键拒绝、交还后旧模式版本延迟请求拒绝、重新读取版本成功、应用前缀删除 |
| 真实容器/网络命名空间 | 未执行：需要可运行 Docker/Netlink 的完整 daemon/容器环境 |

## 4. 旧客户端隔离、在途恢复与交还

- **旧客户端**：能执行受控事务的客户端才可写；旧 SDK 在控制面存在时会受守卫，直接
  持有 etcd 写凭据的旧工具必须在部署侧用 etcd RBAC 限制到应用前缀或只读；本仓库未
  自动修改 etcd 认证配置。
- **在途操作恢复**：超时/丢回复保持 `UNKNOWN` 与冻结计划/分片状态；同 op_id 同意图
  查询回执或重发同一事务，新控制器通过 sync 读取持久 head/validator_state 或 shard
  manifest 续播；不同意图复用 ID 返回 `IdReuse`。
- **交还**：正常结束显式 `handoff()` 比较模式版本、owner 任期/会话、head 且无未决
  操作；异常失联不会自动开放页面，租约过期后保持 managed 等待 takeover 或显式恢复。

## 5. 残余风险与下一步

1. **完整 daemon 进程/真实容器**：本次验证到 HTTP handler + 真实 etcd 层；未启动完整
   master/daemon 容器拓扑，也未验证接口身份、流量中断与协议通知。
2. **UI 页面**：已提供 `/api/control/status` 与写请求模式版本头/字段支持；未重新构建
   前端资源展示控制状态面板。
3. **daemon 执行确认**：执行队列、资源有序/逆向依赖执行、节点执行回执与重连校准尚未
   在 daemon 侧实现；Python 侧严格模式对无消费端返回 `Unsupported`。
4. **部分旧写入口**：Go synchronizer 的 STM 写入已加 manual 模式前置检查，但未全部改写为
   带模式版本比较的受控事务；节点重注册/后台服务与 etcd 凭据隔离需部署侧联测。
5. **大规模分片/性能**：66 位置帧与分片清单恢复已验证；跨主机统一生效、批量分片性能
   与 4096 链路全提交的 head 体积/性能仍需压测。


## 6. Standard 控制器适配新版 SDK

- 新增 `TopoConfigurators/Standard/session.py`：`StandardSession` 使用新版
  `Controller + Workspace` 持有 `managed:<run>` 租约并维护本地 Base/Draft/View；
  首次无控制模式时显式初始化 `manual`，正常退出显式 `handoff()`。
- `Standard/main.py`：`main()` 默认运行 `StandardSession`；位置、链路参数、
  地址更新、容器配置、建链/删链统一进入草稿并按步骤 `plan/commit` 受控提交；
  `setup` 结束显式 `flush`；停止/换星/配置写入按同一事务计划提交。传入旧
  `OpenSN` 或已配置 `Controller` 时保持兼容入口。
- 回归测试：`tests/test_standard_declarative.py` 覆盖首次初始化 manual→managed、
  setup 地址分配与配置下发、step 位置/参数写入、换星链路重建与地址复用、
  双控制器互斥与 handoff 交还；旧 Standard 冒烟/修复测试保持通过。
