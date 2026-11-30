from okestro_pool.inventory import NodeRegistry
from okestro_pool.scheduler import DEFAULT_WEIGHTS, NodeView, PlacementRequest, WeightedScheduler, node_view


def nodes():
    return [NodeView("a", "up", 32, 64, 200000, 256000, {"gpu": 2}, {"gpu": 4}, 2, True, {"zone": "z1"}, True, True, 1),
            NodeView("b", "up", 60, 64, 250000, 256000, {"gpu": 4}, {"gpu": 4}, 1, True, {"zone": "z1"}, False, False, 0),
            NodeView("c", "down", 64, 64, 256000, 256000, {"gpu": 4}, {"gpu": 4}, 2, True, {}, True, True, 0),
            NodeView("d", "up", 64, 64, 256000, 256000, {"npu": 4}, {"npu": 4}, 2, True, {}, True, True, 0)]


def test_rank_prefers_numa_and_pcie_local_node_for_rdma_accel_request():
    ranked = WeightedScheduler().rank(nodes(), PlacementRequest("t1", cpu=8, mem_mib=65536, accel=2, accel_kind="gpu", rdma=True))
    assert [r.node_id for r in ranked if r.feasible] == ["a", "b"]
    assert ranked[0].breakdown["numa"] == 1.0 and ranked[0].breakdown["pcie"] == 1.0
    assert {r.node_id: r.reason for r in ranked if not r.feasible} == {"c": "state down", "d": "gpu"}


def test_score_is_explained_by_weighted_breakdown():
    s = WeightedScheduler()
    sc = s.score(nodes()[0], PlacementRequest("t", accel=2, rdma=True))
    assert abs(sc.score - round(sum(DEFAULT_WEIGHTS[k] * v for k, v in sc.breakdown.items()), 4)) < 1e-3
    assert sc.breakdown["accel"] == 1.0      # 남는 가속기가 0 이면 가산: 단편화를 줄인다


def test_filters_and_label_selection():
    s = WeightedScheduler()
    assert s.select(nodes(), PlacementRequest("t", accel=8)) is None
    assert s.select(nodes(), PlacementRequest("t", labels={"zone": "z1"}, cpu=40)).node_id == "b"
    assert s.select(nodes(), PlacementRequest("t", accel=1, accel_kind="npu")).node_id == "d"


def test_affinity_and_weight_override_change_choice():
    req = PlacementRequest("t", cpu=1, affinity_nodes=["d"])
    assert WeightedScheduler({"affinity": 10.0}).select(nodes(), req).node_id == "d"


def test_ties_are_broken_by_node_id():
    two = [NodeView("y", "up", 8, 8, 8, 8, {}, {}), NodeView("x", "up", 8, 8, 8, 8, {}, {})]
    assert [r.node_id for r in WeightedScheduler().rank(two, PlacementRequest("t"))] == ["x", "y"]


def test_node_view_from_inventory():
    reg = NodeRegistry()
    info = reg.register("node-a", "192.0.2.11", 4791, {"cpu": 64, "mem_mib": 262144, "gpu": 4, "rdma_port": 2}, labels={"zone": "z1"}, now=1.0)
    reg.reserve(info.node_id, "gpu", 1)
    v = node_view(info, {"numa_local_accel_nic": True})
    assert v.state == "up" and v.accel_free == {"gpu": 3} and v.accel_total == {"gpu": 4}
    assert v.rdma_ports_free == 2 and v.numa_local_accel_nic and not v.pcie_same_root and v.labels == {"zone": "z1"}
    assert WeightedScheduler().select([v], PlacementRequest("t", accel=3, rdma=True)).node_id == info.node_id
