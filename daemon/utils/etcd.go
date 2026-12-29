package utils

import (
	"context"
	"fmt"
	"time"

	"NodeDaemon/pkg/control"

	"github.com/sirupsen/logrus"
	clientv3 "go.etcd.io/etcd/client/v3"
)

var EtcdClient *clientv3.Client

func InitEtcdClient(addr string, port int) error {
	cliConfig := clientv3.Config{
		Endpoints: []string{
			fmt.Sprintf("%s:%d", addr, port),
		},
		DialTimeout: time.Second,
	}
	cli, err := clientv3.New(cliConfig)
	if err != nil {
		logrus.Error("Init Etcd Client Err: ", err.Error())
		return err
	}

	EtcdClient = cli
	return nil
}

func CheckEtcdServe() bool {
	if EtcdClient == nil {
		return false
	}
	timeoutCtx, cancel := context.WithTimeout(context.Background(), 2*time.Second)
	defer cancel()
	_, err := EtcdClient.Status(timeoutCtx, EtcdClient.Endpoints()[0])
	return err == nil
}
// CheckManualWriteAllowed verifies the durable control state allows manual
// writes and returns the observed mode revision for guarded transactions.
func CheckManualWriteAllowed(ctx context.Context) (int64, error) {
	if EtcdClient == nil {
		return 0, fmt.Errorf("etcd client is not initialized")
	}
	store := control.NewEtcdStore(EtcdClient)
	modeKV, ok, err := store.Get(ctx, control.ModeKey, 0)
	if err != nil {
		return 0, err
	}
	if !ok {
		return 0, fmt.Errorf("control mode is not initialized")
	}
	if string(modeKV.Value) != "manual" {
		return 0, fmt.Errorf("%w: environment is %s", control.ErrLocked, string(modeKV.Value))
	}
	ownerKV, ownerExists, err := store.Get(ctx, control.OwnerKey, 0)
	if err != nil {
		return 0, err
	}
	if ownerExists && string(ownerKV.Value) != "" {
		return 0, fmt.Errorf("%w: manual mode has an unexpected owner", control.ErrLocked)
	}
	return modeKV.ModRevision, nil
}
