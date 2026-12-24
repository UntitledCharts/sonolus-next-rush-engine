"""Rendering and touch fast paths must preserve frame-dependent state."""

import unittest
from math import inf
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from sonolus.script.debug import simulation_context

from sekai.lib import connector as render
from sekai.lib import sim_line, timescale_consumer
from sekai.lib.connector import ConnectorVisualState, SegmentPresentation
from sekai.lib.layer import ZIndexes
from sekai.lib.layout import IDENTITY_STAGE_SCREEN_TRANSFORM, DynamicLayout
from sekai.lib.timescale import TrajectoryCache
from sekai.play import connector, input_manager
from sekai.play import sim_line as play_line
from sekai.watch import sim_line as watch_line


class FrameWorkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(simulation_context())
        DynamicLayout.progress_start = 0
        DynamicLayout.progress_cutoff = 1.1

    def test_static_slide_clipping_detail_and_active_blend(self):
        style: Any = SimpleNamespace(
            normal_sprite=Mock(),
            active_sprite=Mock(is_available=True),
            alpha=0.75,
            z_normal=ZIndexes(1, 2, 3, 4),
            active_z4=5,
            quality=1,
        )
        note = SimpleNamespace(lane=0, size=1)
        with (
            patch.object(render, "time", return_value=1),
            patch.object(render, "screen", return_value=SimpleNamespace(b=-2, t=2)),
            patch.object(render, "Options", SimpleNamespace(connector_animation=True)),
            patch.object(render, "connector_curve_detail", side_effect=[1.01, 1, 0]),
        ):

            def draw(start: float, end: float, state: ConnectorVisualState = ConnectorVisualState.ACTIVE):
                return render.draw_static_slide_span(style, state, note, note, start, end, 0.25)

            assert draw(-1, 0)
            assert draw(0.5, 0.5)
            assert not draw(-0.1, 0.5)
            assert not draw(0.5, 1.2)
            assert not draw(0.8, 0.3)
            style.normal_sprite.draw.assert_not_called()
            assert draw(0.8, 0.3)
            normal, active = render.connector_opacities(0.75, 0.25)
            assert style.normal_sprite.draw.call_args.kwargs == {"z": (1, 2, 2, 4), "a": normal}
            assert style.active_sprite.draw.call_args.kwargs == {"z": (1, 2, 2, 5), "a": active}
            assert draw(0.2, 0.4, ConnectorVisualState.INACTIVE)
            assert style.normal_sprite.draw.call_args.kwargs["a"] == 0.375
            style.active_sprite.draw.assert_called_once()

    def test_static_line_uses_one_progress_sample_and_honors_hide(self):
        line = SimpleNamespace(
            left=SimpleNamespace(timescale_group=0, lane=-1, target_time=1),
            right=SimpleNamespace(lane=2),
            left_trajectory_first=+TrajectoryCache,
            left_trajectory_second=+TrajectoryCache,
        )
        skin = Mock()
        with (
            patch.object(sim_line, "group_hide_notes", side_effect=[True, False, False]),
            patch.object(sim_line, "note_visual_progress", side_effect=[-1, 0.5]) as progress,
            patch.object(sim_line, "ActiveSkin", skin),
            patch.object(sim_line, "approach", return_value=0.25),
            patch.object(sim_line, "layout_sim_line") as layout,
            patch.object(sim_line, "get_z"),
        ):
            for _ in range(3):
                sim_line.draw_static_sim_line(line, 0)
            assert progress.call_count == 2
            assert layout.call_args.args[:4] == (-1, 0.25, 2, 0.25)
            skin.sim_line.draw.assert_called_once()

    def test_only_empty_groups_without_speed_override_use_default_trajectory(self):
        for first, speed, expected in ((0, 0, 0), (1, 0, 7), (0, 8, 7)):
            note = SimpleNamespace(timescale_group=SimpleNamespace(index=7), target_time=2)
            group = SimpleNamespace(first_ref=SimpleNamespace(index=first), force_note_speed=speed)
            with (
                patch.object(timescale_consumer, "timescale_group_archetype") as groups,
                patch.object(timescale_consumer, "locate_target") as locate,
            ):
                groups.return_value.at.return_value = group
                timescale_consumer.prepare_note_timescale(note)
                assert note.timescale_group.index == expected
                locate.assert_called_once_with(note.timescale_group, 2)

    def test_shared_progress_handles_zero_rewind_and_missing_owner(self):
        note = SimpleNamespace(
            timescale_group=SimpleNamespace(index=1),
            is_attached=False,
            frame_progress=timescale_consumer.FrameProgress(inf, 0),
            trajectory_first=+TrajectoryCache,
            trajectory_second=+TrajectoryCache,
            visual_y_offset=0.125,
        )
        first, second = +TrajectoryCache, +TrajectoryCache
        with (
            patch.object(timescale_consumer, "Options", SimpleNamespace(disable_timescale=False)),
            patch.object(timescale_consumer, "note_progress", side_effect=lambda n, a, b, now: now + 0.5) as progress,
        ):
            timescale_consumer.publish_note_progress(note, 0)
            progress.assert_not_called()
            timescale_consumer.register_progress_consumer(note)
            assert timescale_consumer.note_visual_progress(note, first, second, 0) == 0.375
            progress.assert_called_once_with(note, first, second, 0)
            for now in (0, 1, 0, -2):
                progress.reset_mock()
                timescale_consumer.publish_note_progress(note, now)
                for offset in (0, 0.25, -0.5):
                    note.visual_y_offset = offset
                    assert timescale_consumer.note_visual_progress(note, first, second, now) == now + 0.5 - offset
                progress.assert_called_once_with(note, note.trajectory_first, note.trajectory_second, now)
            # The connector remains visible after the owner has stopped updating.
            assert timescale_consumer.note_visual_progress(note, first, second, 2) == 3
            assert progress.call_count == 2

    def test_disabled_lines_do_not_register_endpoints_or_spawn(self):
        for module, cls in ((play_line, play_line.SimLine), (watch_line, watch_line.WatchSimLine)):
            line: Any = SimpleNamespace()
            with patch.object(module, "Options", SimpleNamespace(sim_line_enabled=False)):
                cls.preprocess(line)
                assert line.scheduled_spawn_time == inf

    def test_sim_line_skips_transforms_outside_view_and_on_static_stage(self):
        endpoint = SimpleNamespace(
            timescale_group=0,
            visual_note_alpha=1,
            visual_extents=(2, 1),
            target_time=1,
            has_stage_transform=Mock(return_value=False),
            visual_stage_transform=Mock(side_effect=AssertionError("unneeded transform")),
        )
        line = SimpleNamespace(
            shared_progress=False,
            shared_stage_transform=False,
            left=endpoint,
            right=endpoint,
            left_trajectory_first=+TrajectoryCache,
            left_trajectory_second=+TrajectoryCache,
            right_trajectory_first=+TrajectoryCache,
            right_trajectory_second=+TrajectoryCache,
        )
        with (
            patch.object(sim_line, "Options", SimpleNamespace(sim_line_enabled=True)),
            patch.object(sim_line, "note_visual_progress", side_effect=[-1, -2, 0, 0.5]),
            patch.object(sim_line, "_draw_visible_line") as draw,
        ):
            sim_line.draw_sim_line(line, 0)
            draw.assert_not_called()
            endpoint.has_stage_transform.assert_not_called()
            sim_line.draw_sim_line(line, 0.5)
            assert draw.call_count == 1
            assert draw.call_args.kwargs["left_transform"] == IDENTITY_STAGE_SCREEN_TRANSFORM
            assert draw.call_args.kwargs["right_transform"] == IDENTITY_STAGE_SCREEN_TRANSFORM

        line.shared_progress = line.shared_stage_transform = True
        endpoint.has_stage_transform.return_value = True
        endpoint.visual_stage_transform.side_effect = None
        with (
            patch.object(sim_line, "Options", SimpleNamespace(sim_line_enabled=True)),
            patch.object(sim_line, "note_visual_progress", return_value=0.5) as progress,
            patch.object(sim_line, "_draw_visible_line") as draw,
        ):
            endpoint.visual_stage_transform.return_value.to_screen_transform.return_value = (
                IDENTITY_STAGE_SCREEN_TRANSFORM
            )
            sim_line.draw_sim_line(line, 0.5)
            progress.assert_called_once()
            endpoint.visual_stage_transform.assert_called_once()
            draw.assert_called_once()

    def test_offscreen_connector_keeps_hitbox_and_fake_head_before_culling(self):
        endpoint = SimpleNamespace(
            target_time=1,
            segment_through_judge_line=False,
            timescale_group=0,
            visual_note_alpha=1,
            segment_presentation=SegmentPresentation.DEFAULT,
            visual_stage_transform=Mock(side_effect=AssertionError("unneeded transform")),
        )
        ref = SimpleNamespace(index=0)
        obj: Any = SimpleNamespace(
            start_time=-1,
            despawn=False,
            visual_active_interval=SimpleNamespace(end=2),
            active_head_ref=ref,
            active_tail_ref=ref,
            last_visual_state=ConnectorVisualState.WAITING,
            draw_hitbox=Mock(),
            draw_fake_damage_head=Mock(),
            render_info=SimpleNamespace(alpha=1),
            head=endpoint,
            tail=endpoint,
            segment_head=endpoint,
            segment_tail=endpoint,
            shared_stage_transform=False,
            head_trajectory_first=+TrajectoryCache,
            head_trajectory_second=+TrajectoryCache,
            tail_trajectory_first=+TrajectoryCache,
            tail_trajectory_second=+TrajectoryCache,
        )
        with (
            patch.object(connector, "time", return_value=0),
            patch.object(connector, "offset_adjusted_time", return_value=0),
            patch.object(connector, "note_visual_progress", side_effect=[-1, -0.1]),
        ):
            connector.Connector.update_parallel(obj)
        obj.draw_hitbox.assert_called_once()
        obj.draw_fake_damage_head.assert_called_once()

        # A shared transform at equal progress collapses before either transform is read.
        obj.shared_stage_transform = True
        with (
            patch.object(connector, "time", return_value=0),
            patch.object(connector, "offset_adjusted_time", return_value=0),
            patch.object(connector, "note_visual_progress", return_value=0.5),
        ):
            connector.Connector.update_parallel(obj)
        assert obj.draw_fake_damage_head.call_count == 2
        endpoint.visual_stage_transform.assert_not_called()

    def test_input_history_handles_idle_held_and_reused_touches(self):
        state = input_manager.InputState
        input_manager.update_input_state()
        assert len(state.empty_slots) == 0
        for key in (1, 2):
            state.recent_note_input_times[key] = 1.25
            state.empty_slots[key] = key - 1
            state.last_empty_lanes[key - 1] = input_manager.EmptyInputLane(3, 4)
        touches = [SimpleNamespace(id=1, started=False), SimpleNamespace(id=2, started=True)]
        with patch.object(input_manager, "processed_touches", return_value=touches):
            input_manager.update_input_state()
        assert state.recent_note_input_times[1] == 1.25
        assert state.empty_slots[1] == 0
        assert 2 not in state.recent_note_input_times
        assert state.empty_slots[2] == 1
        input_manager.update_input_state()
        assert len(state.recent_note_input_times) == len(state.empty_slots) == 0
        assert state.last_empty_lanes[1].lane_index == 4
