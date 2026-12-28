package control

import (
	"encoding/json"
	"math/big"
	"os"
	"path/filepath"
	"testing"
)

const fixtureDir = "../../../TopoConfigurators/opensn/tests/fixtures/contract_v1"

func readJSON(t *testing.T, name string) any {
	t.Helper()
	data, err := os.ReadFile(filepath.Join(fixtureDir, name))
	if err != nil {
		t.Fatalf("read %s: %v", name, err)
	}
	obj, err := DecodeJSON(data)
	if err != nil {
		t.Fatalf("decode %s: %v", name, err)
	}
	return obj
}

func normalizeJSON(t *testing.T, v any) any {
	t.Helper()
	data, err := json.Marshal(v)
	if err != nil {
		t.Fatalf("marshal: %v", err)
	}
	out, err := DecodeJSON(data)
	if err != nil {
		t.Fatalf("decode normalized: %v", err)
	}
	return out
}

func jsonEqual(a, b any) bool {
	switch av := a.(type) {
	case map[string]any:
		bv, ok := b.(map[string]any)
		if !ok || len(av) != len(bv) {
			return false
		}
		for k, x := range av {
			y, exists := bv[k]
			if !exists || !jsonEqual(x, y) {
				return false
			}
		}
		return true
	case []any:
		bv, ok := b.([]any)
		if !ok || len(av) != len(bv) {
			return false
		}
		for i := range av {
			if !jsonEqual(av[i], bv[i]) {
				return false
			}
		}
		return true
	case json.Number:
		bv, ok := b.(json.Number)
		if !ok {
			return false
		}
		ar, ok1 := new(big.Rat).SetString(string(av))
		br, ok2 := new(big.Rat).SetString(string(bv))
		return ok1 && ok2 && ar.Cmp(br) == 0
	default:
		return a == b
	}
}

func cloneJSON(t *testing.T, v any) any {
	t.Helper()
	return normalizeJSON(t, v)
}

func TestKeys(t *testing.T) {
	if HeadKey("r1") != "/opensn/control/v1/runs/r1/head" {
		t.Fatalf("head key: %s", HeadKey("r1"))
	}
	if ReceiptKey("r1", "op1") != "/opensn/control/v1/runs/r1/receipts/op1" {
		t.Fatalf("receipt key: %s", ReceiptKey("r1", "op1"))
	}
	if AckKey("r1", 2, "op1") != "/opensn/control/v1/runs/r1/acks/2/op1" {
		t.Fatalf("ack key: %s", AckKey("r1", 2, "op1"))
	}
	if err := ValidateSegment("run_id", "a/b"); err == nil {
		t.Fatalf("expected invalid segment error")
	}
}

func TestGuardComparesAndCommit(t *testing.T) {
	s := Session{RunID: "r1", SessionID: "sess", Epoch: 10, ModeRevision: 9}
	guard := GuardCompares(s)
	if len(guard) != 4 {
		t.Fatalf("expected 4 guard compares, got %d", len(guard))
	}
	if guard[0].Field != CompareValue || guard[0].TargetText != "managed:r1" {
		t.Fatalf("mode value guard mismatch: %+v", guard[0])
	}
	if guard[1].Field != CompareModRevision || guard[1].TargetInt != 9 {
		t.Fatalf("mode revision guard mismatch: %+v", guard[1])
	}
	if guard[2].Field != CompareCreateRevision || guard[2].TargetInt != 10 {
		t.Fatalf("owner epoch guard mismatch: %+v", guard[2])
	}
	if guard[3].Field != CompareValue || guard[3].TargetText != "sess" {
		t.Fatalf("owner session guard mismatch: %+v", guard[3])
	}
	req, err := GuardedCommit(s, 42, "op1", []Compare{VersionCompare("/data", 0)},
		[]Op{PutStringOp("/data", "v")}, []byte("{}"), []byte("{}"))
	if err != nil {
		t.Fatal(err)
	}
	// 4 guard + head mod + receipt version + data compare
	if len(req.Compares) != 7 {
		t.Fatalf("compares=%d: %+v", len(req.Compares), req.Compares)
	}
	// data put + head + receipt
	if len(req.Success) != 3 {
		t.Fatalf("success=%d: %+v", len(req.Success), req.Success)
	}
	if req.Success[1].Key != HeadKey("r1") || req.Success[2].Key != ReceiptKey("r1", "op1") {
		t.Fatalf("head/receipt ops missing: %+v", req.Success)
	}
	manual := BuildManualWrite(9, []Compare{ModCompare("/data", 3)}, []Op{PutStringOp("/data", "x")})
	if len(manual.Compares) != 4 || manual.Compares[0].TargetText != "manual" {
		t.Fatalf("manual guard: %+v", manual.Compares)
	}
	handoff := BuildHandoff(s, 42)
	if len(handoff.Success) != 2 || string(handoff.Success[0].Value) != "manual" {
		t.Fatalf("handoff ops: %+v", handoff.Success)
	}
	if info := ClassifyMode("manual", 1, "", 0); !info.Editable || info.Reason != "" {
		t.Fatalf("manual editable: %+v", info)
	}
	if info := ClassifyMode("managed:r1", 3, "sess", 3); info.Editable || info.RunID != "r1" {
		t.Fatalf("managed info: %+v", info)
	}
	if info := ClassifyMode("", 0, "", 0); info.Editable || info.Reason != "mode missing" {
		t.Fatalf("missing mode: %+v", info)
	}
}

func TestPlanTraceFixtureAndInvalidCases(t *testing.T) {
	scenario := readJSON(t, "scenario.json")
	binding := readJSON(t, "binding.json")
	expected := readJSON(t, "expected.json")
	traceData, err := os.ReadFile(filepath.Join(fixtureDir, "trace.jsonl"))
	if err != nil {
		t.Fatal(err)
	}
	frames, err := LoadTraceJSONL(traceData)
	if err != nil {
		t.Fatal(err)
	}
	plans, err := PlanTrace(scenario, binding, frames)
	if err != nil {
		t.Fatal(err)
	}
	got := normalizeJSON(t, plans)
	if !jsonEqual(got, expected) {
		t.Fatalf("plan mismatch:\n got=%#v\nexp=%#v", got, expected)
	}

	invalidRaw := readJSON(t, "invalid.json")
	invalid, ok := asArray(invalidRaw)
	if !ok {
		t.Fatal("invalid.json must be array")
	}
	if len(invalid) != 12 {
		t.Fatalf("expected 12 invalid cases, got %d", len(invalid))
	}
	for _, caseRaw := range invalid {
		c, _ := asObject(caseRaw)
		name, _ := asString(c["name"])
		pathRaw, _ := asArray(c["path"])
		expectedErr, _ := asString(c["error"])
		s := cloneJSON(t, scenario)
		b := cloneJSON(t, binding)
		f := cloneJSON(t, frames)
		root := map[string]any{"scenario": s, "binding": b, "frames": f}
		var cursor any = root
		for i, partRaw := range pathRaw {
			step, _ := asString(partRaw)
			if step == "" {
				idxInt, oki := asInt(partRaw)
				if !oki {
					t.Fatalf("%s: bad array index", name)
				}
				idx := int(idxInt)
				arr := cursor.([]any)
				if i == len(pathRaw)-1 {
					arr[idx] = cloneJSON(t, c["value"])
				} else {
					cursor = arr[idx]
				}
				continue
			}
			obj := cursor.(map[string]any)
			if i == len(pathRaw)-1 {
				obj[step] = cloneJSON(t, c["value"])
			} else {
				cursor = obj[step]
			}
		}
		frameArr, _ := asArray(root["frames"])
		_, err := PlanTrace(root["scenario"], root["binding"], frameArr)
		if err == nil {
			t.Fatalf("%s: expected error %s, got nil", name, expectedErr)
		}
		if err.Error() != expectedErr {
			t.Fatalf("%s: expected error %s, got %s", name, expectedErr, err.Error())
		}
	}
}
