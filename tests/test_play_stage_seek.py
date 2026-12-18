"""Play stage state must survive fast-forward and backward time jumps."""

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from sonolus.script.debug import simulation_context
from sonolus.script.interval import Interval

from sekai.lib import stage
from sekai.lib.custom_elements import LifeManager
from sekai.lib.ease import EaseType
from sekai.play import mode, static_stage

# isort: split

from sekai.play import dynamic_stage as dynamic
from sekai.play.initialization import Initialization


class PlayStageSeekTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(simulation_context())

    def test_single_style_is_restored_even_inside_a_cached_span(self):
        # Two mask events and one style, as on No Signal's visible stage.
        mask = SimpleNamespace(time=0, lane=0, size=6, mask_notes=False, ease=EaseType.LINEAR)
        style = SimpleNamespace(
            time=0,
            lane_color=0,
            judge_line_color=5,
            judge_line_style=0,
            left_border_style=0,
            right_border_style=0,
            lane_alpha=1,
            judge_line_alpha=1,
            full_width=False,
            division_line_alpha=1,
            note_alpha=1,
        )
        nodes = {1: mask, 2: SimpleNamespace(**vars(mask)), 3: style}
        nodes[2].time = 98 * 60 / 125

        class Ref:
            def __init__(self, index):
                self.index = index

            def get(self):
                return nodes[self.index]

        for i, node in nodes.items():
            node.skip_levels = 0
            node.next_ref = Ref(2 if i == 1 else 0)
        entity: Any = SimpleNamespace(
            first_mask_change_ref=Ref(1),
            first_style_change_ref=Ref(3),
            first_pivot_change_ref=Ref(0),
            first_transform_change_ref=Ref(0),
            sampling_plan=stage.StageSamplingPlan(True, False, False, False, False),
            use_event_cursors=False,
            event_cursors=+stage.StageEventCursors,
            sampling_span=Interval(0, 100),
            draw_props=+stage.StageProps,
            props=+stage.StageSharedProps,
            transform_revision=0,
            props_ready=True,
            end_time=1e8,
            fever_boundary=Mock(),
        )
        with (
            patch.object(stage, "get_archetype_by_name", return_value=SimpleNamespace),
            patch.object(stage, "get_event_as", side_effect=lambda ref, archetype: ref.get()),
            patch.object(dynamic, "time", return_value=8),
            patch.object(dynamic, "is_skip", return_value=True, create=True),
        ):
            dynamic.DynamicStage.update_sequential(entity)
            assert entity.draw_props.should_draw()
            assert entity.draw_props.width == 6
            assert entity.draw_props.judge_line_alpha == 1
            assert entity.props.note_alpha == 1
            assert entity.draw_props == stage.get_stage_props(entity, 8, right_limit=True)
            # Entity memory may also start empty before the first non-skip update.
            entity.draw_props @= +stage.StageProps
            entity.props_ready = False
            with patch.object(dynamic, "is_skip", return_value=False):
                dynamic.DynamicStage.update_sequential(entity)
            assert entity.draw_props.should_draw()
            style.lane_alpha = style.judge_line_alpha = 0
            dynamic.DynamicStage.update_sequential(entity)
            assert not entity.draw_props.should_draw()

    def test_level_entity_keeps_layout_and_drawing_callbacks(self):
        assert Initialization in mode.play_mode.archetypes
        entity: Any = SimpleNamespace(score_cache=SimpleNamespace(ready=True), dead_time=0)
        # Preprocess sets the gauge scale for every level; the drawing callback divides by it.
        LifeManager.scale = 1
        with (
            patch.object(static_stage, "refresh_layout") as refresh,
            patch.object(static_stage, "is_skip", return_value=True, create=True),
            patch.object(static_stage, "reset_fever_bounds"),
            patch.object(static_stage, "draw_stage_and_accessories") as draw,
        ):
            Initialization.update_sequential(entity)
            Initialization.update_parallel(entity)
            refresh.assert_called_once_with(reset_progress_bounds=True)
            draw.assert_called_once()
            assert not entity.score_cache.ready
            assert not getattr(entity, "despawn", False)
