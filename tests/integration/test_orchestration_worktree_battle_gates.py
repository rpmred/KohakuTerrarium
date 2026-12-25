"""Integration tests for Git Worktrees, Battle Mode, Plan-Execute, and Dual Witness Gates."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path

import pytest

from kohakuterrarium.compose import battle, pure
from kohakuterrarium.terrarium.orchestration import (
    ArmStatus,
    BattleArmSpec,
    BattleConfig,
    BattleEndType,
    BattleRunner,
    GateDecision,
    MergeStrategy,
    OrchestrationError,
    OwnershipError,
    PlanExecutor,
    PlanMode,
    PlanState,
    ReviewVerdict,
    WitnessGateEngine,
    WorkspaceMode,
    WorktreeManager,
)


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    (repo_dir / "app.txt").write_text("v0\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


async def test_worktree_provision_diff_promote_and_cleanup(tmp_path):
    repo = tmp_path / "repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo, worktrees_dir=tmp_path / "wts")

    wt = await mgr.provision("worker-1", mode=WorkspaceMode.BRANCH)
    assert wt.path.exists()
    assert wt.branch.startswith("kt-orch/worker-1-")

    (wt.path / "feature.txt").write_text(
        "hello from isolated worktree\n", encoding="utf-8"
    )
    changed = await mgr.changed_files(wt)
    assert "feature.txt" in changed

    h1 = await mgr.tree_hash(wt)
    (wt.path / "feature.txt").write_text("hello updated\n", encoding="utf-8")
    h2 = await mgr.tree_hash(wt)
    assert h1 != h2

    merge = await mgr.promote(wt, strategy=MergeStrategy.SAFE_MERGE)
    assert merge.promoted is True
    assert (repo / "feature.txt").read_text(encoding="utf-8") == "hello updated\n"

    await mgr.cleanup(wt)
    assert not wt.path.exists()


async def test_battle_mode_parallel_worktrees_elimination_and_promotion(tmp_path):
    repo = tmp_path / "battle-repo"
    _init_git_repo(repo)
    mgr = WorktreeManager(repo, worktrees_dir=tmp_path / "battle-wts")
    runner = BattleRunner(
        worktrees=mgr,
        config=BattleConfig(
            merge_strategy=MergeStrategy.SAFE_MERGE, cleanup_losers=True
        ),
    )

    async def arm_fast(wt):
        assert wt is not None
        (wt.path / "solution.txt").write_text("winner-fast\n", encoding="utf-8")
        return {"quality": 95}

    async def arm_slow(wt):
        assert wt is not None
        (wt.path / "solution.txt").write_text("loser-slow\n", encoding="utf-8")
        await asyncio.sleep(5.0)
        return {"quality": 40}

    arms = await runner.start(
        [
            BattleArmSpec(name="fast", runner=arm_fast, model="pro"),
            BattleArmSpec(name="slow", runner=arm_slow, model="flash"),
        ]
    )
    # Cannot end while an arm is still running unless forced.
    with pytest.raises(OrchestrationError, match="TRAJECTORY_RUNNING"):
        await runner.end(winner_arm_id=arms[0].arm_id)

    await runner.eliminate_arm(arms[1].arm_id, reason="too slow")
    await runner.wait_all()
    assert arms[1].status == ArmStatus.ELIMINATED
    assert arms[0].status == ArmStatus.COMPLETED

    outcome = await runner.end(
        winner_arm_id=arms[0].arm_id, end_type=BattleEndType.WINNER
    )
    assert outcome.end_type == BattleEndType.WINNER
    assert outcome.merge_result is not None and outcome.merge_result.promoted
    assert (repo / "solution.txt").read_text(encoding="utf-8") == "winner-fast\n"
    # All worktrees cleaned up after battle end.
    assert mgr.list_handles() == []


async def test_compose_battle_combinator():
    c1 = pure(lambda x: x + 1)
    c2 = pure(lambda x: x * 10)

    def judge(survivors):
        best = max(survivors, key=lambda a: a.result)
        return best.arm_id, {a.arm_id: float(a.result) for a in survivors}

    arena = battle(("plus1", c1), ("times10", c2), judge=judge)
    outcome = await arena(5)
    assert outcome.end_type == BattleEndType.WINNER
    assert outcome.winner is not None
    assert outcome.winner.name == "times10"
    assert outcome.winner.result == 50
    assert outcome.winner.score == 50.0


async def test_plan_executor_and_dual_witness_gate_same_tree_invariant(tmp_path):
    executor = PlanExecutor(
        gate=lambda plan: GateDecision(
            allowed=bool(plan.get("steps")), reason="plan must have steps"
        )
    )
    executor.enter_plan_mode({"steps": []})
    assert executor.mode == PlanMode.ON
    blocked = executor.exit_plan_mode()
    assert not blocked.allowed
    assert executor.state == PlanState.BLOCKED

    executor.enter_plan_mode({"steps": ["implement", "verify"]})
    allowed = executor.exit_plan_mode()
    assert allowed.allowed
    assert executor.state == PlanState.EXECUTING

    executor.handoff("impl-1", "write patch")
    assert executor.state == PlanState.WAITING_FOR_SUBAGENT
    executor.handback("impl-1", "patch applied")
    assert executor.state == PlanState.EXECUTING

    # Dual witness gate with real subprocess check + independent witness.
    gate = WitnessGateEngine(author="impl-1", min_witnesses=1)
    tree_v1 = "sha256-tree-v1"
    att = await gate.run_command_check(
        "unit-check",
        ["python3", "-c", "print('ok')"],
        cwd=str(tmp_path),
        tree_hash=tree_v1,
    )
    assert att.passed and att.exit_code == 0

    # Author cannot certify own work!
    with pytest.raises(OwnershipError):
        gate.record_witness_review("impl-1", ReviewVerdict.APPROVED, tree_hash=tree_v1)

    # Without witness approval, Gate 2 fails.
    pre = gate.evaluate(tree_v1, required_checks=["unit-check"])
    assert not pre.passed

    gate.record_witness_review(
        "auditor-1", ReviewVerdict.APPROVED, tree_hash=tree_v1, notes="clean diff"
    )
    ok = gate.evaluate(tree_v1, required_checks=["unit-check"])
    assert ok.passed

    # Tree drift invalidates both Gate 1 and Gate 2!
    drifted = gate.evaluate("sha256-tree-v2", required_checks=["unit-check"])
    assert not drifted.passed
    assert len(drifted.blocking_reasons) == 2
