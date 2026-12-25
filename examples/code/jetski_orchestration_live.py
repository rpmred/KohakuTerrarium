"""Live end-to-end multi-agent app exercising EVERY new Jetski orchestration surface with a real LLM.

Run:
    .venv/bin/python examples/code/jetski_orchestration_live.py

Loads API keys from environment or ``~/.env`` (prefers ``OPENAI_API_KEY`` with
``gpt-4o-mini``, falling back to ``gemini`` via Google's OpenAI-compatible endpoint).
"""

from __future__ import annotations

import asyncio
import json
import os
import plistlib
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import httpx
from dotenv import dotenv_values
from fastapi import FastAPI

from kohakuterrarium import Agent
from kohakuterrarium.api.routes.orchestration import (
    router as orchestration_router,
    well_known_router,
)
from kohakuterrarium.builtins.plugins.board_sync import (
    BoardSyncPlugin,
    clone_agent_history,
)
from kohakuterrarium.builtins.plugins.policy_guardian import (
    PolicyGuardianPlugin,
    make_llm_judge,
)
from kohakuterrarium.cli.commands import build_parser
from kohakuterrarium.cli.swarm import swarm_cli
from kohakuterrarium.compose import battle, pure
from kohakuterrarium.core.config.types import AgentConfig
from kohakuterrarium.llm.openai.provider import OpenAIProvider
from kohakuterrarium.modules.plugin.base import PluginBlockError
from kohakuterrarium.terrarium.orchestration import (
    AbbBoardStore,
    AdminControls,
    BattleArmSpec,
    BattleConfig,
    BattleRunner,
    BoardMember,
    FactVerdict,
    FileBoardStore,
    GatewayPolicy,
    GateDecision,
    MergeStrategy,
    MessageKind,
    ModelTier,
    OrchestratorCheckpoint,
    PlanExecutor,
    ReviewVerdict,
    RollbackToolRegistry,
    StandingMemberRunner,
    SwarmManager,
    TieredModelConfig,
    UcpCheckoutOrchestrator,
    WitnessGateEngine,
    WorkspaceMode,
    WorktreeManager,
    orchestration_tools,
    verify_signed_card,
)


def make_real_llm(*, temperature: float = 0.2, max_tokens: int = 800) -> OpenAIProvider:
    """Create a real OpenAIProvider from env or ``~/.env``."""
    env_vals = dotenv_values(Path.home() / ".env")
    openai_key = os.environ.get("OPENAI_API_KEY") or env_vals.get("OPENAI_API_KEY")
    if openai_key:
        return OpenAIProvider(
            api_key=openai_key,
            model="gpt-4o-mini",
            temperature=temperature,
            max_tokens=max_tokens,
        )
    gemini_key = env_vals.get("gemini") or env_vals.get("GEMINI_API_KEY")
    if gemini_key:
        return OpenAIProvider(
            api_key=gemini_key,
            model="gemini-2.5-flash",
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            temperature=temperature,
            max_tokens=max_tokens,
        )
    raise RuntimeError("No OPENAI_API_KEY or ~/.env gemini key found")


def init_buggy_repo(repo_dir: Path) -> None:
    """Create a real git repository with a deliberate pricing bug and failing test."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init", "-b", "main"], cwd=repo_dir, check=True, capture_output=True
    )
    subprocess.run(
        ["git", "config", "user.name", "Demo Bot"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "config", "user.email", "demo@local"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )

    (repo_dir / "pricing.py").write_text(
        '''"""Checkout pricing calculator."""


def compute_total_cents(unit_cents: int, qty: int, discount_pct: float = 0.0, tax_pct: float = 0.0) -> int:
    # BUG: applies tax before discount and forgets to clamp negative discounts.
    subtotal = unit_cents * qty
    taxed = subtotal * (1.0 + tax_pct / 100.0)
    return int(round(taxed - subtotal * (discount_pct / 100.0)))
''',
        encoding="utf-8",
    )
    (repo_dir / "test_pricing.py").write_text(
        """from pricing import compute_total_cents


def test_discount_applied_before_tax():
    # 1000 * 2 = 2000; 10% discount -> 1800; 10% tax -> 1980
    assert compute_total_cents(1000, 2, discount_pct=10.0, tax_pct=10.0) == 1980


def test_discount_clamped_zero_to_hundred():
    assert compute_total_cents(500, 1, discount_pct=-20.0, tax_pct=0.0) == 500
    assert compute_total_cents(500, 1, discount_pct=150.0, tax_pct=10.0) == 0
""",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "-A"], cwd=repo_dir, check=True, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial buggy pricing"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
    )


def extract_python_code(text: str) -> str:
    match = re.search(r"```(?:python)?\n(.*?)```", text, re.DOTALL)
    return match.group(1).strip() + "\n" if match else text.strip() + "\n"


async def run_live_demo() -> dict[str, Any]:
    report: dict[str, Any] = {}
    with tempfile.TemporaryDirectory(prefix="kt-jetski-live-") as tmp:
        root = Path(tmp)
        repo_dir = root / "repo"
        board_dir = root / "board"
        init_buggy_repo(repo_dir)

        # 1. FileBoardStore + AdminControls + WorktreeManager + SwarmManager
        admin = AdminControls(
            admin_file_sets_models=True,
            tiered_models=TieredModelConfig(
                flash_lite="gpt-4o-mini", flash="gpt-4o-mini", pro="gpt-4o-mini"
            ),
            gateway=GatewayPolicy(enabled=False),
            url_blocklist=["evil.example"],
            max_global_tokens=200_000,
        )
        applied_cfg = admin.apply_to_llm_config(
            {}, requested_tier="inherit", parent_tier=ModelTier.FLASH
        )
        board = FileBoardStore(board_dir, swarm_id="live-demo")
        worktrees = WorktreeManager(repo_dir, worktrees_dir=root / "worktrees")
        swarm = SwarmManager(
            board, coordinator="coordinator", worktrees=worktrees, admin=admin
        )
        swarm.set_title("coordinator", "Live Multi-Agent Pricing Fix & UCP Audit")

        # Spawn sharded workers + exercise model switch + quota + non-cascading kill
        scouts = await swarm.add_worker(
            "coordinator",
            "scout",
            "Audit pricing.py",
            tasks=["discounts", "tax"],
            model="flash",
        )
        helper = await swarm.add_worker("scout-1", "helper-1", "Assist scout-1")
        await swarm.switch_model(
            "coordinator", "scout-2", "pro", reason="deeper review"
        )
        await swarm.kill_worker("coordinator", "scout-2")
        assert board.is_killed("scout-2") and not board.is_killed("helper-1")
        report["swarm_setup"] = {
            "scouts": [s.name for s in scouts],
            "helper_survived_sibling_kill": not board.is_killed(helper[0].name),
            "admin_pinned_model": applied_cfg["model"],
        }

        # 2. Real KT Agents wired with orchestration_tools + BoardSyncPlugin + PolicyGuardianPlugin
        llm_coord = make_real_llm()
        llm_scout = make_real_llm()
        llm_judge_provider = make_real_llm(temperature=0.0, max_tokens=20)
        guardian = PolicyGuardianPlugin(
            fail_closed_budget=100,
            judge=make_llm_judge(llm_judge_provider),
            admin=admin,
            workspace_root=repo_dir,
        )

        # Verify PolicyGuardian deterministic hard-deny + real LLM judge escalation
        hard_denied = False
        try:
            await guardian.pre_tool_execute(
                {"command": "sudo rm -rf /"}, tool_name="bash"
            )
        except PluginBlockError:
            hard_denied = True
        judge_verdict = await guardian.evaluate_tool(
            "bash", {"command": "rm -rf /tmp/scratch_cache"}
        )
        report["policy_guardian"] = {
            "sudo_hard_denied": hard_denied,
            "real_llm_judge_escalated": judge_verdict.escalated,
            "real_llm_judge_allowed": judge_verdict.allowed,
            "real_llm_judge_reason": judge_verdict.reason,
        }

        coord_sync = BoardSyncPlugin(board, "coordinator", is_coordinator=True)
        scout_sync = BoardSyncPlugin(board, "scout-1", is_coordinator=False)

        coord_agent = await Agent.build(
            AgentConfig(
                name="coordinator",
                system_prompt=(
                    "You are the swarm coordinator. Use board_post to post a short decision "
                    "mentioning @scout-1, and use board_task(action='create') to create one "
                    "task titled 'Verify pricing fix' with labels ['qa']. Keep answers brief."
                ),
            ),
            llm=llm_coord,
            pwd=str(repo_dir),
            io="headless",
            tools=orchestration_tools(swarm, "coordinator"),
            plugins=[coord_sync, guardian],
        )
        scout_agent = await Agent.build(
            AgentConfig(
                name="scout-1",
                system_prompt=(
                    "You are scout-1. First call board_read to read unread messages, then call "
                    "board_fact(action='assert') with subject='pricing.py', predicate='bug', "
                    "value='tax_applied_before_discount'. Reply concisely."
                ),
            ),
            llm=llm_scout,
            pwd=str(repo_dir),
            io="headless",
            tools=orchestration_tools(swarm, "scout-1"),
            plugins=[scout_sync, guardian],
        )

        await coord_agent.start()
        await scout_agent.start()
        try:
            coord_res = await coord_agent.run(
                "Post a decision mentioning @scout-1 to inspect pricing.py, and create one board task for QA.",
                timeout=90,
            )
            # Trigger BoardSyncPlugin slip check on scout-1 before its turn
            scout_unread_before = board.unread_count("scout-1")
            scout_res = await scout_agent.run(
                "Read the board and record the pricing.py bug fact.", timeout=90
            )
            cloned_msgs = clone_agent_history(coord_agent, scout_agent)
            report["live_agents"] = {
                "coordinator_status": coord_res.status,
                "coordinator_tool_calls": len(coord_res.tool_calls),
                "scout_unread_before": scout_unread_before,
                "scout_status": scout_res.status,
                "scout_tool_calls": len(scout_res.tool_calls),
                "facts_asserted": len(board.query_facts()),
                "cloned_history_messages": cloned_msgs,
            }
        finally:
            await coord_agent.stop()
            await scout_agent.stop()

        # Verify independent witness on asserted fact (if scout asserted one)
        facts = board.query_facts()
        if facts:
            board.verify_fact(
                facts[0].fact_id,
                "coordinator",
                FactVerdict.VERIFIED,
                notes="confirmed in test_pricing.py",
            )

        # 3. Real LLM Battle Mode in isolated git worktrees
        buggy_src = (repo_dir / "pricing.py").read_text(encoding="utf-8")
        test_src = (repo_dir / "test_pricing.py").read_text(encoding="utf-8")
        battle_llm = make_real_llm(temperature=0.3)

        async def _make_arm_runner(style_hint: str):
            async def _run(wt):
                assert wt is not None
                resp = await battle_llm.chat_complete(
                    [
                        {
                            "role": "system",
                            "content": f"Return ONLY valid Python code for pricing.py in a ```python block. Style: {style_hint}",
                        },
                        {
                            "role": "user",
                            "content": f"Fix pricing.py so all tests pass.\n\nCurrent pricing.py:\n{buggy_src}\n\nTests:\n{test_src}",
                        },
                    ]
                )
                fixed_code = extract_python_code(resp.content)
                (wt.path / "pricing.py").write_text(fixed_code, encoding="utf-8")
                proc = await asyncio.create_subprocess_exec(
                    ".venv/bin/pytest",
                    "-q",
                    str(wt.path / "test_pricing.py"),
                    cwd=str(Path(__file__).resolve().parents[2]),
                    env={**os.environ, "PYTHONPATH": str(wt.path)},
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                out_b, _ = await proc.communicate()
                return {
                    "passed": proc.returncode == 0,
                    "pytest_out": out_b.decode("utf-8", errors="replace").strip(),
                }

            return _run

        async def _battle_judge(survivors):
            scores = {
                a.arm_id: (100.0 if a.result["passed"] else 10.0) for a in survivors
            }
            best = max(survivors, key=lambda a: scores[a.arm_id])
            return best.arm_id, scores

        battle_runner = BattleRunner(
            worktrees=worktrees,
            config=BattleConfig(
                merge_strategy=MergeStrategy.SAFE_MERGE, cleanup_losers=True
            ),
        )
        outcome = await battle_runner.run(
            [
                BattleArmSpec(
                    name="clean-clamp",
                    runner=await _make_arm_runner("explicit step-by-step clamping"),
                    model="gpt-4o-mini",
                    workspace_mode=WorkspaceMode.BRANCH,
                ),
                BattleArmSpec(
                    name="concise",
                    runner=await _make_arm_runner("concise idiomatic Python"),
                    model="gpt-4o-mini",
                    workspace_mode=WorkspaceMode.BRANCH,
                ),
            ],
            judge=_battle_judge,
        )
        report["battle_mode"] = {
            "end_type": outcome.end_type.value,
            "winner": outcome.winner.name if outcome.winner else None,
            "winner_score": outcome.winner.score if outcome.winner else 0.0,
            "promoted": bool(outcome.merge_result and outcome.merge_result.promoted),
            "remaining_worktrees": len(worktrees.list_handles()),
        }

        # Quick compose.battle sanity check
        arena_out = await battle(
            ("a", pure(lambda x: x + 2)), ("b", pure(lambda x: x * 3))
        )(7)
        report["compose_battle_winner"] = (
            arena_out.winner.result if arena_out.winner else None
        )

        # 4. PlanExecutor + Dual-Gate WitnessGateEngine (real pytest Gate 1 + real LLM Gate 2)
        plan_exec = PlanExecutor(
            gate=lambda p: GateDecision(bool(p.get("goal")), "has goal")
        )
        plan_exec.enter_plan_mode({"goal": "Verify promoted pricing fix"})
        assert plan_exec.exit_plan_mode().allowed
        plan_exec.handoff("battle-winner", "apply fix")
        plan_exec.handback("battle-winner", "merged to main")

        main_handle = await worktrees.provision(
            "main-check", mode=WorkspaceMode.INHERIT
        )
        tree_hash = await worktrees.tree_hash(main_handle)
        witness_gate = WitnessGateEngine(author="battle-winner", min_witnesses=1)
        g1 = await witness_gate.run_command_check(
            "pytest-pricing",
            [
                str(Path(__file__).resolve().parents[2] / ".venv/bin/pytest"),
                "-q",
                "test_pricing.py",
            ],
            cwd=str(repo_dir),
            tree_hash=tree_hash,
        )
        # Independent real LLM auditor reviews the promoted pricing.py
        final_code = (repo_dir / "pricing.py").read_text(encoding="utf-8")
        audit_resp = await battle_llm.chat_complete(
            [
                {
                    "role": "system",
                    "content": "You are an independent code auditor. Reply APPROVED if discount is clamped 0..100 and applied before tax, else REJECTED.",
                },
                {"role": "user", "content": final_code},
            ]
        )
        verdict = (
            ReviewVerdict.APPROVED
            if "APPROVED" in audit_resp.content.upper()
            else ReviewVerdict.REJECTED
        )
        witness_gate.record_witness_review(
            "llm-auditor", verdict, tree_hash=tree_hash, notes=audit_resp.content[:120]
        )
        dual = witness_gate.evaluate(tree_hash, required_checks=["pytest-pricing"])
        report["dual_witness_gate"] = {
            "gate1_passed": g1.passed,
            "gate2_verdict": verdict.value,
            "dual_gate_passed": dual.passed,
            "tree_hash_prefix": tree_hash[:12],
        }

        # 5. StandingMemberRunner (fenced task claim + real LLM summary + completion)
        board.add_member(BoardMember(name="standing-1"))
        standing_task = board.make_task(
            "Release note",
            "Summarize the pricing.py fix in one sentence.",
            labels=["release"],
        )

        async def _standing_worker(_task, prompt: str) -> str:
            r = await battle_llm.chat_complete([{"role": "user", "content": prompt}])
            return r.content.strip()

        runner = StandingMemberRunner(
            board, "standing-1", _standing_worker, labels=["release"], lease_ttl_s=10.0
        )
        done_task = await runner.run_once()
        report["standing_member"] = {
            "task_id": standing_task.task_id,
            "state": done_task.state.value if done_task else None,
            "result_preview": (done_task.result[:100] if done_task else ""),
        }

        # 6. FastAPI control plane + Agent-as-Server + Private A2A + UCP/AP2 + AbbBoardStore + Rollback + Checkpoint + CLI
        api_app = FastAPI()
        api_app.state.orchestration_card_secret = "demo-jws-secret"
        api_app.state.orchestration_a2a_token = "demo-a2a-token"
        api_app.include_router(orchestration_router, prefix="/api/orchestration")
        api_app.include_router(well_known_router)

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=api_app),
            base_url="http://orchestration.local",
        ) as http:
            card = (await http.get("/.well-known/agent-card.json")).json()
            ucp_cfg = (await http.get("/.well-known/ucp-config.json")).json()
            ext_card = (
                await http.get(
                    "/api/orchestration/a2a/extended-card",
                    headers={"Authorization": "Bearer demo-a2a-token"},
                )
            ).json()

        # UCP fenced checkout + irreversible AP2 settlement under witness gate
        board.add_member(BoardMember(name="ucp-buyer"))
        ucp_orch = UcpCheckoutOrchestrator(board)
        checkout = ucp_orch.open_checkout(
            "ucp-buyer",
            idempotency_key="demo-order-1",
            items=[{"sku": "WIDGET", "qty": 2}],
            total_cents=1980,
        )
        ucp_gate = WitnessGateEngine(author="ucp-buyer", min_witnesses=1)
        await ucp_gate.run_check(
            "price-check", lambda: _always_ok(), tree_hash="cart-1980"
        )
        ucp_gate.record_witness_review(
            "llm-auditor", ReviewVerdict.APPROVED, tree_hash="cart-1980"
        )
        settled, _ = ucp_orch.settle_ap2_payment(
            "demo-order-1",
            actor="ucp-buyer",
            fence=checkout.fence,
            ap2_authorization_id="ap2-live-001",
            witness_gate=ucp_gate,
            cart_digest="cart-1980",
            required_checks=["price-check"],
        )

        # RollbackToolRegistry + OrchestratorCheckpoint + CLI fleet-plist
        rb = RollbackToolRegistry()
        undone: list[str] = []
        rb.register("temp_tag", lambda a: _append_async(undone, a["tag"]))
        rb.record("temp_tag", {"tag": "v0-rc1"})
        await rb.rollback_to(0)

        ckpt = OrchestratorCheckpoint(
            swarm_id="live-demo",
            member_name="standing-1",
            board_cursor=len(board.messages()),
            plan_node="completed",
        )
        ckpt_loaded = OrchestratorCheckpoint.load(ckpt.save(root / "checkpoint.json"))

        parser = build_parser(only="swarm")
        plist_path = root / "fleet.plist"
        assert (
            swarm_cli(
                parser.parse_args(
                    [
                        "swarm",
                        "fleet-plist",
                        "mac-worker",
                        "--board-url",
                        "https://outbox.sh",
                        "--workspace",
                        str(repo_dir),
                        "--out",
                        str(plist_path),
                    ]
                )
            )
            == 0
        )
        plist_ok = plistlib.loads(plist_path.read_bytes())["KeepAlive"] == {
            "SuccessfulExit": False
        }

        # AbbBoardStore quick round-trip against a minimal local ASGI ABB server
        abb_app = FastAPI()

        @abb_app.post("/post")
        async def _abb_post(b: dict):
            return {"seq": 1}

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=abb_app), base_url="http://abb.local"
        ) as abb_http:
            abb = AbbBoardStore(
                base_url="http://abb.local", board_id="b1", client=abb_http
            )
            abb_msg = await abb.post(MessageKind.DONE, "live demo complete")

        report["protocols_and_ops"] = {
            "agent_card_jws_valid": verify_signed_card(card, "demo-jws-secret"),
            "public_skills": [s["id"] for s in card["skills"]],
            "extended_a2a_skills": [s["id"] for s in ext_card["skills"]],
            "ucp_schema": ucp_cfg["schema"],
            "ucp_ap2_settled": settled.settled,
            "rollback_undone": undone,
            "checkpoint_roundtrip": ckpt_loaded == ckpt,
            "cli_fleet_plist_valid": plist_ok,
            "abb_post_seq": abb_msg.seq,
        }

        await llm_coord.close()
        await llm_scout.close()
        await llm_judge_provider.close()
        await battle_llm.close()

    return report


async def _always_ok() -> tuple[bool, int, str]:
    return True, 0, "ok"


async def _append_async(target: list[str], value: str) -> None:
    target.append(value)


if __name__ == "__main__":
    result = asyncio.run(run_live_demo())
    print("\n=== LIVE MULTI-AGENT ORCHESTRATION REPORT ===")
    print(json.dumps(result, indent=2, sort_keys=True))
