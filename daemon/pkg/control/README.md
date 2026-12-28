# OpenSN Go 控制协议库（最小共享核心）

本包只依赖 Go 标准库，提取自声明式 SDK 方案，供 daemon HTTP handler、管理任务与
未来 Go 控制器复用，不反向依赖 `NodeDaemon/model`、Docker、Netlink 或 Gin。

- `keys.go`：`/opensn/control/v1` 控制键构造与路径段校验
- `guard.go`：跨语言一致的 Compare/Op 事务原语、`GuardCompares`、`ManualGuard`、
  `GuardedCommit`、`BuildManualWrite`、`BuildAcquire`、`BuildTakeover`、
  `BuildHandoff` 与 `ClassifyMode`
- `contract.go`：场景/绑定/轨迹校验与物理计划生成（与 Python `plan_trace` 使用
  同一批样例与 12 个错误码，不依赖 ephem）
- `control_test.go`：键/守卫/合同样例与反例测试

```bash
go test ./pkg/control -v
```

注意：本包提供纯逻辑的受控事务构造。实际 daemon 的 HTTP handler 仍需把最终写
操作改为调用本包生成的 Compare/Op 并直连 etcd v3 客户端；在改造完成前，旧 HTTP
写入口不受控制面 `mode/owner` 保护（见 docs/sdk-doc/Declarative-SDK-zh.md 边界）。
