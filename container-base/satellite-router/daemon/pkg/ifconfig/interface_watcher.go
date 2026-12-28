package ifconfig

import (
	"satellite/data"
	"satellite/model"
	"satellite/pkg/frr"
	"time"

	"github.com/sirupsen/logrus"
	"github.com/vishvananda/netlink"
)

const checkGap = 500 * time.Millisecond

var linkReadymap = make(map[string]bool)

func InitInterfaceWatcher() {
	go InterfaceWatcher()
}

func InterfaceWatcher() {
	for {
		links, err := netlink.LinkList()
		if err != nil {
			logrus.Errorf("Get Link List Error: %s", err.Error())
			continue
		}
		topo := data.GetTopoInfo()
		for _, link := range links {
			name := link.Attrs().Name
			if linkReadymap[name] {
				continue
			} else if topoInfo, ok := topo.LinkInfos[name]; ok {
				if topoInfo == nil {
					continue
				}
				err = SetInterfaceIP(name, topoInfo.V4Addr)
				if err != nil {
					logrus.Errorf("Set Addr %s to %s Error: %s", topoInfo.V4Addr, name, err.Error())
					continue
				}
				if endInfo, ok := topo.EndInfos[name]; ok && endInfo != nil && endInfo.Type == "Satellite" {
					frr.InitConfigBatch([]*model.LinkInfo{topoInfo})
				}
				logrus.Infof("Init Interface %s Success.", name)
				linkReadymap[name] = true
			} else {
				linkReadymap[name] = false
			}
		}
		time.Sleep(checkGap)
	}
}
