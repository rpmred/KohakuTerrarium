"""Integration tests for the 4 wiring gaps + Agent-as-Server, Private A2A, UCP, and Rollback."""

from __future__ import annotations

import json
import plistlib
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from kohakuterrarium.api.routes.orchestration import (
    router as orchestration_router,
    well_known_router,
)
from kohakuterrarium.builtins.plugins.board_sync import (
    BOARD_LAG_SLIP_KEY,
    BoardSyncPlugin,
    clone_agent_history,
)
from kohakuterrarium.builtins.plugins.policy_guardian import (
    PolicyGuardianPlugin,
    make_llm_judge,
    parse_judge_verdict,
)
from kohakuterrarium.cli.commands import build_parser
from kohakuterrarium.cli.swarm import swarm_cli
from kohakuterrarium.modules.plugin.base import PluginBlockError, PluginContext
from kohakuterrarium.terrarium.orchestration import (
    AbbBoardStore,
    AdminControls,
    BoardMember,
    FenceLostError,
    GatewayPolicy,
    MemberKilledError,
    MemoryBoardStore,
    MessageKind,
    ModelTier,
    OrchestrationError,
    OrchestratorCheckpoint,
    ReviewVerdict,
    RollbackToolRegistry,
    TaskNotReadyError,
    TieredModelConfig,
    UcpCheckoutOrchestrator,
    WitnessGateEngine,
    choose_board_backend,
    verify_signed_card,
)


def _make_orchestration_app() -> FastAPI:
    app = FastAPI()
    app.state.orchestration_card_secret = "super-secret-signing-key"
    app.state.orchestration_a2a_token = "private-a2a-bearer"
    app.include_router(orchestration_router, prefix="/api/orchestration")
    app.include_router(well_known_router)
    return app


def test_http_api_swarms_tasks_facts_well_known_and_private_a2a():
    client = TestClient(_make_orchestration_app())

    # 1. Public Agent-as-Server card hides private skills and verifies JWS signature.
    card_resp = client.get("/.well-known/agent-card.json")
    assert card_resp.status_code == 200
    card = card_resp.json()
    assert verify_signed_card(card, "super-secret-signing-key")
    assert [s["id"] for s in card["skills"]] == ["swarm.orchestrate"]

    # 2. Public UCP manifest advertised at /.well-known/ucp-config.json.
    ucp_resp = client.get("/.well-known/ucp-config.json")
    assert ucp_resp.status_code == 200
    assert "checkout" in ucp_resp.json()["capabilities"]
    assert "ap2" in ucp_resp.json()["paymentHandlers"]

    # 3. Private A2A Extended Card requires bearer auth and exposes private skills.
    assert client.get("/api/orchestration/a2a/extended-card").status_code == 401
    ext_resp = client.get(
        "/api/orchestration/a2a/extended-card",
        headers={"Authorization": "Bearer private-a2a-bearer"},
    )
    assert ext_resp.status_code == 200
    assert {s["id"] for s in ext_resp.json()["skills"]} == {
        "swarm.orchestrate",
        "swarm.internal.board",
    }

    # 4. Full swarm -> worker -> task lease -> fact witness -> invite HTTP flow.
    assert (
        client.post(
            "/api/orchestration/swarms",
            json={"swarm_id": "s1", "title": "HTTP Test"},
        ).status_code
        == 200
    )
    add_r = client.post(
        "/api/orchestration/swarms/s1/workers",
        json={"name": "w1", "brief": "do work", "model": "flash"},
    )
    assert add_r.status_code == 200

    task_r = client.post(
        "/api/orchestration/swarms/s1/tasks",
        json={"title": "Check", "body": "Verify endpoint", "labels": ["api"]},
    )
    assert task_r.status_code == 200
    claim_r = client.post(
        "/api/orchestration/swarms/s1/tasks/claim",
        json={"actor": "w1", "labels": ["api"]},
    )
    assert claim_r.status_code == 200
    claimed = claim_r.json()
    done_r = client.post(
        f"/api/orchestration/swarms/s1/tasks/{claimed['task_id']}/complete",
        json={"actor": "w1", "fence": claimed["fence"], "result": "ok"},
    )
    assert done_r.status_code == 200 and done_r.json()["state"] == "done"

    inv_r = client.post(
        "/api/orchestration/swarms/s1/invites", json={"name": "remote-w"}
    )
    assert inv_r.status_code == 200
    redeem_r = client.post(
        "/api/orchestration/swarms/s1/invites/redeem",
        json={"code": inv_r.json()["code"]},
    )
    assert redeem_r.status_code == 200 and redeem_r.json()["name"] == "remote-w"


async def test_abb_board_store_against_real_asgi_server(tmp_path):
    abb_app = FastAPI()
    state = {"seq": 0, "messages": [], "revoked": False, "fence": 1}

    @abb_app.post("/join")
    async def _join(body: dict):
        return {
            "board": "b1",
            "name": body["name"],
            "actor": body["name"],
            "key": "k-live",
        }

    @abb_app.post("/post")
    async def _post(body: dict):
        if state["revoked"]:
            return {"code": "no_grant", "error": "killed"}
        state["seq"] += 1
        state["messages"].append(
            {"seq": state["seq"], "author": "lead", "text": body["text"]}
        )
        return {"seq": state["seq"]}

    @abb_app.post("/read")
    async def _read(body: dict):
        after = int(body.get("after", 0))
        return {"messages": [m for m in state["messages"] if m["seq"] > after]}

    @abb_app.post("/claim")
    async def _claim(body: dict):
        if not body.get("labels"):
            return {"code": "none_ready", "error": "empty"}
        return {"id": "t-1", "title": "Job", "body": "Run", "fence": state["fence"]}

    @abb_app.post("/done")
    async def _done(body: dict):
        if int(body["fence"]) != state["fence"]:
            return {"code": "not_holder", "error": "stale fence"}
        return {"ok": True}

    @abb_app.post("/grant")
    async def _grant(body: dict):
        state["revoked"] = True
        return {"ok": True}

    transport = httpx.ASGITransport(app=abb_app)
    async with httpx.AsyncClient(
        transport=transport, base_url="http://abb.local"
    ) as client:
        store = AbbBoardStore(
            base_url="http://abb.local",
            board_id="b1",
            state_path=tmp_path / "abb.json",
            client=client,
        )
        await store.join("inv-1", "worker-1")
        assert (tmp_path / "abb.json").exists()

        msg = await store.post(MessageKind.DECISION, "ship it", channel="main")
        assert msg.seq == 1
        got = await store.read(channel="main")
        assert len(got) == 1 and got[0].kind == MessageKind.DECISION
        assert await store.read(channel="main") == []

        with pytest.raises(TaskNotReadyError):
            await store.claim_task(labels=[])
        claimed = await store.claim_task(labels=["gpu"])
        with pytest.raises(FenceLostError):
            await store.complete_task(claimed.task_id, claimed.fence + 1, "stale")
        await store.complete_task(claimed.task_id, claimed.fence, "ok")

        await store.revoke_member("worker-1")
        with pytest.raises(MemberKilledError):
            await store.post(MessageKind.FYI, "after kill")

    with pytest.raises(OrchestrationError, match="spanner"):
        choose_board_backend("spanner")
    with pytest.raises(OrchestrationError, match="newer version"):
        choose_board_backend("quantum")


async def test_board_sync_plugin_judge_and_admin_gateway_wiring():
    board = MemoryBoardStore("sync-test")
    board.set_coordinator("coordinator")
    board.add_member(BoardMember(name="w1"))

    slips: dict[str, str] = {}

    class _FakeHost:
        def add_slip(
            self, text: str, *, source: str = "", key: str | None = None, **_kw
        ):
            sid = key or "slip-1"
            slips[sid] = text
            return sid

        def withdraw_slip(self, slip_id: str) -> bool:
            return slips.pop(slip_id, None) is not None

    ctx = PluginContext(agent_name="coordinator", _host_agent=_FakeHost())
    plugin = BoardSyncPlugin(board, "coordinator", is_coordinator=True)
    await plugin.on_load(ctx)

    board.post("w1", MessageKind.REVIEW, "@coordinator please check")
    await plugin.pre_llm_call([])
    assert BOARD_LAG_SLIP_KEY in slips
    check_fn = plugin.contribute_termination_check()
    assert check_fn(None) is False  # ParkGuard vetoes parking with unread!

    board.read("coordinator")
    await plugin.pre_llm_call([])
    assert BOARD_LAG_SLIP_KEY not in slips
    assert check_fn(None) is True

    # History cloning helper for fork_from.
    src = SimpleNamespace(
        controller=SimpleNamespace(messages=[{"role": "user", "content": "hi"}])
    )
    dst = SimpleNamespace(controller=SimpleNamespace(messages=[]))
    assert clone_agent_history(src, dst) == 1
    assert dst.controller.messages == [{"role": "user", "content": "hi"}]

    # Fail-closed LLM judge + PolicyGuardianPlugin.
    assert parse_judge_verdict("ALLOW") is True
    assert parse_judge_verdict("DENY") is False
    assert parse_judge_verdict("maybe allow") is False

    async def _allow_llm(_msgs):
        return "ALLOW"

    async def _bad_llm(_msgs):
        raise RuntimeError("network down")

    guardian_ok = PolicyGuardianPlugin(judge=make_llm_judge(_allow_llm))
    assert (
        await guardian_ok.pre_tool_execute(
            {"command": "rm -rf tmp_build/"}, tool_name="bash"
        )
        is None
    )
    guardian_fail = PolicyGuardianPlugin(judge=make_llm_judge(_bad_llm))
    with pytest.raises(PluginBlockError):
        await guardian_fail.pre_tool_execute(
            {"command": "rm -rf tmp_build/"}, tool_name="bash"
        )

    # AdminControls gateway + tiered model config application.
    admin = AdminControls(
        admin_file_sets_models=True,
        tiered_models=TieredModelConfig(pro="pinned-pro-v1"),
        gateway=GatewayPolicy(
            enabled=True,
            base_url="https://gw.corp/v1",
            custom_headers={"X-Corp": "1"},
            ca_cert_path="/etc/ssl/ca.pem",
            client_cert_path="/etc/ssl/c.pem",
            client_key_path="/etc/ssl/k.pem",
        ),
    )
    cfg = admin.apply_to_llm_config(
        {}, requested_tier="inherit", parent_tier=ModelTier.PRO
    )
    assert cfg["base_url"] == "https://gw.corp/v1"
    assert cfg["model"] == "pinned-pro-v1"
    assert cfg["client_cert_path"] == "/etc/ssl/c.pem"


async def test_ucp_checkout_rollback_registry_and_checkpoint(tmp_path):
    # 1. UCP fenced idempotent checkout + irreversible AP2 witness gate.
    board = MemoryBoardStore("ucp")
    board.set_coordinator("coordinator")
    board.add_member(BoardMember(name="buyer-1"))
    ucp = UcpCheckoutOrchestrator(board)

    s1 = ucp.open_checkout(
        "buyer-1",
        idempotency_key="order-42",
        items=[{"sku": "SKU-1", "qty": 1}],
        total_cents=2500,
    )
    # Idempotent re-open returns exact same session & task.
    s1_dup = ucp.open_checkout(
        "buyer-1",
        idempotency_key="order-42",
        items=[{"sku": "SKU-1", "qty": 1}],
        total_cents=2500,
    )
    assert s1_dup.task_id == s1.task_id

    gate = WitnessGateEngine(author="buyer-1", min_witnesses=1)
    # Blocked before Gate 1 + Gate 2 pass!
    with pytest.raises(OrchestrationError, match="witness gate"):
        ucp.settle_ap2_payment(
            "order-42",
            actor="buyer-1",
            fence=s1.fence,
            ap2_authorization_id="ap2-auth-9",
            witness_gate=gate,
            cart_digest="sha256-cart-42",
        )

    await gate.run_check("totals", lambda: _ok_check(), tree_hash="sha256-cart-42")
    gate.record_witness_review(
        "auditor-1", ReviewVerdict.APPROVED, tree_hash="sha256-cart-42"
    )
    settled, gate_res = ucp.settle_ap2_payment(
        "order-42",
        actor="buyer-1",
        fence=s1.fence,
        ap2_authorization_id="ap2-auth-9",
        witness_gate=gate,
        cart_digest="sha256-cart-42",
        required_checks=["totals"],
    )
    assert settled.settled and gate_res.passed

    # 2. Koog-inspired RollbackToolRegistry + OrchestratorCheckpoint.
    reverted_files: list[str] = []
    registry = RollbackToolRegistry()

    async def _undo_write(args: dict):
        reverted_files.append(args["path"])

    registry.register("write_file", _undo_write)
    registry.record("write_file", {"path": "a.txt"})
    registry.record("write_file", {"path": "b.txt"})
    reverted = await registry.rollback_to(0)
    assert [r.args["path"] for r in reverted] == ["b.txt", "a.txt"]
    assert reverted_files == ["b.txt", "a.txt"]

    registry.record("ap2_pay", {"id": "1"}, irreversible=True)
    with pytest.raises(OrchestrationError, match="irreversible"):
        await registry.rollback_to(0)

    ckpt = OrchestratorCheckpoint(
        swarm_id="ucp",
        member_name="buyer-1",
        board_cursor=12,
        active_task_id=s1.task_id,
        active_fence=s1.fence,
        plan_node="gate2",
    )
    ckpt_path = ckpt.save(tmp_path / "ckpt.json")
    assert OrchestratorCheckpoint.load(ckpt_path) == ckpt


def test_cli_swarm_commands(tmp_path, capsys):
    parser = build_parser(only="swarm")
    board_dir = str(tmp_path / "cli-board")
    assert (
        swarm_cli(
            parser.parse_args(["swarm", "--dir", board_dir, "init", "--title", "CLI"])
        )
        == 0
    )
    capsys.readouterr()
    assert (
        swarm_cli(parser.parse_args(["swarm", "--dir", board_dir, "add", "w1", "work"]))
        == 0
    )
    assert json.loads(capsys.readouterr().out)["added"][0]["name"] == "w1"
    plist_out = tmp_path / "fleet.plist"
    assert (
        swarm_cli(
            parser.parse_args(
                [
                    "swarm",
                    "fleet-plist",
                    "mbp-1",
                    "--board-url",
                    "https://outbox.sh",
                    "--workspace",
                    str(tmp_path),
                    "--out",
                    str(plist_out),
                ]
            )
        )
        == 0
    )
    capsys.readouterr()
    parsed_plist = plistlib.loads(plist_out.read_bytes())
    assert parsed_plist["KeepAlive"] == {"SuccessfulExit": False}


async def _ok_check():
    return True, 0, "ok"
