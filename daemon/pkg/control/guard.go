package control

import (
	"fmt"
	"strings"
)

// CompareField mirrors etcd v3 Compare targets used by the single-writer protocol.
type CompareField string

const (
	CompareVersion        CompareField = "version"
	CompareCreateRevision CompareField = "create_revision"
	CompareModRevision    CompareField = "mod_revision"
	CompareValue          CompareField = "value"
	CompareLease          CompareField = "lease"
)

// Compare is the storage-neutral representation consumed by a v3 client adapter.
type Compare struct {
	Key        string
	Field      CompareField
	TargetInt  int64
	TargetVal  []byte
	UseValue   bool
	TargetText string
}

func VersionCompare(key string, v int64) Compare { return Compare{Key: key, Field: CompareVersion, TargetInt: v} }
func CreateCompare(key string, v int64) Compare {
	return Compare{Key: key, Field: CompareCreateRevision, TargetInt: v}
}
func ModCompare(key string, v int64) Compare { return Compare{Key: key, Field: CompareModRevision, TargetInt: v} }
func LeaseCompare(key string, v int64) Compare { return Compare{Key: key, Field: CompareLease, TargetInt: v} }
func ValueCompare(key, v string) Compare {
	return Compare{Key: key, Field: CompareValue, TargetVal: []byte(v), TargetText: v, UseValue: true}
}

// Op is a Put (Delete=false) or Delete (Delete=true) in a guarded txn.
type Op struct {
	Key     string
	Value   []byte
	LeaseID int64
	Delete  bool
}

func PutOp(key string, value []byte, leaseID int64) Op {
	return Op{Key: key, Value: value, LeaseID: leaseID}
}
func PutStringOp(key, value string) Op { return PutOp(key, []byte(value), 0) }
func DeleteOp(key string) Op           { return Op{Key: key, Delete: true} }

// TxnRequest is the complete compare/write set for one guarded etcd transaction.
type TxnRequest struct {
	Compares []Compare
	Success  []Op
}

// Session identifies the current writer epoch and owner session.
type Session struct {
	RunID        string
	SessionID    string
	Epoch        int64
	ModeRevision int64
}

func ModeValue(runID string) string { return "managed:" + runID }

func GuardCompares(s Session) []Compare {
	return []Compare{
		ValueCompare(ModeKey, ModeValue(s.RunID)),
		ModCompare(ModeKey, s.ModeRevision),
		CreateCompare(OwnerKey, s.Epoch),
		ValueCompare(OwnerKey, s.SessionID),
	}
}

func ManualGuard(modeRevision int64) []Compare {
	return []Compare{
		ValueCompare(ModeKey, "manual"),
		ModCompare(ModeKey, modeRevision),
		VersionCompare(OwnerKey, 0),
	}
}

// GuardedCommit builds one non-empty transaction that checks the lease epoch,
// owner session, durable head, receipt freshness and affected data revisions.
func GuardedCommit(
	s Session,
	headModRevision int64,
	opID string,
	dataCompares []Compare,
	businessOps []Op,
	headValue []byte,
	receiptValue []byte,
) (TxnRequest, error) {
	if err := ValidateSegment("run_id", s.RunID); err != nil {
		return TxnRequest{}, err
	}
	if err := ValidateSegment("op_id", opID); err != nil {
		return TxnRequest{}, err
	}
	compares := append([]Compare{}, GuardCompares(s)...)
	compares = append(compares,
		ModCompare(HeadKey(s.RunID), headModRevision),
		VersionCompare(ReceiptKey(s.RunID, opID), 0),
	)
	compares = append(compares, dataCompares...)
	ops := append([]Op{}, businessOps...)
	ops = append(ops,
		PutOp(HeadKey(s.RunID), headValue, 0),
		PutOp(ReceiptKey(s.RunID, opID), receiptValue, 0),
	)
	return TxnRequest{Compares: compares, Success: ops}, nil
}

func BuildManualWrite(modeRevision int64, dataCompares []Compare, ops []Op) TxnRequest {
	compares := append([]Compare{}, ManualGuard(modeRevision)...)
	compares = append(compares, dataCompares...)
	return TxnRequest{Compares: compares, Success: append([]Op{}, ops...)}
}

// BuildAcquire builds the atomic manual -> managed:<run> claim transition.
// The owner key must be attached to a real non-zero lease so only the owner
// expires when keepalive stops; zero lease is rejected.
func BuildAcquire(runID, sessionID string, modeRevision, leaseID int64, initialHead []byte) (TxnRequest, error) {
	if err := ValidateSegment("run_id", runID); err != nil {
		return TxnRequest{}, err
	}
	if err := ValidateSegment("session_id", sessionID); err != nil {
		return TxnRequest{}, err
	}
	if leaseID <= 0 {
		return TxnRequest{}, fmt.Errorf("acquire requires a non-zero lease id")
	}
	if len(initialHead) == 0 {
		return TxnRequest{}, fmt.Errorf("acquire requires initial head metadata")
	}
	return TxnRequest{
		Compares: []Compare{
			ValueCompare(ModeKey, "manual"),
			ModCompare(ModeKey, modeRevision),
			VersionCompare(OwnerKey, 0),
			VersionCompare(HeadKey(runID), 0),
		},
		Success: []Op{
			PutOp(ModeKey, []byte(ModeValue(runID)), 0),
			PutOp(OwnerKey, []byte(sessionID), leaseID),
			PutOp(HeadKey(runID), initialHead, 0),
		},
	}, nil
}

// BuildTakeover compares the original managed mode revision, run identity and
// absent owner, then issues a new owner session/epoch while keeping mode durable.
func BuildTakeover(runID, sessionID string, modeRevision, headModRevision int64, leaseID int64) (TxnRequest, error) {
	if err := ValidateSegment("run_id", runID); err != nil {
		return TxnRequest{}, err
	}
	if err := ValidateSegment("session_id", sessionID); err != nil {
		return TxnRequest{}, err
	}
	if leaseID <= 0 {
		return TxnRequest{}, fmt.Errorf("takeover requires a non-zero lease id")
	}
	return TxnRequest{
		Compares: []Compare{
			ValueCompare(ModeKey, ModeValue(runID)),
			ModCompare(ModeKey, modeRevision),
			VersionCompare(OwnerKey, 0),
			ModCompare(HeadKey(runID), headModRevision),
		},
		Success: []Op{
			PutOp(ModeKey, []byte(ModeValue(runID)), 0),
			PutOp(OwnerKey, []byte(sessionID), leaseID),
		},
	}, nil
}

func BuildHandoff(s Session, headModRevision int64) TxnRequest {
	compares := append([]Compare{}, GuardCompares(s)...)
	compares = append(compares, ModCompare(HeadKey(s.RunID), headModRevision))
	return TxnRequest{
		Compares: compares,
		Success:  []Op{PutStringOp(ModeKey, "manual"), DeleteOp(OwnerKey)},
	}
}

func ParseMode(mode string) (kind, runID string) {
	if mode == "manual" {
		return "manual", ""
	}
	if strings.HasPrefix(mode, "managed:") && len(mode) > len("managed:") {
		return "managed", strings.TrimPrefix(mode, "managed:")
	}
	return "unknown", ""
}

type ModeInfo struct {
	Mode         string
	ModeRevision int64
	Owner        string
	OwnerEpoch   int64
	RunID        string
	Editable     bool
	Reason       string
}

func ClassifyMode(mode string, modeRevision int64, owner string, ownerEpoch int64) ModeInfo {
	kind, runID := ParseMode(mode)
	info := ModeInfo{
		Mode:         mode,
		ModeRevision: modeRevision,
		Owner:        owner,
		OwnerEpoch:   ownerEpoch,
		RunID:        runID,
		Editable:     mode == "manual" && owner == "",
	}
	if !info.Editable {
		switch {
		case mode == "":
			info.Reason = "mode missing"
		case mode == "manual" && owner != "":
			info.Reason = "manual mode has unexpected owner"
		case kind == "managed":
			info.Reason = fmt.Sprintf("managed by %s", runID)
		default:
			info.Reason = "unknown control mode"
		}
	}
	return info
}
