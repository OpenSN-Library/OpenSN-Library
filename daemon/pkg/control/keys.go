package control

import (
	"fmt"
	"strings"
)

const (
	ControlRoot = "/opensn/control/v1"
	ModeKey     = ControlRoot + "/mode"
	OwnerKey    = ControlRoot + "/owner"
)

func HeadKey(runID string) string {
	return fmt.Sprintf("%s/runs/%s/head", ControlRoot, runID)
}

func ReceiptKey(runID, opID string) string {
	return fmt.Sprintf("%s/runs/%s/receipts/%s", ControlRoot, runID, opID)
}

func AckPrefix(runID string) string {
	return fmt.Sprintf("%s/runs/%s/acks/", ControlRoot, runID)
}

func AckKey(runID string, nodeIndex int64, opID string) string {
	return fmt.Sprintf("%s%d/%s", AckPrefix(runID), nodeIndex, opID)
}

func BindingKey(runID string) string {
	return fmt.Sprintf("%s/runs/%s/binding", ControlRoot, runID)
}

func ValidateSegment(label, text string) error {
	if text == "" || strings.ContainsAny(text, "/ ") {
		return fmt.Errorf("invalid %s: must be a non-empty path segment without / or spaces", label)
	}
	return nil
}
