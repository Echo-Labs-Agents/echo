"""Agents copy in parallel: work is sharded by agent across worker threads, so different agents run at the
same time while one agent's own rebalances never overlap."""
import threading
import time

from keeper.copier import Copier


def bare():
    c = Copier.__new__(Copier)
    Copier.__init__(c, hl=None, chain=None, db=None, feed=None, slippage=0.01, dry_run=True, controls=object())
    return c


def test_agents_run_side_by_side_but_one_agent_never_overlaps():
    c = bare()
    running: dict[int, int] = {}
    peak = {"all": 0, "same": 0}
    lock = threading.Lock()
    done = threading.Event()
    seen = []

    def slow(agent_id, only=None):
        with lock:
            running[agent_id] = running.get(agent_id, 0) + 1
            peak["same"] = max(peak["same"], running[agent_id])
            peak["all"] = max(peak["all"], sum(running.values()))
        time.sleep(0.15)
        with lock:
            running[agent_id] -= 1
            seen.append((agent_id, only))
            if len(seen) == 6:
                done.set()

    c.rebalance = slow
    c.start_workers(4)
    for agent in (1, 2, 3, 4):
        c._enqueue(("coin", agent, "BTC"))
    c._enqueue(("coin", 1, "ETH"))   # same agent, another coin: waits for agent 1's BTC
    c._enqueue(("coin", 1, "SOL"))
    t0 = time.time()
    assert done.wait(3)
    elapsed = time.time() - t0
    assert peak["same"] == 1             # agent 1 never ran twice at once
    assert peak["all"] >= 3              # different agents ran at the same time
    assert elapsed < 0.15 * 6 - 0.2      # faster than doing all six one after another
    assert [x for x in seen if x[0] == 1] == [(1, "BTC"), (1, "ETH"), (1, "SOL")]   # in order


def test_duplicate_work_is_merged_and_routing_is_stable():
    c = bare()
    c._qs = [__import__("queue").Queue() for _ in range(4)]
    c._enqueue(("coin", 7, "BTC"))
    c._enqueue(("coin", 7, "BTC"))      # already waiting: not queued twice
    c._enqueue(("all", 7))
    c._enqueue(("retire", 7))
    assert c._qs[7 % 4].qsize() == 3 and sum(q.qsize() for q in c._qs) == 3


def test_leader_fill_listener_errors_never_block_copying():
    c = bare()
    c.by_leader = {"0xabc": {5}}
    c.leader_listeners = [lambda *_: (_ for _ in ()).throw(RuntimeError("telegram down"))]
    queued = []
    c._enqueue = queued.append
    c._on_leader_fills({"data": {"user": "0xABC", "fills": [{"coin": "ETH", "side": "B", "time": 1}]}})
    assert queued == [("coin", 5, "ETH")]
