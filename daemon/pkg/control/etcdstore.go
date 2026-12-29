package control

import (
	"context"
	"errors"
	"strings"

	clientv3 "go.etcd.io/etcd/client/v3"
)

// EtcdStore is the real etcd v3 implementation of Store. The client and all
// contexts are explicitly injected by the caller; no daemon globals are used.
type EtcdStore struct {
	Client *clientv3.Client
}

func NewEtcdStore(client *clientv3.Client) *EtcdStore {
	return &EtcdStore{Client: client}
}

func kvFromResponse(resp *clientv3.GetResponse) []KV {
	if resp == nil || len(resp.Kvs) == 0 {
		return nil
	}
	out := make([]KV, 0, len(resp.Kvs))
	for _, kv := range resp.Kvs {
		out = append(out, KV{
			Key: string(kv.Key), Value: append([]byte(nil), kv.Value...),
			ModRevision: kv.ModRevision, CreateRevision: kv.CreateRevision,
			Version: kv.Version, Lease: kv.Lease,
		})
	}
	return out
}

func wrapStoreErr(err error) error {
	if err == nil {
		return nil
	}
	if errors.Is(err, context.DeadlineExceeded) || errors.Is(err, context.Canceled) {
		return errors.Join(ErrTimeout, err)
	}
	text := strings.ToLower(err.Error())
	if strings.Contains(text, "deadline exceeded") || strings.Contains(text, "timeout") {
		return errors.Join(ErrTimeout, err)
	}
	if strings.Contains(text, "compacted") {
		return err
	}
	return errors.Join(ErrSource, err)
}

func (s *EtcdStore) Get(ctx context.Context, key string, revision int64) (KV, bool, error) {
	opts := []clientv3.OpOption{}
	if revision > 0 {
		opts = append(opts, clientv3.WithRev(revision))
	}
	resp, err := s.Client.Get(ctx, key, opts...)
	if err != nil {
		return KV{}, false, wrapStoreErr(err)
	}
	if len(resp.Kvs) == 0 {
		return KV{}, false, nil
	}
	kv := resp.Kvs[0]
	return KV{Key: string(kv.Key), Value: append([]byte(nil), kv.Value...), ModRevision: kv.ModRevision, CreateRevision: kv.CreateRevision, Version: kv.Version, Lease: kv.Lease}, true, nil
}

func (s *EtcdStore) GetPrefix(ctx context.Context, prefix string, revision int64) ([]KV, error) {
	opts := []clientv3.OpOption{clientv3.WithPrefix()}
	if revision > 0 {
		opts = append(opts, clientv3.WithRev(revision))
	}
	resp, err := s.Client.Get(ctx, prefix, opts...)
	if err != nil {
		return nil, wrapStoreErr(err)
	}
	return kvFromResponse(resp), nil
}

func (s *EtcdStore) CurrentRevision(ctx context.Context) (int64, error) {
	resp, err := s.Client.Get(ctx, ModeKey)
	if err != nil {
		return 0, wrapStoreErr(err)
	}
	if resp.Header == nil {
		return 0, ErrSource
	}
	return resp.Header.Revision, nil
}

func toCmp(item Compare) (clientv3.Cmp, error) {
	switch item.Field {
	case CompareVersion:
		return clientv3.Compare(clientv3.Version(item.Key), "=", item.TargetInt), nil
	case CompareCreateRevision:
		return clientv3.Compare(clientv3.CreateRevision(item.Key), "=", item.TargetInt), nil
	case CompareModRevision:
		return clientv3.Compare(clientv3.ModRevision(item.Key), "=", item.TargetInt), nil
	case CompareValue:
		val := item.TargetText
		if len(item.TargetVal) > 0 {
			val = string(item.TargetVal)
		}
		return clientv3.Compare(clientv3.Value(item.Key), "=", val), nil
	default:
		return clientv3.Cmp{}, ErrSource
	}
}

func toOp(op Op) clientv3.Op {
	if op.Delete {
		return clientv3.OpDelete(op.Key)
	}
	if op.LeaseID > 0 {
		return clientv3.OpPut(op.Key, string(op.Value), clientv3.WithLease(clientv3.LeaseID(op.LeaseID)))
	}
	return clientv3.OpPut(op.Key, string(op.Value))
}

func (s *EtcdStore) Txn(ctx context.Context, compares []Compare, success []Op) (TxnResult, error) {
	cmps := make([]clientv3.Cmp, 0, len(compares))
	for _, item := range compares {
		cmp, err := toCmp(item)
		if err != nil {
			return TxnResult{}, err
		}
		cmps = append(cmps, cmp)
	}
	ops := make([]clientv3.Op, 0, len(success))
	for _, op := range success {
		ops = append(ops, toOp(op))
	}
	resp, err := s.Client.Txn(ctx).If(cmps...).Then(ops...).Commit()
	if err != nil {
		return TxnResult{}, wrapStoreErr(err)
	}
	rev := int64(0)
	if resp.Header != nil {
		rev = resp.Header.Revision
	}
	return TxnResult{Succeeded: resp.Succeeded, Revision: rev}, nil
}

func (s *EtcdStore) LeaseGrant(ctx context.Context, ttl int64) (int64, error) {
	resp, err := s.Client.Grant(ctx, ttl)
	if err != nil {
		return 0, wrapStoreErr(err)
	}
	return int64(resp.ID), nil
}

func (s *EtcdStore) LeaseKeepAliveOnce(ctx context.Context, leaseID int64) (int64, error) {
	resp, err := s.Client.KeepAliveOnce(ctx, clientv3.LeaseID(leaseID))
	if err != nil {
		return 0, wrapStoreErr(err)
	}
	if resp == nil {
		return 0, nil
	}
	return resp.TTL, nil
}

func (s *EtcdStore) LeaseRevoke(ctx context.Context, leaseID int64) error {
	_, err := s.Client.Revoke(ctx, clientv3.LeaseID(leaseID))
	return wrapStoreErr(err)
}
