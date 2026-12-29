package control

import (
	"context"
	"errors"
	"os"
	"testing"
	"time"

	clientv3 "go.etcd.io/etcd/client/v3"
)

// Requires an isolated temporary etcd endpoint; skipped unless the caller sets
// OPENSN_ETCD_TEST_ENDPOINT (e.g. http://127.0.0.1:23790).
func TestEtcdStoreControllerIntegration(t *testing.T) {
	endpoint := os.Getenv("OPENSN_ETCD_TEST_ENDPOINT")
	if endpoint == "" {
		t.Skip("set OPENSN_ETCD_TEST_ENDPOINT to run real etcd integration")
	}
	cli, err := clientv3.New(clientv3.Config{Endpoints: []string{endpoint}, DialTimeout: 3 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer cli.Close()
	ctx, cancel := context.WithTimeout(context.Background(), 20*time.Second)
	defer cancel()
	store := NewEtcdStore(cli)
	// clean test prefix in isolated etcd
	if _, err := cli.Delete(ctx, ControlRoot, clientv3.WithPrefix()); err != nil {
		t.Fatal(err)
	}
	if _, err := cli.Put(ctx, "/business/data", "seed"); err != nil {
		t.Fatal(err)
	}
	c := NewController(store)
	if err := c.InitializeManual(ctx); err != nil {
		t.Fatal(err)
	}
	if err := c.Acquire(ctx, "go-r1", 2); err != nil {
		t.Fatal(err)
	}
	ownerKV, ok, err := store.Get(ctx, OwnerKey, 0)
	if err != nil || !ok || ownerKV.Lease <= 0 || ownerKV.Lease != c.LeaseID {
		t.Fatalf("owner must carry real non-zero lease: kv=%+v err=%v", ownerKV, err)
	}
	dataKV, _, _ := store.Get(ctx, "/business/data", 0)
	head := []byte(`{"seq":1,"commit_seq":1}`)
	receipt := []byte(`{"op_id":"go-op1","intent":"go-intent"}`)
	if _, err := c.Commit(ctx, "go-op1", c.HeadModRevision, []Compare{ModCompare("/business/data", dataKV.ModRevision)}, []Op{PutStringOp("/business/data", "go-new")}, head, receipt); err != nil {
		t.Fatalf("commit: %v", err)
	}
	// Do not start keepalive: wait for real TTL expiry.
	deadline := time.Now().Add(10 * time.Second)
	for time.Now().Before(deadline) {
		if _, exists, _ := store.Get(ctx, OwnerKey, 0); !exists {
			break
		}
		time.Sleep(200 * time.Millisecond)
	}
	if _, exists, _ := store.Get(ctx, OwnerKey, 0); exists {
		t.Fatalf("owner lease did not expire")
	}
	modeKV, ok, _ := store.Get(ctx, ModeKey, 0)
	if !ok || string(modeKV.Value) != "managed:go-r1" {
		t.Fatalf("mode must survive lease expiry: %+v", modeKV)
	}
	surv, ok, _ := store.Get(ctx, "/business/data", 0)
	if !ok || string(surv.Value) != "go-new" {
		t.Fatalf("business data must survive lease expiry: %+v", surv)
	}
	if err := c.Handoff(ctx); !errors.Is(err, ErrLocked) {
		t.Fatalf("old controller handoff should fail, got %v", err)
	}
	c2 := NewController(store)
	if err := c2.Takeover(ctx, "go-r1", 15, modeKV.ModRevision); err != nil {
		t.Fatalf("takeover: %v", err)
	}
	if err := c2.Handoff(ctx); err != nil {
		t.Fatalf("new controller handoff: %v", err)
	}
}
