package control

import (
	"context"
	"errors"
)

var (
	ErrLocked   = errors.New("opensn: locked")
	ErrConflict = errors.New("opensn: conflict")
	ErrIdReuse  = errors.New("opensn: id reuse")
	ErrTimeout  = errors.New("opensn: timeout")
	ErrSource   = errors.New("opensn: store error")
)

type KV struct {
	Key            string
	Value          []byte
	ModRevision    int64
	CreateRevision int64
	Version        int64
	Lease          int64
}

type TxnResult struct {
	Succeeded bool
	Revision  int64
}

// Store is the explicit etcd v3 storage interface injected into the controller.
// All calls take a caller context; no daemon global variables are used.
type Store interface {
	Get(ctx context.Context, key string, revision int64) (KV, bool, error)
	GetPrefix(ctx context.Context, prefix string, revision int64) ([]KV, error)
	CurrentRevision(ctx context.Context) (int64, error)
	Txn(ctx context.Context, compares []Compare, success []Op) (TxnResult, error)
	LeaseGrant(ctx context.Context, ttl int64) (int64, error)
	LeaseKeepAliveOnce(ctx context.Context, leaseID int64) (int64, error)
	LeaseRevoke(ctx context.Context, leaseID int64) error
}
