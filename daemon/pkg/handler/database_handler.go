package handler

import (
	"NodeDaemon/model/ginmodel"
	"NodeDaemon/pkg/control"
	"NodeDaemon/utils"
	"context"
	"errors"
	"fmt"
	"net/http"
	"strings"

	"github.com/gin-gonic/gin"
	clientv3 "go.etcd.io/etcd/client/v3"
)

func GetItemsWithPrefixHandler(ctx *gin.Context) {
	respData := map[string]interface{}{}
	prefix := ctx.Query("prefix")
	if prefix == "" {
		prefix = "/"
	}
	if prefix == control.ControlRoot || strings.HasPrefix(prefix, control.ControlRoot+"/") {
		ctx.JSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: "reading control keys through generic database API is disabled"})
		return
	}
	resp, err := utils.EtcdClient.Get(
		context.Background(),
		prefix,
		clientv3.WithPrefix(),
	)

	if err != nil {
		jsonResp := ginmodel.JsonResp{
			Code:    -1,
			Message: fmt.Sprintf("Get Database Items Error: %s", err.Error()),
		}
		ctx.JSON(http.StatusInternalServerError, jsonResp)
		return
	}

	for _, kv := range resp.Kvs {
		respData[string(kv.Key)] = string(kv.Value)
	}
	jsonResp := ginmodel.JsonResp{
		Code:    0,
		Message: "Success",
		Data:    respData,
	}
	ctx.JSON(http.StatusOK, jsonResp)
}

func UpdateDatabaseItemHandler(ctx *gin.Context) {
	var req ginmodel.UpdateDatabaseItemRequest
	if err := ctx.Bind(&req); err != nil {
		jsonResp := ginmodel.JsonResp{
			Code:    -1,
			Message: fmt.Sprintf("Invalid Request Data: %s", err.Error()),
		}
		ctx.JSON(http.StatusBadRequest, jsonResp)
		return
	}
	if err := ValidateKVWriteKey(req.Key); err != nil {
		ctx.JSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: err.Error()})
		return
	}
	expectedRev, err := expectedModeRevision(ctx)
	if err != nil {
		ctx.JSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: err.Error()})
		return
	}
	var dataCompares []control.Compare
	if req.ModRevision > 0 {
		dataCompares = append(dataCompares, control.ModCompare(req.Key, req.ModRevision))
	}
	ops := []control.Op{control.PutStringOp(req.Key, req.Val)}
	if err := GuardedManualTxn(ctx.Request.Context(), expectedRev, dataCompares, ops); err != nil {
		if errors.Is(err, control.ErrLocked) {
			ctx.JSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: err.Error()})
			return
		}
		ctx.JSON(http.StatusInternalServerError, ginmodel.JsonResp{Code: -1, Message: fmt.Sprintf("Update Database Item Error: %s", err.Error())})
		return
	}
	ctx.JSON(http.StatusOK, ginmodel.JsonResp{Code: 0, Message: "Success"})
}

func DeleteDatabaseItemHandler(ctx *gin.Context) {
	var req ginmodel.DeleteDatabaseItemRequest
	if err := ctx.Bind(&req); err != nil {
		jsonResp := ginmodel.JsonResp{
			Code:    -1,
			Message: fmt.Sprintf("Invalid Request Data: %s", err.Error()),
		}
		ctx.JSON(http.StatusBadRequest, jsonResp)
		return
	}
	if err := ValidateKVPrefix(req.Key); err != nil {
		ctx.JSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: err.Error()})
		return
	}
	expectedRev, err := expectedModeRevision(ctx)
	if err != nil {
		ctx.JSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: err.Error()})
		return
	}
	reqCtx := ctx.Request.Context()
	resp, err := utils.EtcdClient.Get(reqCtx, req.Key, clientv3.WithPrefix())
	if err != nil {
		ctx.JSON(http.StatusInternalServerError, ginmodel.JsonResp{Code: -1, Message: fmt.Sprintf("Delete Database Item Error: %s", err.Error())})
		return
	}
	var compares []control.Compare
	var ops []control.Op
	for _, kv := range resp.Kvs {
		key := string(kv.Key)
		compares = append(compares, control.ModCompare(key, kv.ModRevision))
		ops = append(ops, control.DeleteOp(key))
	}
	if req.ModRevision > 0 {
		compares = append(compares, control.ModCompare(req.Key, req.ModRevision))
	}
	if err := GuardedManualTxn(reqCtx, expectedRev, compares, ops); err != nil {
		if errors.Is(err, control.ErrLocked) {
			ctx.JSON(http.StatusLocked, ginmodel.JsonResp{Code: -1, Message: err.Error()})
			return
		}
		ctx.JSON(http.StatusInternalServerError, ginmodel.JsonResp{Code: -1, Message: fmt.Sprintf("Delete Database Item Error: %s", err.Error())})
		return
	}
	ctx.JSON(http.StatusOK, ginmodel.JsonResp{Code: 0, Message: "Success"})
}
