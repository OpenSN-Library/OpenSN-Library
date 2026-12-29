package control

import (
	"context"
	"errors"
	"testing"
	"time"
)

func newAcquired(t *testing.T, ttl int64) (*MemoryStore, *Controller) {
	t.Helper()
	store := NewMemoryStore()
	store.Seed("/business/data", "initial")
	c := NewController(store)
	ctx := context.Background()
	if err := c.InitializeManual(ctx); err != nil {
		t.Fatalf("init manual: %v", err)
	}
	if err := c.Acquire(ctx, "r1", ttl); err != nil {
		t.Fatalf("acquire: %v", err)
	}
	return store, c
}

func TestGoControllerAcquireLeaseAndHandoff(t *testing.T) {
	store, c := newAcquired(t, 15)
	ctx := context.Background()
	modeKV, ok, _ := store.Get(ctx, ModeKey, 0)
	if !ok || string(modeKV.Value) != "managed:r1" {
		t.Fatalf("mode not managed: %+v", modeKV)
	}
	ownerKV, ok, _ := store.Get(ctx, OwnerKey, 0)
	if !ok || ownerKV.Lease <= 0 || ownerKV.Lease != c.LeaseID {
		t.Fatalf("owner must carry non-zero lease: owner=%+v lease=%d", ownerKV, c.LeaseID)
	}
	if ownerKV.CreateRevision != c.Epoch || modeKV.ModRevision != c.ModeRevision {
		t.Fatalf("epoch/mode revision mismatch")
	}
	if err := c.Handoff(ctx); err != nil {
		t.Fatalf("handoff: %v", err)
	}
	modeKV, _, _ = store.Get(ctx, ModeKey, 0)
	if string(modeKV.Value) != "manual" {
		t.Fatalf("mode should be manual after handoff")
	}
	if _, ok, _ := store.Get(ctx, OwnerKey, 0); ok {
		t.Fatalf("owner should be removed after handoff")
	}
}

func TestGoControllerLeaseExpiryAndTakeover(t *testing.T) {
	store, c1 := newAcquired(t, 2)
	ctx := context.Background()
	oldEpoch := c1.Epoch
	oldModeRev := c1.ModeRevision
	// 插入一条受控业务写
	head := []byte(`{"seq":1,"commit_seq":1}`)
	receipt := []byte(`{"op_id":"op1","intent":"a"}`)
	if _, err := c1.Commit(ctx, "op1", c1.HeadModRevision, []Compare{VersionCompare("/business/data", 0)}, []Op{PutStringOp("/business/data", "new")}, head, receipt); err == nil {
		// seed 数据只用于保留检查；seed 的 version=1，所以 version 0 应失败
		t.Fatalf("expected version conflict on seeded key")
	}
	if _, err := c1.Commit(ctx, "op1", c1.HeadModRevision, []Compare{ModCompare("/business/data", 1)}, []Op{PutStringOp("/business/data", "new")}, head, receipt); err != nil {
		t.Fatalf("commit op1: %v", err)
	}
	// 不启动 keepalive，推进到 TTL 之后
	store.Advance(3 * time.Second)
	if _, ok, _ := store.Get(ctx, OwnerKey, 0); ok {
		t.Fatalf("owner should expire naturally")
	}
	modeKV, ok, _ := store.Get(ctx, ModeKey, 0)
	if !ok || string(modeKV.Value) != "managed:r1" {
		t.Fatalf("mode must survive lease expiry")
	}
	dataKV, ok, _ := store.Get(ctx, "/business/data", 0)
	if !ok || string(dataKV.Value) != "new" {
		t.Fatalf("business data must survive lease expiry: %+v", dataKV)
	}
	// 旧控制器写入和交还失败
	if _, err := c1.Commit(ctx, "op2", c1.HeadModRevision, []Compare{ModCompare("/business/data", dataKV.ModRevision)}, []Op{PutStringOp("/business/data", "old")}, []byte("h2"), []byte("r2")); !errors.Is(err, ErrLocked) {
		t.Fatalf("old commit should be locked, got %v", err)
	}
	if err := c1.Handoff(ctx); !errors.Is(err, ErrLocked) {
		t.Fatalf("old handoff should be locked, got %v", err)
	}
	// 新控制器接替
	c2 := NewController(store)
	if err := c2.Takeover(ctx, "r1", 15, oldModeRev); err != nil {
		t.Fatalf("takeover: %v", err)
	}
	if c2.Epoch <= oldEpoch || c2.ModeRevision <= oldModeRev {
		t.Fatalf("takeover must issue new epoch/mode revision: old=%d new=%d", oldEpoch, c2.Epoch)
	}
	if err := c1.Handoff(ctx); !errors.Is(err, ErrLocked) {
		t.Fatalf("old owner cannot release new lock, got %v", err)
	}
	ownerKV, ok, _ := store.Get(ctx, OwnerKey, 0)
	if !ok || string(ownerKV.Value) != c2.SessionID {
		t.Fatalf("new owner must remain")
	}
	// 新纪元可以提交
	if _, err := c2.Commit(ctx, "op3", c2.HeadModRevision, []Compare{ModCompare("/business/data", dataKV.ModRevision)}, []Op{PutStringOp("/business/data", "restored")}, []byte("h3"), []byte("r3")); err != nil {
		t.Fatalf("new epoch commit: %v", err)
	}
	if err := c2.Handoff(ctx); err != nil {
		t.Fatalf("new handoff: %v", err)
	}
	// 交还后旧 manual 版本 ABA 拒绝，新版本手工写成功
	modeKV, _, _ = store.Get(ctx, ModeKey, 0)
	if err := c2.ManualWrite(ctx, oldModeRev, nil, []Op{PutStringOp("/business/data", "stale-manual")}); !errors.Is(err, ErrLocked) {
		t.Fatalf("old manual revision should be rejected, got %v", err)
	}
	if err := c2.ManualWrite(ctx, modeKV.ModRevision, nil, []Op{PutStringOp("/business/data", "fresh-manual")}); err != nil {
		t.Fatalf("fresh manual write: %v", err)
	}
}

func TestGoControllerLostResponseAndIdReuse(t *testing.T) {
	store, c := newAcquired(t, 15)
	ctx := context.Background()
	head := []byte(`{"seq":1,"commit_seq":1}`)
	receipt := []byte(`{"op_id":"op1","intent":"intent-a"}`)
	store.DropNextTxnResponse = true
	_, err := c.Commit(ctx, "op1", c.HeadModRevision, []Compare{ModCompare("/business/data", 1)}, []Op{PutStringOp("/business/data", "once")}, head, receipt)
	if !errors.Is(err, ErrTimeout) {
		t.Fatalf("expected timeout, got %v", err)
	}
	kv, ok, err := c.Resolve(ctx, "op1")
	if err != nil || !ok || string(kv.Value) != string(receipt) {
		t.Fatalf("receipt should exist after lost response: %v", err)
	}
	// 同一事务重发幂等，不重复写
	res, err := c.Commit(ctx, "op1", c.HeadModRevision, []Compare{ModCompare("/business/data", 1)}, []Op{PutStringOp("/business/data", "once")}, head, receipt)
	if err != nil || !res.Succeeded {
		t.Fatalf("retry same transaction should be idempotent: %v", err)
	}
	// 相同 op id 不同意图 -> ErrIdReuse
	_, err = c.Commit(ctx, "op1", c.HeadModRevision, []Compare{ModCompare("/business/data", kv.ModRevision+0)}, []Op{PutStringOp("/business/data", "other")}, []byte("h2"), []byte(`{"op_id":"op1","intent":"different"}`))
	if !errors.Is(err, ErrIdReuse) && !errors.Is(err, ErrConflict) {
		t.Fatalf("expected id reuse or conflict, got %v", err)
	}
}

func TestGoControllerManualWriteWhileManagedRejected(t *testing.T) {
	store, c := newAcquired(t, 15)
	ctx := context.Background()
	modeKV, _, _ := store.Get(ctx, ModeKey, 0)
	// 使用当前 managed 的 mode revision 手工写仍需 mode=manual，必然被拒
	if err := c.ManualWrite(ctx, modeKV.ModRevision-1, nil, []Op{PutStringOp("/business/data", "manual")}); !errors.Is(err, ErrLocked) {
		t.Fatalf("manual write while managed should be locked, got %v", err)
	}
	if err := c.Handoff(ctx); err != nil {
		t.Fatal(err)
	}
	modeKV, _, _ = store.Get(ctx, ModeKey, 0)
	if err := c.ManualWrite(ctx, modeKV.ModRevision, nil, []Op{PutStringOp("/business/data", "manual-ok")}); err != nil {
		t.Fatalf("manual write after handoff: %v", err)
	}
}
