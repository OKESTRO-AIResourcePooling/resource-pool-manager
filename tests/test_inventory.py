from okestro_pool.inventory import NodeRegistry, NodeState

T0 = 1000.0


def make():
    reg = NodeRegistry(heartbeat_sec=1.0, suspect_after=3, down_after=10)
    a = reg.register("node-a", "192.0.2.11", 4791, {"mem_mib": 1024, "gpu": 2, "npu": 2}, now=T0)
    b = reg.register("node-b", "192.0.2.12", 4791, {"mem_mib": 2048, "gpu": 4}, now=T0)
    return reg, a, b


def test_register_gives_stable_id_and_reregister_keeps_it():
    reg, a, _ = make()
    assert a.node_id.startswith("n-") and len(a.node_id) == 14
    again = reg.register("node-a", "192.0.2.11", 4791, {"mem_mib": 1024, "gpu": 2}, now=T0 + 1)
    assert again.node_id == a.node_id and again.resources == {"mem_mib": 1024, "gpu": 2}
    assert [e["event"] for e in reg.events] == ["register", "register", "re-register"]
    assert NodeRegistry.make_node_id("x", "192.0.2.1", 1) != NodeRegistry.make_node_id("x", "192.0.2.1", 2)


def test_reregister_does_not_raise_free_above_previous():
    reg, a, _ = make()
    assert reg.reserve(a.node_id, "gpu", 1)
    reg.register("node-a", "192.0.2.11", 4791, {"mem_mib": 1024, "gpu": 2, "npu": 2}, now=T0 + 1)
    assert reg.nodes[a.node_id].free["gpu"] == 1


def test_missed_heartbeats_move_up_suspect_down_and_heartbeat_restores():
    reg, a, b = make()
    reg.heartbeat(a.node_id, {"gpu": 1}, now=T0 + 4)
    changed = reg.sweep(now=T0 + 5)
    assert changed == [{"node": b.node_id, "state": "suspect", "missed": 5}]
    assert reg.nodes[a.node_id].state == NodeState.UP and reg.nodes[a.node_id].free["gpu"] == 1
    changed = {c["node"]: c["state"] for c in reg.sweep(now=T0 + 12)}
    assert changed == {a.node_id: "suspect", b.node_id: "down"}
    assert reg.nodes[b.node_id].state == NodeState.DOWN
    reg.heartbeat(b.node_id, now=T0 + 13)
    assert reg.nodes[b.node_id].state == NodeState.UP
    assert reg.events[-1]["event"] == "down->up"


def test_sweep_never_promotes_without_heartbeat():
    reg, _, b = make()
    reg.sweep(now=T0 + 4)
    assert reg.nodes[b.node_id].state == NodeState.SUSPECT
    assert reg.sweep(now=T0 + 4.5) == []


def test_status_counts_only_up_nodes_in_totals():
    reg, a, b = make()
    reg.heartbeat(a.node_id, now=T0 + 11)
    reg.sweep(now=T0 + 11)
    st = reg.status()
    assert st["counts"] == {"up": 1, "suspect": 0, "down": 1}
    assert st["total"] == {"mem_mib": 1024, "gpu": 2, "npu": 2}
    assert [n.name for n in reg.available("gpu", 2)] == ["node-a"]


def test_reserve_release_and_endpoint():
    reg, _, b = make()
    assert reg.reserve(b.node_id, "gpu", 3)
    assert not reg.reserve(b.node_id, "gpu", 2)
    reg.release(b.node_id, "gpu", 10)
    assert reg.nodes[b.node_id].free["gpu"] == 4
    assert reg.endpoint(b.node_id) == {"node_id": b.node_id, "node_ip": "192.0.2.12", "rdma_port": 4791}
