"""Standard 控制器（纯 etcd 版）。

这里只有"这个示例自己的策略"：地面站怎么换星、什么时候断链、参数取多少、容器配置长什么样。
平台协议（键、JSON、建链、地址透传、批量提交）由 opensn SDK 负责。
"""

from datetime import datetime
from typing import Optional

from opensn import Controller, OpenSN
from session import StandardSession

import container_config
from addressing import AddressPool
from config import BANDWIDTH_BPS, LOSS_RATIO, POLAR_THRESHOLD_DEG, STEP_SECOND
from physics import (
    GROUND_STATION,
    SATELLITE,
    distance_m,
    is_cross_plane_polar,
    nearest_satellite,
    position_of,
    propagation_delay_s,
)


def ensure_link_addresses(sn: OpenSN, pool: AddressPool) -> int:
    """给缺少地址的链路分配 /30 地址；控制器首次启动时也要给静态 vlink 补地址。"""
    assigned = 0
    for link in sn.links.list():
        addrs = [dict(a or {}) for a in (link.address_infos or [{}, {}])]
        if addrs[0].get("IPV4") and addrs[1].get("IPV4"):
            continue
        first, second = pool.alloc()
        link.update(address_infos=[{"IPV4": first}, {"IPV4": second}])
        assigned += 1
    return assigned


def setup(sn: OpenSN, pool: Optional[AddressPool] = None) -> int:
    sn.wait_ready()
    sn.emulation.wait_running(True, timeout=60)
    pool = pool or AddressPool(sn)
    assigned = ensure_link_addresses(sn, pool)
    pushed = 0
    for inst in sn.instances.started():
        # 地址可能刚补上，因此总是重推一次配置，确保容器拿到最新链路地址
        inst.push_config(container_config.build(sn, inst))
        pushed += 1
    if hasattr(sn, "flush"):
        sn.flush()
    print(f"平台就绪：{len(sn.nodes.list())} 台机器，{len(sn.instances.started())} 个已启动实例，补链路地址 {assigned} 条，下发配置 {pushed} 份")
    return pushed


def switch_station(sn: OpenSN, station, target, pool: AddressPool):
    """换星策略：复用旧链路的地址；没有旧链路就新分配一对。"""
    old = None
    links = sn.links.of(station)
    if links:
        old = links[0]
    old_peer = None
    if old is not None:
        mine = 0 if old.end_infos[0].instance_id == station.instance_id else 1
        address_infos = [dict(old.address_infos[mine]), dict(old.address_infos[1 - mine])]
        old_peer = sn.instances.get(old.end_infos[1 - mine].instance_id)
        old.remove()
    else:
        first, second = pool.alloc()
        address_infos = [{"IPV4": first}, {"IPV4": second}]
    link = sn.links.create(station, target, address_infos=address_infos)
    # 连接关系变了：给站、新卫星、旧卫星各下发一次配置
    for inst in (station, target, old_peer):
        if inst is not None:
            inst.push_config(container_config.build(sn, inst))
    return link


def step_once(sn: OpenSN, step, pool: AddressPool) -> None:
    positions = {}
    for inst in sn.instances.started():
        positions[inst.instance_id] = position_of(inst, datetime.now())
        step.positions.set(inst, positions[inst.instance_id])

    satellites = [inst for inst in sn.instances.of_type(SATELLITE) if inst.start]
    for station in sn.instances.of_type(GROUND_STATION):
        if not station.start:
            continue
        target = nearest_satellite(station, satellites, positions)
        if target is not None and not station.connected_to(target):
            switch_station(sn, station, target, pool)

    for link in sn.links.active():
        a, b = link.endpoints
        if a.instance_id not in positions or b.instance_id not in positions:
            continue
        delay_s = propagation_delay_s(distance_m(positions[a.instance_id], positions[b.instance_id]))
        link.set(
            connect=not is_cross_plane_polar(link, positions, POLAR_THRESHOLD_DEG),
            delay_s=delay_s,
            bandwidth_bps=BANDWIDTH_BPS,
            loss_ratio=LOSS_RATIO,
        )


def _run_steps(session, pool) -> None:
    for step in session.steps(interval=STEP_SECOND):
        step_once(session, step, pool)


def main(sn=None) -> None:
    """运行 Standard 控制器。

    不传参数时使用新版声明式 SDK 的 StandardSession：首次自动显式初始化 manual 并
    获取 managed:<run> 写入租约，所有修改经本地草稿/差量计划/受控事务提交，正常退出
    显式交还控制权。传入旧 OpenSN 客户端时保留原有手动版兼容路径；传入已配置的
    Controller 时复用它已有的控制会话。
    """
    if sn is None:
        session = StandardSession.from_env()
        session.start()
        normal_exit = False
        try:
            pool = AddressPool(session)
            setup(session, pool)
            _run_steps(session, pool)
            normal_exit = True
        except KeyboardInterrupt:
            normal_exit = True
        finally:
            if normal_exit:
                session.handoff()
            session.close()
        return

    if isinstance(sn, StandardSession):
        session = sn
        if not session._started:
            session.start()
        pool = AddressPool(session)
        setup(session, pool)
        try:
            _run_steps(session, pool)
        finally:
            session.flush()
        return

    if isinstance(sn, Controller):
        session = StandardSession(controller=sn)
        session.start()
        pool = AddressPool(session)
        setup(session, pool)
        try:
            _run_steps(session, pool)
        finally:
            session.flush()
        return

    # 兼容旧 OpenSN 客户端（手动模式或外部已初始化的环境）
    client = sn
    pool = AddressPool(client)
    setup(client, pool)
    try:
        for step in client.steps(interval=STEP_SECOND):
            step_once(client, step, pool)
    finally:
        if sn is None:
            client.close()


if __name__ == "__main__":
    main()
