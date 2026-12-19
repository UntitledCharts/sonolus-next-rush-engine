"""Play keeps its stage separate and reuses sampled properties across time jumps."""

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from sonolus.script.debug import simulation_context
from sonolus.script.interval import Interval

from sekai.lib import stage
from sekai.play import mode, static_stage

# isort: split

from sekai.play import dynamic_stage as dynamic
from sekai.play import initialization as init


class PlayStageSeekTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(simulation_context())

    def test_reuse_span_until_rewind_crosses_start(self):
        entity: Any = SimpleNamespace(
            sampling_plan=stage.StageSamplingPlan(True, False, False, False, False),
            use_event_cursors=False,
            sampling_span=Interval(5, 10),
            draw_props=+stage.StageProps,
            props=+stage.StageSharedProps,
            end_time=100,
            fever_boundary=Mock(),
        )
        with (
            patch.object(dynamic, "time", side_effect=[9, 5, 4]),
            patch.object(dynamic, "update_prepared_stage_props") as sample,
        ):
            dynamic.DynamicStage.update_sequential(entity)
            dynamic.DynamicStage.update_sequential(entity)
            sample.assert_not_called()
            dynamic.DynamicStage.update_sequential(entity)
            sample.assert_called_once()

    def test_level_entity_spawns_stage_once_then_despawns(self):
        assert init.Initialization in mode.play_mode.archetypes
        assert static_stage.StaticStage in mode.play_mode.archetypes
        entity: Any = SimpleNamespace(revision=1, despawn=False)
        with (
            patch.object(static_stage.StaticStage, "spawn") as spawn,
            patch.object(init.InputManager, "spawn"),
            patch.object(init.ConnectorSfxManager, "spawn"),
        ):
            init.Initialization.initialize(entity)
            init.Initialization.update_parallel(entity)
            spawn.assert_called_once_with()
            assert entity.despawn
