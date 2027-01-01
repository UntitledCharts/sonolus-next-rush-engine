"""Compare frame-cached Watch geometry with event queries at jumps and rewinds."""

import unittest
from math import ceil
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import patch

from sonolus.script.debug import simulation_context
from sonolus.script.interval import Interval

from sekai.lib import layout
from sekai.lib import note as note_lib
from sekai.lib import stage as stage_lib
from sekai.lib.ease import EaseType
from sekai.lib.level_config import EngineRevision
from sekai.watch import note as watch_note
from sekai.watch.dynamic_stage import WatchDynamicStage


class EventRef:
    """In-memory references for the real event-list search and stage evaluators."""

    events: ClassVar[dict[int, Any]] = {}

    def __init__(self, index=0):
        self.index = index

    def get(self):
        return self.events[self.index]

    def with_archetype(self, archetype):
        return self

    def __pos__(self):
        return EventRef(self.index)


class NoteView(SimpleNamespace):
    """Bind the real note properties and methods to explicit test data."""

    def __getattr__(self, name):
        member = getattr(watch_note.WatchBaseNote, name)
        if isinstance(member, property):
            assert member.fget is not None
            return member.fget(self)
        return member.__get__(self)


def event_list(values):
    start = len(EventRef.events) + 1
    for i, value in enumerate(values):
        index = start + i
        following = EventRef(index + 1 if i + 1 < len(values) else 0)
        EventRef.events[index] = SimpleNamespace(
            **value,
            next_ref=following,
            skip_refs=[following],
            skip_levels=1,
        )
    return EventRef(start)


def make_stage(index, easing, *, masking=True) -> Any:
    times = (0, 4, 4, 8)  # Include simultaneous events and both step midpoints.
    masks = event_list(
        [
            {"time": t, "lane": lane + index * 0.25, "size": size, "mask_notes": masking and i != 2, "ease": easing}
            for i, (t, lane, size) in enumerate(zip(times, (-1.5, 1, -0.5, 3), (3, 0.2, 1, 0), strict=True))
        ]
    )
    pivots = event_list(
        [
            {
                "time": t,
                "lane": lane + index * 0.5,
                "division_size": 2,
                "division_parity": 0,
                "y_offset": 0,
                "ease": easing,
            }
            for t, lane in zip(times, (-3, 3, -1, 4), strict=True)
        ]
    )
    styles = event_list(
        [
            {
                "time": t,
                "ease": easing,
                "lane_color": stage_lib.JudgeLineColor.NEUTRAL,
                "judge_line_color": 0,
                "judge_line_style": 0,
                "left_border_style": 0,
                "right_border_style": 0,
                "lane_alpha": 0,
                "judge_line_alpha": 1,
                "full_width": i % 2 == 1,
                "division_line_alpha": 1,
                "note_alpha": 1,
            }
            for i, t in enumerate(times)
        ]
    )
    return SimpleNamespace(
        index=index,
        first_mask_change_ref=masks,
        first_pivot_change_ref=pivots,
        first_style_change_ref=styles,
        first_transform_change_ref=EventRef(),
        props=+stage_lib.StageSharedProps,
        draw_props=+stage_lib.StageProps,
        sampling_plan=stage_lib.StageSamplingPlan(True, True, True, False, False),
        sampling_span=+Interval,
        use_event_cursors=False,
        visual_transform=+layout.StageTransform,
        fever_boundary=lambda: None,
    )


def note_view(stage=None, *, lane: float = 0, size: float = 2):
    return NoteView(
        is_attached=False,
        stage_ref=SimpleNamespace(index=stage.index if stage else 0, get=lambda: stage),
        rel_lane=lane,
        lane=lane,
        size=size,
    )


class WatchStageCacheTests(unittest.TestCase):
    def setUp(self):
        EventRef.events = {}
        self.now = 0
        self.enterContext(patch.object(layout, "LevelConfig", SimpleNamespace(revision=EngineRevision.LATEST)))
        self.enterContext(patch.object(layout, "Layout", SimpleNamespace(field_h=2, approach_start=0)))
        self.enterContext(patch.object(layout, "Options", SimpleNamespace(alternative_approach_curve=False)))
        self.enterContext(
            patch.object(
                stage_lib,
                "current_layout_transform",
                return_value=layout.LayoutTransform(
                    t=0.5, w_scale=0.15, h_scale=-1, x_translate=0, rotate=0.2, stage_tilt=0.8, size_zoom=1
                ),
            )
        )
        self.enterContext(patch.object(stage_lib.runtime, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(note_lib, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(watch_note, "time", side_effect=lambda: self.now))
        self.enterContext(patch("sekai.watch.dynamic_stage.time", side_effect=lambda: self.now))
        self.enterContext(patch.object(stage_lib, "get_archetype_by_name", return_value=SimpleNamespace))
        self.enterContext(patch.object(stage_lib, "get_event_as", side_effect=lambda ref, archetype: ref.get()))

    def check_frame(self, notes):
        for note in notes:
            # The unchanged arbitrary-time API is the previous implementation's result.
            expected = note.visual_extents_at(self.now, right_limit=True)
            particles = note._stage_lane_particles_at(self.now, right_limit=True)
            with (
                patch.object(watch_note, "get_stage_props", side_effect=AssertionError("requeried stage")),
                patch.object(watch_note, "get_stage_pivot_lane", side_effect=AssertionError("requeried pivot")),
            ):
                assert note.visual_extents == expected
                assert note.visual_lane_particles == particles

    def test_all_easings_match_current_event_queries_after_jumps_and_rewinds(self):
        for easing in EaseType:
            with self.subTest(easing=easing):
                EventRef.events = {}
                head_stage = make_stage(1, easing)
                tail_stage = make_stage(2, easing, masking=False)
                masked_tail_stage = make_stage(3, easing)
                head = note_view(head_stage, lane=0.75, size=6)
                tail = note_view(tail_stage, lane=-0.25, size=0.2)
                masked_tail = note_view(masked_tail_stage, lane=-0.75, size=0.5)
                notes = [note_view(), note_view(head_stage, size=0), head, tail, masked_tail]
                for endpoint in (head, tail, masked_tail):
                    for frac in (-0.25, 0, 0.5, 1, 1.25):
                        attached = note_view(head_stage, size=1.5)
                        attached.is_attached = True
                        attached.attach_head_ref = SimpleNamespace(get=lambda head=head: head)
                        attached.attach_tail_ref = SimpleNamespace(get=lambda endpoint=endpoint: endpoint)
                        attached.attach_eased_frac = frac
                        notes.append(attached)
                # Samples include exact jumps, adjacent representable times, and backwards seeks.
                for self.now in (
                    -1,
                    0,
                    1,
                    2 - 1e-10,
                    2,
                    2 + 1e-10,
                    3.9,
                    4 - 1e-10,
                    4,
                    4 + 1e-10,
                    6 - 1e-10,
                    6,
                    6 + 1e-10,
                    8,
                    9,
                    4,
                    2,
                    0,
                    8,
                    1,
                ):
                    WatchDynamicStage.update_sequential(head_stage)
                    WatchDynamicStage.update_sequential(tail_stage)
                    WatchDynamicStage.update_sequential(masked_tail_stage)
                    self.check_frame(notes)

    def test_aura_budget_matches_stage_bounds_at_steps_and_rewinds(self):
        head_stage = make_stage(1, EaseType.LINEAR)
        tail_stage = make_stage(2, EaseType.LINEAR, masking=False)
        for stage, widths in ((head_stage, (6, 12, 30, 3)), (tail_stage, (25, 175, 6, 15))):
            ref = stage.first_mask_change_ref
            for width in widths:
                ref.get().size = width
                ref = ref.get().next_ref
        head = note_view(head_stage)
        tail = note_view(tail_stage)
        attached = note_view()
        attached.is_attached = True
        attached.attach_head_ref = SimpleNamespace(get=lambda: head)
        attached.attach_tail_ref = SimpleNamespace(get=lambda: tail)
        attached.attach_eased_frac = 0.75
        for self.now in (0, 1.25, 4, 4.00001, 8, 3, 0):
            a = stage_lib.get_stage_input_props(head_stage, self.now)
            b = stage_lib.get_stage_input_props(tail_stage, self.now)
            expected = ceil(2 * (0.25 * a.width + 0.75 * b.width))
            assert attached.aura_pool_limit() == min(254, max(12, expected))
            assert tail.aura_pool_limit(self.now) == min(254, max(12, ceil(2 * b.width)))

    def test_watch_hitbox_reuses_endpoint_projection_at_requested_time(self):
        camera = stage_lib.current_layout_transform()
        shared = +layout.ElevationProjectionPreparation
        shared.prepare(camera)
        head = note_view(make_stage(1, EaseType.LINEAR))
        tail = note_view(make_stage(2, EaseType.LINEAR))
        head.elevation, tail.elevation = 0.5, 2.5
        head.beat = 1
        attached = note_view()
        attached.is_attached = True
        attached.attach_head_ref = SimpleNamespace(get=lambda: head)
        attached.attach_tail_ref = SimpleNamespace(get=lambda: tail)
        attached.attach_frac = 0.25
        attached.attach_eased_frac = 0.625
        for parent_beat in (1, 2):
            tail.beat = parent_beat
            for t in (1, 4, 4.001, 2):
                params = +layout.NoteElevationPreparation
                context = +stage_lib.InputGeometryContext
                context.time = t
                context.layout @= camera
                stage = +layout.NoteStageParams
                note_lib.note_input_geometry(attached, context, stage)
                note_lib.prepare_note_elevation(attached, camera, shared, params, stage)
                first = stage_lib.get_stage_props(head.stage_ref.get(), t).transform_params(head.elevation)
                last = stage_lib.get_stage_props(tail.stage_ref.get(), t).transform_params(tail.elevation)
                frac = attached.attach_eased_frac
                elevation_frac = attached.attach_frac if parent_beat == 1 else frac
                height = first.elevation + (last.elevation - first.elevation) * elevation_frac
                assert params.effective_elevation == height
                for target in (0, 1.5, 4):
                    a = target if parent_beat == 1 else first.elevation + (target - height)
                    b = target if parent_beat == 1 else last.elevation + (target - height)
                    expected = layout.blend_stage_transform(
                        layout.compute_stage_transform_at_elevation(camera, first, a),
                        layout.compute_stage_transform_at_elevation(camera, last, b),
                        frac,
                    )
                    assert params.at(shared, target) == expected

    def test_frame_input_cache_respects_time_frame_collisions_and_note_offsets(self):
        first = make_stage(1, EaseType.LINEAR)
        collision = make_stage(9, EaseType.LINEAR)
        note = note_view(first, lane=0.25)
        note.elevation = 2
        camera = stage_lib.current_layout_transform()
        with (
            simulation_context(),
            patch.object(stage_lib, "camera_layout_transform_at_time", return_value=camera) as sample_layout,
            patch.object(stage_lib, "get_stage_input_props", wraps=stage_lib.get_stage_input_props) as sample_stage,
        ):
            for frame, t in ((1, 4.01), (1, 4), (2, 4), (3, 2)):
                context = stage_lib.FrameInputGeometryContext.at(t, frame)
                first_sample = note_lib.basic_input_geometry(note, context)
                repeated = stage_lib.FrameInputGeometryContext.at(t, frame)
                assert note_lib.basic_input_geometry(note, repeated) == first_sample
                assert first_sample.params.elevation == 2
                assert context.stage_geometry(first).params.elevation == 0
                context.stage_geometry(collision)
                assert note_lib.basic_input_geometry(note, context) == first_sample
            assert sample_layout.call_count == 4
            assert sample_stage.call_count == 12

    def test_arbitrary_time_queries_keep_left_limit_at_event_boundaries(self):
        stage = make_stage(1, EaseType.LINEAR)
        note = note_view(stage, lane=0.5, size=0.1)
        self.now = 4
        WatchDynamicStage.update_sequential(stage)
        left = note.visual_extents_at(self.now)
        right = note.visual_extents_at(self.now, right_limit=True)
        assert left != right
        assert note.visual_extents == right
        # Reading a different time never reads the current frame cache.
        assert note.visual_extents_at(1) != right

    def test_transform_cache_refreshes_at_event_steps_and_rewinds(self):
        for easing in EaseType:
            EventRef.events = {}
            stage = make_stage(1, easing)
            stage.first_transform_change_ref = event_list(
                [
                    {
                        "time": t,
                        "ease": easing,
                        "rotate": rotation,
                        "x_lane_translate": rotation * 2,
                        "y_lane_translate": -rotation,
                        "elevation": elevation,
                        "anchor": anchor,
                    }
                    for t, rotation, elevation, anchor in zip(
                        (0, 4, 4, 8), (0, 0.7, -0.5, 0.3), (0, 2, -1, 3), (0, 1, 0, 1), strict=True
                    )
                ]
            )
            for self.now in (-1, 0, 2 - 1e-10, 2, 2 + 1e-10, 4 - 1e-10, 4, 4 + 1e-10, 6, 8, 9, 4, 0, 8, 1):
                WatchDynamicStage.update_sequential(stage)
                if not stage.props.has_transform():
                    continue
                expected = stage_lib.get_stage_props(stage, self.now, right_limit=True).stage_transform()
                for name in ("sr", "px", "py", "tx", "ty"):
                    assert getattr(stage.visual_transform, name) == getattr(expected, name)
                for name in ("a00", "a01", "a02", "a10", "a11", "a12", "elevation"):
                    assert getattr(stage.visual_transform.projection, name) == getattr(expected.projection, name)

    def test_no_event_stage_and_unstaged_note_use_default_values(self):
        stage: Any = SimpleNamespace(
            index=1,
            first_mask_change_ref=EventRef(),
            first_pivot_change_ref=EventRef(),
            first_style_change_ref=EventRef(),
            first_transform_change_ref=EventRef(),
            props=+stage_lib.StageSharedProps,
            draw_props=+stage_lib.StageProps,
            sampling_plan=stage_lib.StageSamplingPlan(True, True, True, False, False),
            sampling_span=+Interval,
            use_event_cursors=False,
            visual_transform=+layout.StageTransform,
            fever_boundary=lambda: None,
        )
        for self.now in (-1, 0, 3, 1):
            WatchDynamicStage.update_sequential(stage)
            self.check_frame([note_view(), note_view(stage, lane=2)])


if __name__ == "__main__":
    unittest.main()
