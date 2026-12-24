"""Integration tests for swarm board, fenced leases, standing members, facts, and tools."""

from __future__ import annotations

import asyncio
import json

import pytest

from kohakuterrarium.terrarium.orchestration import (
    AdminControls,
    AdminOverrideError,
    BoardMember,
    BoardRateLimitError,
    FactVerdict,
    FenceLostError,
    FileBoardStore,
    MemberKilledError,
    MemberState,
    MemoryBoardStore,
    MessageKind,
    OrchestrationError,
    OwnershipError,
    StandingMemberRunner,
    SwarmManager,
    TaskNotReadyError,
    TaskState,
    orchestration_tools,
)


async def test_board_mentions_cursors_wait_and_rate_limit():
    board = MemoryBoardStore("alpha", rate_limit_per_min=5)
    board.set_coordinator("coordinator")
    board.add_member(BoardMember(name="scout-1"))
    board.add_member(BoardMember(name="scout-2"))
    board.add_member(BoardMember(name="verifier"))

    waiter = asyncio.create_task(
        board.wait_for_messages("verifier", mentions_only=True, timeout_s=5.0)
    )
    await asyncio.sleep(0.02)

    # Prefix mention @scout wakes both scout-1 and scout-2 across channels.
    board.post(
        "coordinator", MessageKind.DECISION, "@scout check endpoints", channel="ops"
    )
    board.post(
        "coordinator", MessageKind.REVIEW, "@verifier inspect finding #1", channel="ops"
    )

    woken = await waiter
    assert len(woken) == 1
    assert woken[0].kind == MessageKind.REVIEW
    assert "verifier" in woken[0].mentions

    s1_msgs = board.read("scout-1")
    s2_msgs = board.read("scout-2")
    assert len(s1_msgs) == 1
    assert len(s2_msgs) == 1
    assert board.unread_count("scout-1") == 0

    # Rate limit triggers at 6th post within window.
    board.post("coordinator", MessageKind.FYI, "msg 3")
    board.post("coordinator", MessageKind.FYI, "msg 4")
    board.post("coordinator", MessageKind.FYI, "msg 5")
    with pytest.raises(BoardRateLimitError):
        board.post("coordinator", MessageKind.FYI, "msg 6")


async def test_file_board_persistence_fenced_leases_and_reaping(tmp_path):
    store_dir = tmp_path / "swarm-board"
    board = FileBoardStore(store_dir, swarm_id="persist-1")
    board.set_coordinator("coordinator")
    board.add_member(BoardMember(name="w1"))
    board.add_member(BoardMember(name="w2"))

    t1 = board.make_task(
        "Scan API",
        "Inspect /v1/health",
        labels=["web", "machine:m1"],
        idempotency_key="scan-api-1",
    )
    # Idempotency prevents duplicate tasks.
    t1_dup = board.make_task(
        "Scan API", "Inspect /v1/health", idempotency_key="scan-api-1"
    )
    assert t1_dup.task_id == t1.task_id

    # match_all_labels requires both labels.
    with pytest.raises(TaskNotReadyError):
        board.claim_task("w1", labels=["web", "machine:m2"], match_all_labels=True)

    claimed = board.claim_task(
        "w1", labels=["web", "machine:m1"], match_all_labels=True, ttl_s=10.0, now=100.0
    )
    assert claimed.fence == 1
    board.checkpoint_note(
        claimed.task_id, "w1", claimed.fence, "found 2 routes", ttl_s=10.0, now=105.0
    )

    # After TTL expires, reaping returns task to READY and w2 gets fence 2.
    reaped = board.reap_expired_leases(now=120.0)
    assert reaped == [claimed.task_id]
    claimed_by_w2 = board.claim_task("w2", labels=["web"], ttl_s=30.0, now=121.0)
    assert claimed_by_w2.fence == 2

    # Stale writer w1 with fence 1 is fenced out.
    with pytest.raises(FenceLostError):
        board.complete_task(claimed.task_id, "w1", 1, "stale result", now=122.0)

    board.complete_task(claimed.task_id, "w2", 2, "verified routes", now=123.0)

    # Reload from disk and verify durable state.
    reloaded = FileBoardStore(store_dir)
    loaded_task = reloaded.get_task(claimed.task_id)
    assert loaded_task.state == TaskState.DONE
    assert loaded_task.result == "verified routes"
    assert loaded_task.notes == ["found 2 routes"]


async def test_facts_independent_witness_and_fleet_invites():
    board = MemoryBoardStore("facts")
    board.set_coordinator("coordinator")
    invite = board.create_invite("remote-1", created_by="coordinator")
    joined = board.redeem_invite(invite.code)
    assert joined.name == "remote-1"

    # 1-use invite cannot be reused.
    with pytest.raises(OrchestrationError):
        board.redeem_invite(invite.code)

    board.add_member(BoardMember(name="witness-1"))
    fact = board.assert_fact(
        "remote-1", "service:auth", "has_cors_wildcard", True, evidence="OPTIONS /login"
    )
    # Author cannot verify own fact.
    with pytest.raises(OwnershipError):
        board.verify_fact(fact.fact_id, "remote-1", FactVerdict.VERIFIED)

    verified = board.verify_fact(
        fact.fact_id, "witness-1", FactVerdict.VERIFIED, notes="reproduced cleanly"
    )
    assert verified.verdict == FactVerdict.VERIFIED
    assert len(board.query_facts(subject="service:auth", verified_only=True)) == 1


async def test_swarm_manager_sharding_ownership_model_switch_and_non_cascading_kill():
    board = MemoryBoardStore("team")
    admin = AdminControls()
    swarm = SwarmManager(board, admin=admin)

    swarm.set_title("coordinator", "Auth Audit")
    with pytest.raises(OwnershipError):
        swarm.set_title("nobody", "Hijack")

    workers = await swarm.add_worker(
        "coordinator",
        "audit",
        "Inspect module",
        tasks=["auth", "billing"],
        model="flash",
    )
    assert [w.name for w in workers] == ["audit-1", "audit-2"]

    # Worker spawns a helper; helper survives if parent worker is killed (non-cascading).
    helpers = await swarm.add_worker("audit-1", "helper-1", "Read logs")
    assert helpers[0].owner == "audit-1"

    # Worker cannot kill sibling owned by coordinator.
    with pytest.raises(OwnershipError):
        await swarm.kill_worker("audit-1", "audit-2")

    # Model switch refuses mid-turn WORKING member, succeeds when WAITING.
    swarm.set_member_state("audit-2", MemberState.WORKING)
    with pytest.raises(OrchestrationError):
        await swarm.switch_model("coordinator", "audit-2", "pro")
    swarm.set_member_state("audit-2", MemberState.WAITING)

    swarm.record_quota_exhausted("pro")
    with pytest.raises(OrchestrationError):
        await swarm.switch_model("coordinator", "audit-2", "pro")
    swarm.clear_quota_exhausted("pro")

    updated = await swarm.switch_model("coordinator", "audit", "pro", reason="upgrade")
    assert {m.name for m in updated} == {"audit-1", "audit-2"}
    assert all(m.model == "pro" for m in updated)

    # Kill audit-1: non-cascading, so helper-1 remains alive!
    await swarm.kill_worker("coordinator", "audit-1")
    assert board.is_killed("audit-1")
    assert not board.is_killed("helper-1")
    with pytest.raises(MemberKilledError):
        await swarm.add_worker("audit-1", "ghost", "should fail")

    # Admin override blocks spawning.
    admin.local_agents_disabled = True
    with pytest.raises(AdminOverrideError):
        await swarm.add_worker("coordinator", "blocked-w", "nope")


async def test_standing_member_runner_preemption_block_and_tools():
    board = MemoryBoardStore("fleet")
    swarm = SwarmManager(board)
    await swarm.add_worker("coordinator", "worker-a", "Stand by")

    # Empty final answer triggers failure -> 3 consecutive failures auto-BLOCK task.
    task = board.make_task("Hard job", "Solve X", labels=["gpu"], max_failures=3)
    seen_prompts: list[str] = []

    async def failing_worker(_t, prompt: str) -> str:
        seen_prompts.append(prompt)
        return "   "  # Empty final answer must NOT settle as DONE!

    runner = StandingMemberRunner(
        board, "worker-a", failing_worker, labels=["gpu"], lease_ttl_s=2.0
    )
    for _ in range(3):
        await runner.run_once()

    after = board.get_task(task.task_id)
    assert after.state == TaskState.BLOCKED
    assert after.failure_count == 3
    # Second and third attempts received prior handoff notes!
    assert "[Prior handoff notes]" in seen_prompts[1]

    # Lead unblocks with resolution note, then a succeeding worker completes it.
    board.unblock_task(task.task_id, resolution="use fallback dataset")
    good_runner = StandingMemberRunner(
        board,
        "worker-a",
        lambda _t, p: asyncio.sleep(0, result=f"done:{len(p)}"),
        labels=["gpu"],
    )
    completed = await good_runner.run_once()
    assert completed is not None
    assert completed.state == TaskState.DONE
    assert completed.result.startswith("done:")

    # Exercise all 6 agent-facing orchestration tools.
    tools = {t.tool_name: t for t in orchestration_tools(swarm, "coordinator")}
    assert set(tools) == {
        "swarm_manage",
        "board_post",
        "board_read",
        "swarm_wait",
        "board_task",
        "board_fact",
    }
    status_res = await tools["swarm_manage"].execute({"action": "status"})
    assert not status_res.error
    assert len(json.loads(status_res.output)["members"]) >= 2

    fact_res = await tools["board_fact"].execute(
        {"action": "assert", "subject": "db", "predicate": "version", "value": "16"}
    )
    assert not fact_res.error
    fact_id = json.loads(fact_res.output)["fact_id"]
    query_res = await tools["board_fact"].execute({"action": "query", "subject": "db"})
    assert json.loads(query_res.output)["facts"][0]["fact_id"] == fact_id
