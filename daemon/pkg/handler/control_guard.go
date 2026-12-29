package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"strings"
	"time"

	"NodeDaemon/model/ginmodel"
	"NodeDaemon/pkg/control"
	"NodeDaemon/utils"

	"github.com/gin-gonic/gin"
)

const expectedModeRevisionKey = "opensn_expected_mode_revision"

var reservedPlatformPrefixes = []string{
	"/nodes",
	"/node_",
	"/emulation_config",
	"/position",
	"/instance_config/",
	"/next_link_index",
	control.ControlRoot,
}

func isReservedKey(key string) bool {
	for _, p := range reservedPlatformPrefixes {
		base := strings.TrimSuffix(p, "/")
		if key == base || strings.HasPrefix(key, base+"/") || strings.HasPrefix(key, p) {
			return true
		}
	}
	return false
}

// ValidateKVWriteKey closes raw writes to platform/control keys and keeps
// generic KV edits inside application-owned prefixes.
func ValidateKVWriteKey(key string) error {
	if key == "" || !strings.HasPrefix(key, "/") || strings.Trim(key, "/") == "" {
		return fmt.Errorf("KV key must be a non-empty absolute path")
	}
	if isReservedKey(key) {
		return fmt.Errorf("write to reserved platform/control key %q is disabled", key)
	}
	return nil
}

func ValidateKVPrefix(prefix string) error {
	if prefix == "" || !strings.HasPrefix(prefix, "/") || strings.Trim(prefix, "/") == "" {
		return fmt.Errorf("prefix must be a non-empty application path")
	}
	cleaned := strings.TrimSuffix(prefix, "/")
	for _, p := range reservedPlatformPrefixes {
		base := strings.TrimSuffix(p, "/")
		if cleaned == base || strings.HasPrefix(cleaned, base+"/") || strings.HasPrefix(base, cleaned+"/") || strings.HasPrefix(base, cleaned) {
			return fmt.Errorf("prefix %q overlaps reserved platform/control path", prefix)
		}
	}
	return nil
}

func abortControlError(ctx *gin.Context, err error) {
	ctx.AbortWithStatusJSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: err.Error()})
}

func parseBodyExpectedRevision(ctx *gin.Context) (int64, bool) {
	if ctx.Request.Body == nil {
		return 0, false
	}
	raw, err := io.ReadAll(ctx.Request.Body)
	if err != nil {
		return 0, false
	}
	ctx.Request.Body = io.NopCloser(bytes.NewReader(raw))
	if len(raw) == 0 {
		return 0, false
	}
	var obj map[string]any
	if json.Unmarshal(raw, &obj) != nil {
		return 0, false
	}
	for _, name := range []string{"mode_revision", "expected_mode_revision", "modeRevision"} {
		if v, ok := obj[name]; ok {
			switch x := v.(type) {
			case float64:
				return int64(x), true
			case string:
				if n, err := strconv.ParseInt(x, 10, 64); err == nil {
					return n, true
				}
			}
		}
	}
	return 0, false
}

// ControlWriteGuardMiddleware rejects mutations unless mode=manual, owner is
// absent, and the request's recorded mode revision (when supplied) is current.
func ControlWriteGuardMiddleware() gin.HandlerFunc {
	return func(ctx *gin.Context) {
		method := ctx.Request.Method
		if method == http.MethodGet || method == http.MethodHead || method == http.MethodOptions {
			ctx.Next()
			return
		}
		path := ctx.Request.URL.Path
		if path == "/api/control/init" {
			ctx.Next()
			return
		}
		if utils.EtcdClient == nil {
			abortControlError(ctx, fmt.Errorf("etcd client is not initialized"))
			return
		}
		expectedFromRequest := int64(0)
		hasExpected := false
		for _, header := range []string{"X-OpenSN-Mode-Revision", "X-OpenSN-Mode-Rev", "X-Mode-Revision"} {
			if raw := strings.TrimSpace(ctx.GetHeader(header)); raw != "" {
				if n, err := strconv.ParseInt(raw, 10, 64); err == nil {
					expectedFromRequest = n
					hasExpected = true
				}
				break
			}
		}
		if !hasExpected {
			for _, query := range []string{"mode_revision", "modeRev", "expected_mode_revision"} {
				if raw := strings.TrimSpace(ctx.Query(query)); raw != "" {
					if n, err := strconv.ParseInt(raw, 10, 64); err == nil {
						expectedFromRequest = n
						hasExpected = true
					}
					break
				}
			}
		}
		if !hasExpected {
			if n, ok := parseBodyExpectedRevision(ctx); ok {
				expectedFromRequest = n
				hasExpected = true
			}
		}
		reqCtx, cancel := context.WithTimeout(ctx.Request.Context(), 3*time.Second)
		defer cancel()
		store := control.NewEtcdStore(utils.EtcdClient)
		modeKV, ok, err := store.Get(reqCtx, control.ModeKey, 0)
		if err != nil {
			abortControlError(ctx, err)
			return
		}
		if !ok {
			abortControlError(ctx, fmt.Errorf("control mode is not initialized; POST /api/control/init first"))
			return
		}
		if string(modeKV.Value) != "manual" {
			abortControlError(ctx, fmt.Errorf("%w: environment is %s", control.ErrLocked, string(modeKV.Value)))
			return
		}
		ownerKV, ownerExists, err := store.Get(reqCtx, control.OwnerKey, 0)
		if err != nil {
			abortControlError(ctx, err)
			return
		}
		if ownerExists && string(ownerKV.Value) != "" {
			abortControlError(ctx, fmt.Errorf("%w: manual mode has an unexpected owner", control.ErrLocked))
			return
		}
		if hasExpected && expectedFromRequest != modeKV.ModRevision {
			abortControlError(ctx, fmt.Errorf("%w: stale mode revision %d (current %d)", control.ErrLocked, expectedFromRequest, modeKV.ModRevision))
			return
		}
		ctx.Set(expectedModeRevisionKey, modeKV.ModRevision)
		ctx.Next()
	}
}

func expectedModeRevision(ctx *gin.Context) (int64, error) {
	if v, ok := ctx.Get(expectedModeRevisionKey); ok {
		if n, ok2 := v.(int64); ok2 {
			return n, nil
		}
	}
	reqCtx, cancel := context.WithTimeout(ctx.Request.Context(), 3*time.Second)
	defer cancel()
	rev, err := utils.CheckManualWriteAllowed(reqCtx)
	if err != nil {
		return 0, err
	}
	return rev, nil
}

// GuardedManualTxn executes a manual write with the same final transaction
// guard used by Python/Go SDK controllers.
func GuardedManualTxn(reqCtx context.Context, expectedRev int64, dataCompares []control.Compare, ops []control.Op) error {
	if utils.EtcdClient == nil {
		return fmt.Errorf("etcd client is not initialized")
	}
	store := control.NewEtcdStore(utils.EtcdClient)
	req := control.BuildManualWrite(expectedRev, dataCompares, ops)
	res, err := store.Txn(reqCtx, req.Compares, req.Success)
	if err != nil {
		return err
	}
	if !res.Succeeded {
		return fmt.Errorf("%w: manual transaction compare failed (mode/owner/data revision)", control.ErrLocked)
	}
	return nil
}

func ControlStatusHandler(ctx *gin.Context) {
	if utils.EtcdClient == nil {
		ctx.JSON(http.StatusServiceUnavailable, ginmodel.JsonResp{Code: -1, Message: "etcd client is not initialized"})
		return
	}
	reqCtx, cancel := context.WithTimeout(ctx.Request.Context(), 3*time.Second)
	defer cancel()
	store := control.NewEtcdStore(utils.EtcdClient)
	modeKV, modeOK, err := store.Get(reqCtx, control.ModeKey, 0)
	if err != nil {
		ctx.JSON(http.StatusInternalServerError, ginmodel.JsonResp{Code: -1, Message: err.Error()})
		return
	}
	mode := ""
	var modeRev int64
	if modeOK {
		mode = string(modeKV.Value)
		modeRev = modeKV.ModRevision
	}
	ownerKV, ownerOK, _ := store.Get(reqCtx, control.OwnerKey, 0)
	owner := ""
	var ownerEpoch int64
	if ownerOK {
		owner = string(ownerKV.Value)
		ownerEpoch = ownerKV.CreateRevision
	}
	info := control.ClassifyMode(mode, modeRev, owner, ownerEpoch)
	data := gin.H{
		"mode":          info.Mode,
		"mode_revision": info.ModeRevision,
		"owner":         info.Owner,
		"owner_epoch":   info.OwnerEpoch,
		"run_id":        info.RunID,
		"editable":      info.Editable,
		"readonly":      !info.Editable,
		"reason":        info.Reason,
	}
	if info.RunID != "" && control.ValidateSegment("run_id", info.RunID) == nil {
		headKV, headOK, _ := store.Get(reqCtx, control.HeadKey(info.RunID), 0)
		if headOK {
			var headObj map[string]any
			if json.Unmarshal(headKV.Value, &headObj) == nil {
				data["head"] = headObj
				data["head_revision"] = headKV.ModRevision
			}
		}
	}
	ctx.JSON(http.StatusOK, ginmodel.JsonResp{Code: 0, Message: "Success", Data: data})
}

func ControlInitHandler(ctx *gin.Context) {
	if utils.EtcdClient == nil {
		ctx.JSON(http.StatusServiceUnavailable, ginmodel.JsonResp{Code: -1, Message: "etcd client is not initialized"})
		return
	}
	reqCtx, cancel := context.WithTimeout(ctx.Request.Context(), 3*time.Second)
	defer cancel()
	store := control.NewEtcdStore(utils.EtcdClient)
	res, err := store.Txn(reqCtx, []control.Compare{control.VersionCompare(control.ModeKey, 0)}, []control.Op{control.PutStringOp(control.ModeKey, "manual")})
	if err != nil {
		ctx.JSON(http.StatusInternalServerError, ginmodel.JsonResp{Code: -1, Message: err.Error()})
		return
	}
	if !res.Succeeded {
		ctx.JSON(http.StatusConflict, ginmodel.JsonResp{Code: -1, Message: "control mode already initialized"})
		return
	}
	ctx.JSON(http.StatusOK, ginmodel.JsonResp{Code: 0, Message: "Success"})
}
