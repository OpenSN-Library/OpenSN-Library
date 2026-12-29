package control

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"fmt"
	"sync"
	"time"
)

type Controller struct {
	Store         Store
	RunID         string
	SessionID     string
	Epoch         int64
	ModeRevision  int64
	LeaseID       int64
	TTL           int64
	HeadModRevision int64
	LeaseLost     bool

	keepMu   sync.Mutex
	stopCh   chan struct{}
	doneCh   chan struct{}
}

func NewController(store Store) *Controller {
	return &Controller{Store: store}
}

func randomSession() string {
	buf := make([]byte, 16)
	if _, err := rand.Read(buf); err != nil {
		return fmt.Sprintf("session-%d", time.Now().UnixNano())
	}
	return hex.EncodeToString(buf)
}

func encodeJSON(v any) []byte {
	data, _ := json.Marshal(v)
	return data
}

func decodeMode(raw []byte) string { return string(raw) }

func (c *Controller) InitializeManual(ctx context.Context) error {
	res, err := c.Store.Txn(ctx, []Compare{VersionCompare(ModeKey, 0)}, []Op{PutStringOp(ModeKey, "manual")})
	if err != nil {
		return err
	}
	if !res.Succeeded {
		modeKV, ok, err := c.Store.Get(ctx, ModeKey, 0)
		if err != nil {
			return err
		}
		if ok && decodeMode(modeKV.Value) == "manual" {
			return nil
		}
		return fmt.Errorf("%w: control mode already initialized", ErrLocked)
	}
	return nil
}

func (c *Controller) Acquire(ctx context.Context, runID string, ttl int64) error {
	if err := ValidateSegment("run_id", runID); err != nil {
		return err
	}
	if ttl <= 0 {
		ttl = 15
	}
	modeKV, ok, err := c.Store.Get(ctx, ModeKey, 0)
	if err != nil {
		return err
	}
	if !ok {
		return fmt.Errorf("%w: control mode is not initialized", ErrLocked)
	}
	if decodeMode(modeKV.Value) != "manual" {
		return fmt.Errorf("%w: environment is %s", ErrLocked, decodeMode(modeKV.Value))
	}
	if _, ownerExists, err := c.Store.Get(ctx, OwnerKey, 0); err != nil {
		return err
	} else if ownerExists {
		return fmt.Errorf("%w: manual mode has an unexpected owner", ErrLocked)
	}
	if _, headExists, err := c.Store.Get(ctx, HeadKey(runID), 0); err != nil {
		return err
	} else if headExists {
		return fmt.Errorf("%w: run id already used", ErrLocked)
	}
	leaseID, err := c.Store.LeaseGrant(ctx, ttl)
	if err != nil {
		return err
	}
	if leaseID <= 0 {
		return fmt.Errorf("%w: invalid lease id", ErrSource)
	}
	sessionID := randomSession()
	head := map[string]any{
		"run": runID, "state": "acquired", "seq": 0, "offset_ns": 0,
		"event_id": nil, "commit_seq": 0, "checkpoint_index": 0,
	}
	req, err := BuildAcquire(runID, sessionID, modeKV.ModRevision, leaseID, encodeJSON(head))
	if err != nil {
		_ = c.Store.LeaseRevoke(ctx, leaseID)
		return err
	}
	res, err := c.Store.Txn(ctx, req.Compares, req.Success)
	if err != nil {
		_ = c.Store.LeaseRevoke(ctx, leaseID)
		return err
	}
	if !res.Succeeded {
		_ = c.Store.LeaseRevoke(ctx, leaseID)
		return fmt.Errorf("%w: acquire failed (mode/owner/head changed)", ErrLocked)
	}
	rev := res.Revision
	if rev == 0 {
		if ownerKV, exists, _ := c.Store.Get(ctx, OwnerKey, 0); exists {
			rev = ownerKV.CreateRevision
		}
	}
	c.RunID = runID
	c.SessionID = sessionID
	c.LeaseID = leaseID
	c.TTL = ttl
	c.Epoch = rev
	c.ModeRevision = rev
	c.HeadModRevision = rev
	c.LeaseLost = false
	return nil
}

func (c *Controller) Takeover(ctx context.Context, runID string, ttl int64, expectedModeRevision int64) error {
	if err := ValidateSegment("run_id", runID); err != nil {
		return err
	}
	if ttl <= 0 {
		ttl = 15
	}
	modeKV, ok, err := c.Store.Get(ctx, ModeKey, 0)
	if err != nil {
		return err
	}
	if !ok || decodeMode(modeKV.Value) != ModeValue(runID) {
		return fmt.Errorf("%w: takeover requires managed:%s mode", ErrLocked, runID)
	}
	if expectedModeRevision >= 0 && expectedModeRevision != modeKV.ModRevision {
		return fmt.Errorf("%w: mode revision changed", ErrLocked)
	}
	if _, ownerExists, err := c.Store.Get(ctx, OwnerKey, 0); err != nil {
		return err
	} else if ownerExists {
		return fmt.Errorf("%w: owner still alive", ErrLocked)
	}
	headKV, headOK, err := c.Store.Get(ctx, HeadKey(runID), 0)
	if err != nil {
		return err
	}
	if !headOK {
		return fmt.Errorf("%w: run head missing", ErrLocked)
	}
	leaseID, err := c.Store.LeaseGrant(ctx, ttl)
	if err != nil {
		return err
	}
	sessionID := randomSession()
	req, err := BuildTakeover(runID, sessionID, modeKV.ModRevision, headKV.ModRevision, leaseID)
	if err != nil {
		_ = c.Store.LeaseRevoke(ctx, leaseID)
		return err
	}
	res, err := c.Store.Txn(ctx, req.Compares, req.Success)
	if err != nil {
		_ = c.Store.LeaseRevoke(ctx, leaseID)
		return err
	}
	if !res.Succeeded {
		_ = c.Store.LeaseRevoke(ctx, leaseID)
		return fmt.Errorf("%w: takeover rejected", ErrLocked)
	}
	rev := res.Revision
	if rev == 0 {
		if ownerKV, exists, _ := c.Store.Get(ctx, OwnerKey, 0); exists {
			rev = ownerKV.CreateRevision
		}
	}
	c.RunID = runID
	c.SessionID = sessionID
	c.LeaseID = leaseID
	c.TTL = ttl
	c.Epoch = rev
	c.ModeRevision = rev
	c.HeadModRevision = headKV.ModRevision
	c.LeaseLost = false
	return nil
}

func (c *Controller) StartKeepAlive(ctx context.Context, interval time.Duration) {
	c.StopKeepAlive()
	if interval <= 0 {
		ttl := c.TTL
		if ttl <= 0 {
			ttl = 15
		}
		interval = time.Duration(ttl) * time.Second / 3
		if interval < 50*time.Millisecond {
			interval = 50 * time.Millisecond
		}
	}
	stop := make(chan struct{})
	done := make(chan struct{})
	c.keepMu.Lock()
	c.stopCh = stop
	c.doneCh = done
	c.keepMu.Unlock()
	go func() {
		defer close(done)
		ticker := time.NewTicker(interval)
		defer ticker.Stop()
		for {
			select {
			case <-stop:
				return
			case <-ctx.Done():
				return
			case <-ticker.C:
				ttl, err := c.Store.LeaseKeepAliveOnce(ctx, c.LeaseID)
				if err != nil || ttl <= 0 {
					c.LeaseLost = true
					return
				}
			}
		}
	}()
}

func (c *Controller) StopKeepAlive() {
	c.keepMu.Lock()
	stop := c.stopCh
	done := c.doneCh
	c.stopCh = nil
	c.doneCh = nil
	c.keepMu.Unlock()
	if stop != nil {
		close(stop)
		<-done
	}
}

func (c *Controller) session() Session {
	return Session{RunID: c.RunID, SessionID: c.SessionID, Epoch: c.Epoch, ModeRevision: c.ModeRevision}
}

func (c *Controller) Handoff(ctx context.Context) error {
	if c.RunID == "" || c.SessionID == "" {
		return fmt.Errorf("%w: no active session", ErrLocked)
	}
	req := BuildHandoff(c.session(), c.HeadModRevision)
	res, err := c.Store.Txn(ctx, req.Compares, req.Success)
	if err != nil {
		return err
	}
	if !res.Succeeded {
		return fmt.Errorf("%w: handoff rejected", ErrLocked)
	}
	c.StopKeepAlive()
	_ = c.Store.LeaseRevoke(ctx, c.LeaseID)
	c.RunID, c.SessionID = "", ""
	return nil
}

func (c *Controller) ManualWrite(ctx context.Context, expectedModeRevision int64, dataCompares []Compare, ops []Op) error {
	req := BuildManualWrite(expectedModeRevision, dataCompares, ops)
	res, err := c.Store.Txn(ctx, req.Compares, req.Success)
	if err != nil {
		return err
	}
	if !res.Succeeded {
		return fmt.Errorf("%w: manual write rejected", ErrLocked)
	}
	return nil
}

func (c *Controller) Commit(ctx context.Context, opID string, headModRevision int64, dataCompares []Compare, businessOps []Op, headValue, receiptValue []byte) (TxnResult, error) {
	if c.RunID == "" || c.SessionID == "" {
		return TxnResult{}, fmt.Errorf("%w: no active session", ErrLocked)
	}
	req, err := GuardedCommit(c.session(), headModRevision, opID, dataCompares, businessOps, headValue, receiptValue)
	if err != nil {
		return TxnResult{}, err
	}
	res, err := c.Store.Txn(ctx, req.Compares, req.Success)
	if err != nil {
		return TxnResult{}, fmt.Errorf("%w: %v", ErrTimeout, err)
	}
	if !res.Succeeded {
		// 回执已存在且内容一致时视为幂等成功，否则先检查持有关系。
		receiptKV, ok, _ := c.Store.Get(ctx, ReceiptKey(c.RunID, opID), 0)
		if ok && string(receiptKV.Value) == string(receiptValue) {
			headKV, headOK, _ := c.Store.Get(ctx, HeadKey(c.RunID), 0)
			if headOK {
				c.HeadModRevision = headKV.ModRevision
			}
			return TxnResult{Succeeded: true, Revision: receiptKV.ModRevision}, nil
		}
		if ok {
			return TxnResult{}, ErrIdReuse
		}
		modeKV, modeOK, _ := c.Store.Get(ctx, ModeKey, 0)
		ownerKV, ownerOK, _ := c.Store.Get(ctx, OwnerKey, 0)
		if !modeOK || decodeMode(modeKV.Value) != ModeValue(c.RunID) || modeKV.ModRevision != c.ModeRevision || !ownerOK || ownerKV.CreateRevision != c.Epoch || string(ownerKV.Value) != c.SessionID {
			return TxnResult{}, fmt.Errorf("%w: ownership lost", ErrLocked)
		}
		return TxnResult{}, ErrConflict
	}
	c.HeadModRevision = res.Revision
	return res, nil
}

func (c *Controller) Resolve(ctx context.Context, opID string) (KV, bool, error) {
	kv, ok, err := c.Store.Get(ctx, ReceiptKey(c.RunID, opID), 0)
	if err != nil {
		return KV{}, false, err
	}
	if !ok {
		return KV{}, false, fmt.Errorf("%w: receipt not found", ErrSource)
	}
	return kv, true, nil
}
