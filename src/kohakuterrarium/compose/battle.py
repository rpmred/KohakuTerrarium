"""Composition-algebra combinator for judged best-of-N Battle Mode."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable
from typing import Any

from kohakuterrarium.compose.core import BaseRunnable, Runnable
from kohakuterrarium.terrarium.orchestration.battle import (
    BattleArmSpec,
    BattleArmState,
    BattleConfig,
    BattleOutcome,
    BattleRunner,
)
from kohakuterrarium.terrarium.orchestration.models import WorkspaceMode
from kohakuterrarium.terrarium.orchestration.worktree import WorktreeManager

BattleJudge = Callable[
    [list[BattleArmState]],
    tuple[str | None, dict[str, float]]
    | Awaitable[tuple[str | None, dict[str, float]]],
]


class Battle(BaseRunnable):
    """Run N candidate runnables in parallel, judge survivors, and return the outcome."""

    def __init__(
        self,
        arms: list[tuple[str, Runnable]],
        *,
        judge: BattleJudge | None = None,
        worktrees: WorktreeManager | None = None,
        config: BattleConfig | None = None,
        workspace_mode: WorkspaceMode = WorkspaceMode.INHERIT,
    ) -> None:
        self.arms = arms
        self.judge = judge
        self.worktrees = worktrees
        self.config = config
        self.workspace_mode = workspace_mode

    async def __call__(self, x: Any = None) -> BattleOutcome:
        specs: list[BattleArmSpec] = []
        for arm_name, runnable in self.arms:

            async def _exec(_wt: Any, _r: Runnable = runnable, _inp: Any = x) -> Any:
                return await _r(_inp)

            specs.append(
                BattleArmSpec(
                    name=arm_name,
                    runner=_exec,
                    workspace_mode=self.workspace_mode,
                )
            )

        async def _wrapped_judge(
            survivors: list[BattleArmState],
        ) -> tuple[str | None, dict[str, float]]:
            assert self.judge is not None
            res = self.judge(survivors)
            if inspect.isawaitable(res):
                return await res
            return res

        runner = BattleRunner(worktrees=self.worktrees, config=self.config)
        return await runner.run(
            specs, judge=_wrapped_judge if self.judge is not None else None
        )


def battle(
    *runnables: Runnable | tuple[str, Runnable],
    judge: BattleJudge | None = None,
    worktrees: WorktreeManager | None = None,
    config: BattleConfig | None = None,
    workspace_mode: WorkspaceMode = WorkspaceMode.INHERIT,
) -> Battle:
    """Create a best-of-N Battle Mode combinator over ``runnables``."""
    named: list[tuple[str, Runnable]] = []
    for idx, item in enumerate(runnables, start=1):
        if isinstance(item, tuple) and len(item) == 2:
            named.append((str(item[0]), item[1]))
        else:
            named.append((f"candidate-{idx}", item))
    return Battle(
        named,
        judge=judge,
        worktrees=worktrees,
        config=config,
        workspace_mode=workspace_mode,
    )
