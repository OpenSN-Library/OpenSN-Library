package handler

import (
	"bytes"
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"strconv"
	"testing"
	"time"

	"NodeDaemon/model/ginmodel"
	"NodeDaemon/pkg/control"
	"NodeDaemon/utils"

	"github.com/gin-gonic/gin"
	clientv3 "go.etcd.io/etcd/client/v3"
)

func TestHTTPManualWriteGuardAndDelayedStaleRequest(t *testing.T) {
	endpoint := os.Getenv("OPENSN_ETCD_TEST_ENDPOINT")
	if endpoint == "" {
		t.Skip("set OPENSN_ETCD_TEST_ENDPOINT to run real HTTP integration")
	}
	gin.SetMode(gin.TestMode)
	cli, err := clientv3.New(clientv3.Config{Endpoints: []string{endpoint}, DialTimeout: 3 * time.Second})
	if err != nil {
		t.Fatal(err)
	}
	defer cli.Close()
	utils.EtcdClient = cli
	ctx := context.Background()
	_, _ = cli.Delete(ctx, control.ControlRoot, clientv3.WithPrefix())
	_, _ = cli.Delete(ctx, "/my_state", clientv3.WithPrefix())
	_, _ = cli.Delete(ctx, "/node_0", clientv3.WithPrefix())
	_, _ = cli.Delete(ctx, "/emulation_config", clientv3.WithPrefix())

	r := gin.New()
	r.Use(ControlWriteGuardMiddleware())
	r.GET("/api/control/status", ControlStatusHandler)
	r.POST("/api/control/init", ControlInitHandler)
	r.POST("/api/database/update", UpdateDatabaseItemHandler)
	r.POST("/api/database/delete", DeleteDatabaseItemHandler)
	srv := httptest.NewServer(r)
	defer srv.Close()

	post := func(path string, body map[string]any, headers map[string]string) (*http.Response, ginmodel.JsonResp, string) {
		data, _ := json.Marshal(body)
		req, _ := http.NewRequest(http.MethodPost, srv.URL+path, bytes.NewReader(data))
		req.Header.Set("Content-Type", "application/json")
		for k, v := range headers {
			req.Header.Set(k, v)
		}
		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out ginmodel.JsonResp
		_ = json.NewDecoder(resp.Body).Decode(&out)
		rawResp, _ := json.Marshal(out)
		return resp, out, string(rawResp)
	}
	statusRev := func() int64 {
		resp, err := http.Get(srv.URL + "/api/control/status")
		if err != nil {
			t.Fatal(err)
		}
		defer resp.Body.Close()
		var out struct {
			Code int
			Data map[string]any
		}
		_ = json.NewDecoder(resp.Body).Decode(&out)
		if resp.StatusCode != 200 {
			t.Fatalf("status failed: %d %+v", resp.StatusCode, out)
		}
		v, _ := out.Data["mode_revision"].(float64)
		return int64(v)
	}

	// 未初始化 manual 时写被拒
	if resp, _, _ := post("/api/database/update", map[string]any{"key": "/my_state/x", "item": "v"}, nil); resp.StatusCode != http.StatusLocked {
		t.Fatalf("uninitialized mode should be locked, got %d", resp.StatusCode)
	}
	// 显式初始化 manual
	if resp, _, _ := post("/api/control/init", map[string]any{}, nil); resp.StatusCode != 200 {
		t.Fatalf("control init failed: %d", resp.StatusCode)
	}
	oldRev := statusRev()
	// 保留平台键的原始写被关闭
	if resp, _, _ := post("/api/database/update", map[string]any{"key": "/node_0/instances/x", "item": "v"}, nil); resp.StatusCode != http.StatusLocked {
		t.Fatalf("reserved key write should be locked, got %d", resp.StatusCode)
	}
	// 正常手工写成功
	if resp, _, _ := post("/api/database/update", map[string]any{"key": "/my_state/x", "item": "manual"}, map[string]string{"X-OpenSN-Mode-Revision": strconv.FormatInt(oldRev, 10)}); resp.StatusCode != 200 {
		t.Fatalf("manual write should succeed, got %d", resp.StatusCode)
	}
	// 控制器获取后，HTTP 写被拒
	store := control.NewEtcdStore(cli)
	ctl := control.NewController(store)
	if err := ctl.Acquire(ctx, "http-r1", 30); err != nil {
		t.Fatal(err)
	}
	if resp, _, _ := post("/api/database/update", map[string]any{"key": "/my_state/x", "item": "during-managed"}, map[string]string{"X-OpenSN-Mode-Revision": strconv.FormatInt(oldRev, 10)}); resp.StatusCode != http.StatusLocked {
		t.Fatalf("managed HTTP write should be locked, got %d", resp.StatusCode)
	}
	got, gerr := cli.Get(ctx, "/my_state/x")
	if gerr != nil {
		t.Fatal(gerr)
	}
	if len(got.Kvs) == 0 || string(got.Kvs[0].Value) != "manual" {
		t.Fatalf("managed HTTP write changed data: %+v", got.Kvs)
	}
	// 显式交还 manual
	if err := ctl.Handoff(ctx); err != nil {
		t.Fatal(err)
	}
	// 交还后延迟到达的旧请求（携带旧模式版本）仍失败（ABA）
	if resp, _, _ := post("/api/database/update", map[string]any{"key": "/my_state/x", "item": "stale-delayed"}, map[string]string{"X-OpenSN-Mode-Revision": strconv.FormatInt(oldRev, 10)}); resp.StatusCode != http.StatusLocked {
		t.Fatalf("delayed old manual request should be locked, got %d", resp.StatusCode)
	}
	got, gerr = cli.Get(ctx, "/my_state/x")
	if gerr != nil {
		t.Fatal(gerr)
	}
	if len(got.Kvs) == 0 || string(got.Kvs[0].Value) != "manual" {
		t.Fatalf("stale delayed request changed data")
	}
	// 重新读取版本后的合法请求成功
	newRev := statusRev()
	if newRev == oldRev {
		t.Fatalf("mode revision should advance after controller round trip")
	}
	if resp, _, _ := post("/api/database/update", map[string]any{"key": "/my_state/x", "item": "fresh"}, map[string]string{"X-OpenSN-Mode-Revision": strconv.FormatInt(newRev, 10)}); resp.StatusCode != 200 {
		t.Fatalf("fresh manual request should succeed, got %d", resp.StatusCode)
	}
	got, gerr = cli.Get(ctx, "/my_state/x")
	if gerr != nil {
		t.Fatal(gerr)
	}
	if string(got.Kvs[0].Value) != "fresh" {
		t.Fatalf("fresh manual request not applied")
	}
	// 前缀删除覆盖保留路径被拒
	if resp, _, _ := post("/api/database/delete", map[string]any{"key": "/"}, nil); resp.StatusCode != http.StatusLocked {
		t.Fatalf("reserved prefix delete should be locked, got %d", resp.StatusCode)
	}
	// 应用前缀删除成功
	if resp, _, _ := post("/api/database/delete", map[string]any{"key": "/my_state/"}, map[string]string{"X-OpenSN-Mode-Revision": strconv.FormatInt(newRev, 10)}); resp.StatusCode != 200 {
		t.Fatalf("application prefix delete should succeed, got %d", resp.StatusCode)
	}
	got, gerr = cli.Get(ctx, "/my_state/x")
	if gerr != nil {
		t.Fatal(gerr)
	}
	if len(got.Kvs) != 0 {
		t.Fatalf("application key should be deleted")
	}
}
