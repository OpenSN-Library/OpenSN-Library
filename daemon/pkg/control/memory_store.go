package control

import (
	"context"
	"sort"
	"strings"
	"sync"
	"time"
)

type memEntry struct {
	value     []byte
	createRev int64
	modRev    int64
	version   int64
	lease     int64
}

type memLease struct {
	id       int64
	ttl      int64
	deadline time.Time
}

// MemoryStore is a concurrency-safe in-memory Store used by Go unit tests.
type MemoryStore struct {
	mu      sync.Mutex
	data    map[string]memEntry
	rev     int64
	leases  map[int64]*memLease
	nextL   int64
	now     func() time.Time
	offset  time.Duration
	TxnCount int
	DropNextTxnResponse bool
	FailNextTxnBeforeApply bool
}

func NewMemoryStore() *MemoryStore {
	m := &MemoryStore{data: map[string]memEntry{}, leases: map[int64]*memLease{}, nextL: 1000}
	m.now = func() time.Time { return time.Now().Add(m.offset) }
	return m
}

// Advance moves the test clock forward and lazily expires leases on next access.
func (m *MemoryStore) Advance(d time.Duration) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.offset += d
}

func (m *MemoryStore) expireLocked() {
	now := m.now()
	expired := map[int64]bool{}
	for id, lease := range m.leases {
		if !lease.deadline.After(now) {
			expired[id] = true
			delete(m.leases, id)
		}
	}
	if len(expired) == 0 {
		return
	}
	m.rev++
	rev := m.rev
	for key, entry := range m.data {
		if expired[entry.lease] {
			delete(m.data, key)
			_ = rev
		}
	}
}

func (m *MemoryStore) Get(_ context.Context, key string, _ int64) (KV, bool, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.expireLocked()
	entry, ok := m.data[key]
	if !ok {
		return KV{}, false, nil
	}
	return KV{Key: key, Value: append([]byte(nil), entry.value...), ModRevision: entry.modRev, CreateRevision: entry.createRev, Version: entry.version, Lease: entry.lease}, true, nil
}

func (m *MemoryStore) GetPrefix(_ context.Context, prefix string, _ int64) ([]KV, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.expireLocked()
	keys := make([]string, 0)
	for key := range m.data {
		if strings.HasPrefix(key, prefix) {
			keys = append(keys, key)
		}
	}
	sort.Strings(keys)
	out := make([]KV, 0, len(keys))
	for _, key := range keys {
		entry := m.data[key]
		out = append(out, KV{Key: key, Value: append([]byte(nil), entry.value...), ModRevision: entry.modRev, CreateRevision: entry.createRev, Version: entry.version, Lease: entry.lease})
	}
	return out, nil
}

func (m *MemoryStore) CurrentRevision(_ context.Context) (int64, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.expireLocked()
	return m.rev, nil
}

func (m *MemoryStore) compareOK(item Compare) bool {
	entry, exists := m.data[item.Key]
	var actualInt int64
	var actualVal []byte
	switch item.Field {
	case CompareVersion:
		if exists {
			actualInt = entry.version
		}
	case CompareCreateRevision:
		if exists {
			actualInt = entry.createRev
		}
	case CompareModRevision:
		if exists {
			actualInt = entry.modRev
		}
	case CompareLease:
		if exists {
			actualInt = entry.lease
		}
	case CompareValue:
		if exists {
			actualVal = entry.value
		}
		return string(actualVal) == string(item.TargetVal) || string(actualVal) == item.TargetText
	default:
		return false
	}
	return actualInt == item.TargetInt
}

func (m *MemoryStore) Txn(_ context.Context, compares []Compare, success []Op) (TxnResult, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.expireLocked()
	m.TxnCount++
	if m.FailNextTxnBeforeApply {
		m.FailNextTxnBeforeApply = false
		return TxnResult{}, ErrTimeout
	}
	ok := true
	for _, item := range compares {
		if !m.compareOK(item) {
			ok = false
			break
		}
	}
	if ok && len(success) > 0 {
		m.rev++
		rev := m.rev
		for _, op := range success {
			if op.Delete {
				delete(m.data, op.Key)
				continue
			}
			if op.LeaseID > 0 {
				if _, exists := m.leases[op.LeaseID]; !exists {
					return TxnResult{}, ErrSource
				}
			}
			old, exists := m.data[op.Key]
			entry := memEntry{value: append([]byte(nil), op.Value...), createRev: rev, modRev: rev, version: 1, lease: op.LeaseID}
			if exists {
				entry.createRev = old.createRev
				entry.version = old.version + 1
			}
			m.data[op.Key] = entry
		}
	}
	result := TxnResult{Succeeded: ok, Revision: m.rev}
	if m.DropNextTxnResponse {
		m.DropNextTxnResponse = false
		return TxnResult{}, ErrTimeout
	}
	return result, nil
}

func (m *MemoryStore) LeaseGrant(_ context.Context, ttl int64) (int64, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.expireLocked()
	m.nextL++
	m.leases[m.nextL] = &memLease{id: m.nextL, ttl: ttl, deadline: m.now().Add(time.Duration(ttl) * time.Second)}
	return m.nextL, nil
}

func (m *MemoryStore) LeaseKeepAliveOnce(_ context.Context, leaseID int64) (int64, error) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.expireLocked()
	lease, ok := m.leases[leaseID]
	if !ok {
		return 0, nil
	}
	lease.deadline = m.now().Add(time.Duration(lease.ttl) * time.Second)
	return lease.ttl, nil
}

func (m *MemoryStore) LeaseRevoke(_ context.Context, leaseID int64) error {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.expireLocked()
	if _, ok := m.leases[leaseID]; !ok {
		return nil
	}
	delete(m.leases, leaseID)
	m.rev++
	for key, entry := range m.data {
		if entry.lease == leaseID {
			delete(m.data, key)
		}
	}
	return nil
}

func (m *MemoryStore) Seed(key string, value string) {
	m.mu.Lock()
	defer m.mu.Unlock()
	m.rev++
	old, exists := m.data[key]
	entry := memEntry{value: []byte(value), createRev: m.rev, modRev: m.rev, version: 1}
	if exists {
		entry.createRev = old.createRev
		entry.version = old.version + 1
	}
	m.data[key] = entry
}
