package data

import (
	"encoding/json"
	"os"
	"satellite/config"
	"satellite/model"
	"sync"
	"time"

	"github.com/sirupsen/logrus"
)

var TopoInfo model.TopoInfo
var topoInfoMu sync.RWMutex

func SetTopoInfo(info model.TopoInfo) {
	topoInfoMu.Lock()
	TopoInfo = info
	topoInfoMu.Unlock()
}

func GetTopoInfo() model.TopoInfo {
	topoInfoMu.RLock()
	info := TopoInfo
	topoInfoMu.RUnlock()
	return info
}

func InitTopoInfoData() {
	for {
		fd, err := os.Open(config.TopoInfoPath)
		if err != nil {
			logrus.Errorf("Open Topo Infomation File Error: %s", err.Error())
			time.Sleep(time.Second)
			continue
		}
		var info model.TopoInfo
		err = json.NewDecoder(fd).Decode(&info)
		fd.Close()
		if err != nil {
			logrus.Errorf("Decode Json Topo Infomation Error: %s", err.Error())
			time.Sleep(time.Second)
			continue
		}
		SetTopoInfo(info)
		return
	}
}
