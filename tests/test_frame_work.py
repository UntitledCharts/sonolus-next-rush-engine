"""Rendering and touch fast paths must preserve frame-dependent state."""

import unittest
from itertools import pairwise
from math import cos, inf, sin
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from sonolus.script.debug import simulation_context
from sonolus.script.interval import lerp

from sekai.lib import connector as render
from sekai.lib import connector_render, layout, sim_line, timescale, timescale_consumer
from sekai.lib.connector import ConnectorVisualState, SegmentPresentation
from sekai.lib.ease import EaseType
from sekai.lib.layer import ZIndexes
from sekai.lib.layout import IDENTITY_STAGE_SCREEN_TRANSFORM, DynamicLayout
from sekai.lib.timescale import TargetPosition, TrajectoryCache
from sekai.lib.timescale_math import TimePosition
from sekai.play import connector, input_manager
from sekai.play import sim_line as play_line
from sekai.watch import sim_line as watch_line


class FrameWorkTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(simulation_context())
        DynamicLayout.progress_start = 0
        DynamicLayout.progress_cutoff = 1.1

    def test_slide_pair_reproduces_sampled_edges_and_animation_depth(self):
        style: Any = SimpleNamespace(
            normal_sprite=Mock(),
            active_sprite=Mock(is_available=True),
            alpha=0.75,
            z_normal=ZIndexes(1, 2, 3, 4),
            active_z4=7,
            quality=1,
        )
        head = SimpleNamespace(lane=-3, size=1)
        tail = SimpleNamespace(lane=2, size=1.5)
        DynamicLayout.stage_tilt = 1
        DynamicLayout.w_scale = 0.15
        DynamicLayout.h_scale = -1
        options = SimpleNamespace(connector_animation=True, alternative_approach_curve=False)
        with (
            patch.object(render, "Options", options),
            patch.object(render, "time", return_value=1),
            patch.object(render, "screen", return_value=SimpleNamespace(b=-2, t=2, l=-2, r=2)),
            patch.object(layout.ApproachCache, "at", lambda self, p: 2 ** (p - 1)),
            patch.object(render.StaticSlideCurve, "detail", return_value=5),
        ):
            curve = +render.StaticSlideCurve
            for kind in (EaseType.LINEAR, EaseType.IN_QUAD, EaseType.OUT_QUAD):
                curve.prepare(kind, head, tail)
                options.alternative_approach_curve = True
                style.normal_sprite.reset_mock()
                style.active_sprite.reset_mock()
                assert render.draw_static_slide_span(
                    curve, kind, style, ConnectorVisualState.ACTIVE, head, tail, 1, 0, 0.25
                )
                original = list(style.normal_sprite.draw.call_args_list)
                assert len(original) == 5
                options.alternative_approach_curve = False
                style.normal_sprite.reset_mock()
                style.active_sprite.reset_mock()
                assert render.draw_static_slide_span(
                    curve, kind, style, ConnectorVisualState.ACTIVE, head, tail, 1, 0, 0.25
                )
                normal, active = render.connector_opacities(0.75, 0.25)
                for sprite, z4, opacity in ((style.normal_sprite, 4, normal), (style.active_sprite, 7, active)):
                    calls = sprite.mock_calls
                    assert len(calls) <= 3
                    j = 0
                    for name, args, kwargs in calls:
                        assert kwargs == {"z": (1, 2, 2, z4), "a": opacity}
                        q = args[0]
                        segments = 1 if name == "draw" else args[3]
                        first = original[j].args[0]
                        last = original[j + segments - 1].args[0]
                        for actual, target in ((q.bl, first.bl), (q.br, first.br), (q.tl, last.tl), (q.tr, last.tr)):
                            assert abs(actual.x - target.x) < 1e-10
                            assert abs(actual.y - target.y) < 1e-10
                        for k in range(1, segments):
                            edge = original[j + k - 1].args[0]
                            t = k / segments
                            for cp, start, end, expected in (
                                (args[1], q.bl, q.tl, edge.tl),
                                (args[2], q.br, q.tr, edge.tr),
                            ):
                                u, v = (cp.x + 1) / 2, (cp.y + 1) / 2
                                control = lerp(lerp(q.bl, q.br, u), lerp(q.tl, q.tr, u), v)
                                point = lerp(lerp(start, control, t), lerp(control, end, t), t)
                                assert (point - expected).magnitude <= (1e-10 if segments == 2 else 1 / 540)
                        j += segments
                    assert j == len(original)

    def test_slide_fit_uses_three_or_four_steps_only_inside_pixel_budget(self):
        DynamicLayout.h_scale = -1.5
        DynamicLayout.w_scale = 0.12
        z = ZIndexes(1, 2, 3, 4)
        for count in (3, 4):
            for ratio, should_merge in ((0.98, True), (0.6, False)):
                sprite = Mock()
                render.draw_projected_slide(
                    -1, 0.8, 1, 1.1, 1, ratio**count, count, ratio, -1, 1, sprite, Mock(), z, z, 1, 0
                )
                if should_merge:
                    sprite.draw_curved_lr.assert_called_once()
                    assert sprite.draw_curved_lr.call_args.args[3] == count
                else:
                    assert len(sprite.mock_calls) == 2
                    assert all(call.args[3] == 2 for call in sprite.draw_curved_lr.call_args_list)

    def test_guide_pair_keeps_projected_midpoint_when_width_changes(self):
        DynamicLayout.stage_tilt = 1
        DynamicLayout.w_scale = 0.15
        DynamicLayout.h_scale = -1
        z, za = ZIndexes(1, 2, 3, 4), ZIndexes(1, 2, 3, 7)
        sprite, active = Mock(), Mock(is_available=True)
        with (
            patch.object(render, "Options", SimpleNamespace(connector_animation=True)),
            patch.object(render, "connector_animation_mix", return_value=0.999),
        ):
            for start, end in ((1, 0.49), (0.49, 1)):
                quad = layout.layout_slide_connector_segment(-2, 1, start, 3, 1.5, end)
                render.draw_connector_pair(
                    quad,
                    -1,
                    1.25,
                    0.7,
                    1,
                    0.6,
                    0,
                    ConnectorVisualState.ACTIVE,
                    sprite,
                    active,
                    z,
                    za,
                    render.ConnectorRenderCache.new(),
                )
                sprite.draw.assert_not_called()
                sprite.draw_curved_lr.assert_not_called()
                active.draw.assert_not_called()
                active.draw_curved_lr.assert_called_once()
                call = active.draw_curved_lr.call_args
                assert call.kwargs["z"] == za.tuple
                q, left, right, count = call.args
                assert count == 2
                for a, b, cp, lane in ((q.bl, q.tl, left, -2.25), (q.br, q.tr, right, 0.25)):
                    u, v = (cp.x + 1) / 2, (cp.y + 1) / 2
                    control = lerp(lerp(q.bl, q.br, u), lerp(q.tl, q.tr, u), v)
                    mid = (a + 2 * control + b) / 4
                    assert abs(mid.x - lane * 0.7 * 0.15) < 1e-10
                    assert abs(mid.y + 0.7) < 1e-10
                active.reset_mock()

    def test_guide_crossfade_preserves_combined_opacity(self):
        for alpha in (0.01, 0.2, 0.6, 1):
            for i in range(101):
                n, a = render.connector_opacities(alpha, i / 100)
                left, right = render.guide_opacities(alpha, i / 100)
                if min(n, a) > 1 / 48:
                    assert (left, right) == (n, a)
                else:
                    assert min(left, right) == 0
                    assert max(left, right) == n + a * (1 - n)

    def test_guide_pair_preserves_grid_and_final_odd_slice(self):
        assert not render.can_pair_guide_slices(1, 0, 0, 1)
        assert not render.can_pair_guide_slices(5, 3, 0, 1)
        assert not render.can_pair_guide_slices(5, 1, 0.12, 1)
        assert not render.can_pair_guide_slices(5, 1, 0.06, 2)
        assert render.can_pair_guide_slices(5, 1, 0.06, 1)
        z = ZIndexes(1, 2, 3, 4)
        sprite = Mock()
        DynamicLayout.h_scale = -1
        DynamicLayout.w_scale = 0.1
        with patch.object(layout.ApproachCache, "at", lambda self, p: p):
            for start, end in ((0.2, 0.8), (0.8, 0.2)):

                def draw(paired: bool, start=start, end=end):
                    sprite.reset_mock()
                    render.draw_lane_fade(
                        1,
                        1,
                        5,
                        start,
                        end,
                        start,
                        end,
                        +layout.ApproachCache,
                        0,
                        1,
                        0.66,
                        0.60,
                        1,
                        0,
                        1,
                        0,
                        ConnectorVisualState.WAITING,
                        sprite,
                        Mock(),
                        z,
                        z,
                        target_lane=1.5,
                        pair_slices=paired,
                    )
                    return list(sprite.draw.call_args_list)

                original, paired = draw(False), draw(True)
                assert len(original) == 5
                assert len(paired) == 3
                for i, call in enumerate(original):
                    merged = paired[i // 2]
                    assert abs(call.kwargs["a"] - merged.kwargs["a"]) <= 2 / 255
                    assert merged.args[0].bl.y <= call.args[0].bl.y
                    assert merged.args[0].tl.y >= call.args[0].tl.y
                assert original[-1] == paired[-1]

    def test_stage_strip_reuses_geometry_but_refreshes_layers_and_depth(self):
        style: Any = SimpleNamespace(
            base_kind=render.ConnectorKind.GUIDE_RED,
            normal_sprite=Mock(),
            active_sprite=Mock(is_available=True),
            alpha=0.6,
            z_normal=ZIndexes(1, 2, 3, 4),
            active_z4=5,
        )
        transform = layout.identity_stage_transform()
        transform.tx = 0.2
        stage = SimpleNamespace(
            props=SimpleNamespace(pivot_lane=1, note_alpha=0.8, has_transform=lambda: True),
            projection_revision=1,
            visual_transform=transform,
            visual_screen_transform=layout.StageScreenTransform(1, 0, 0.2, 0, 1, 0.1, 0.3),
        )
        head = SimpleNamespace(
            stage_ref=Mock(get=Mock(return_value=stage)),
            target_time=3,
            rel_lane=-1,
            size=0.5,
            segment_alpha=0.5,
        )
        DynamicLayout.w_scale = 0.1
        DynamicLayout.width_offset = 1
        DynamicLayout.h_scale = -1
        viewport = SimpleNamespace(b=-1, t=1, l=-1, r=1)
        with (
            patch.object(render, "time", return_value=4),
            patch.object(render, "screen", return_value=viewport),
            patch.object(layout, "screen", return_value=viewport),
            patch.object(layout.ApproachCache, "at", lambda self, p: p),
            patch.object(layout, "current_stage_tilt", return_value=0),
            patch.object(render, "Options", SimpleNamespace(connector_animation=True)),
            patch.object(render, "connector_animation_mix") as phase,
            patch.object(
                render, "layout_slide_connector_segment", wraps=render.layout_slide_connector_segment
            ) as project,
        ):
            strip = +render.StageStripCache

            def draw_strip(start=0.2, end=0.7, state=ConnectorVisualState.WAITING):
                render.draw_stage_strip(style, head, start, end, strip, state, head.target_time)

            normal = style.normal_sprite.draw
            active = style.active_sprite.draw
            for mix in (0, 0.01, 0.5, 0.99, 1):
                normal.reset_mock()
                active.reset_mock()
                phase.return_value = mix
                draw_strip(0.2, 0.7)
                n, a = render.connector_opacities(0.24, mix)
                assert normal.call_count == int(mix <= 0.5)
                assert active.call_count == int(mix >= 0.5)
                for draw, alpha, z4 in ((normal, n, 4), (active, a, 5)):
                    if draw.called:
                        call = draw.call_args
                        assert call.kwargs["z"] == (1, 2.3, -1, z4)
                        assert call.kwargs["a"] == (alpha if mix == 0.5 else n + a * (1 - n))
                        assert abs(call.args[0].bl.x - 0.15) < 1e-10
                        assert abs(call.args[0].bl.y + 0.6) < 1e-10
            normal.reset_mock()
            active.reset_mock()
            project.assert_called_once()
            # Opacity, release and animation change without moving the strip.
            stage.props.note_alpha = 0.5
            for kind in (
                render.ConnectorKind.ACTIVE_NORMAL,
                render.ConnectorKind.ACTIVE_CRITICAL,
                render.ConnectorKind.DAMAGE,
            ):
                style.base_kind = kind
                draw_strip(state=ConnectorVisualState.INACTIVE)
                assert normal.call_args.kwargs["a"] == 0.15
                draw_strip(state=ConnectorVisualState.ACTIVE)
                assert active.call_args.kwargs["a"] == 0.3
            project.assert_called_once()
            stage.props.pivot_lane += 0.5
            draw_strip()
            assert project.call_count == 2
            draw_strip(0.7, 0.2)
            assert project.call_count == 3
            normal.reset_mock()
            active.reset_mock()
            stage.projection_revision += 1
            stage.visual_screen_transform.a02 = 3
            draw_strip(0.7, 0.2)
            draw_strip(1.2, 1.5)
            normal.assert_not_called()
            active.assert_not_called()
            # Removing the stage transform must discard both translation and depth.
            stage.props.has_transform = lambda: False
            draw_strip(0.7, 0.2)
            assert normal.call_args.kwargs["z"] == (1, 2, -1, 4)
            assert project.call_count == 5
            DynamicLayout.revision += 1
            draw_strip(0.7, 0.2)
            assert project.call_count == 6
            with patch.object(render, "Options", SimpleNamespace(connector_animation=True, disable_fake_notes=True)):
                normal.reset_mock()
                style.base_kind = render.ConnectorKind.FAKE_ACTIVE_CRITICAL
                draw_strip(state=ConnectorVisualState.INACTIVE)
                active.assert_not_called()
                normal.assert_not_called()

    def test_stage_guide_requires_a_single_uniform_unattached_segment(self):
        no_ref = SimpleNamespace(index=0)
        ref = SimpleNamespace(index=1)
        other = SimpleNamespace(index=2)
        bar = SimpleNamespace(
            shared_stage_transform=True,
            active_head_ref=no_ref,
            active_tail_ref=no_ref,
            head_ref=ref,
            segment_head_ref=ref,
            tail_ref=other,
            segment_tail_ref=other,
            ease_over_elevation=False,
            ease_type=EaseType.LINEAR,
            render_info=SimpleNamespace(base_kind=render.ConnectorKind.GUIDE_RED),
        )
        head = SimpleNamespace(
            stage_ref=ref,
            elevation=0,
            active_head_ref=no_ref,
            segment_through_judge_line=True,
            segment_presentation=SegmentPresentation.DEFAULT,
            target_time=1,
            rel_lane=0,
            size=1,
            segment_alpha=0.5,
        )
        tail = SimpleNamespace(target_time=2, rel_lane=0, size=1, segment_alpha=0.5)
        assert render.is_stage_strip(bar, head, tail)
        head.active_head_ref = ref
        assert render.is_stage_strip(bar, head, tail)
        with patch.object(head, "active_head_ref", other):
            assert not render.is_stage_strip(bar, head, tail)
        for obj, field, value in (
            (bar, "shared_stage_transform", False),
            (bar, "ease_type", EaseType.IN_QUAD),
            (bar, "active_head_ref", ref),
            (bar, "segment_tail_ref", ref),
            (head, "segment_through_judge_line", False),
            (head, "elevation", 1),
            (tail, "size", 2),
            (tail, "rel_lane", -1),
            (tail, "segment_alpha", 1),
        ):
            with patch.object(obj, field, value):
                assert not render.is_stage_strip(bar, head, tail)

        bar.segment_head = head
        bar.active_head_ref = ref
        head.segment_through_judge_line = False
        tail.segment_alpha = 0
        for kind in (
            render.ConnectorKind.ACTIVE_NORMAL,
            render.ConnectorKind.ACTIVE_CRITICAL,
            render.ConnectorKind.DAMAGE,
            render.ConnectorKind.FAKE_ACTIVE_NORMAL,
            render.ConnectorKind.FAKE_ACTIVE_CRITICAL,
            render.ConnectorKind.FAKE_DAMAGE,
        ):
            bar.render_info.base_kind = kind
            assert render.is_stage_strip(bar, head, tail)
            with patch.object(head, "segment_presentation", SegmentPresentation.FULL_SCREEN):
                assert not render.is_stage_strip(bar, head, tail)

    def test_shared_progress_respects_reverse_freeze_and_event_boundaries(self):
        group: Any = SimpleNamespace(index=1)
        prepared = SimpleNamespace(
            time_valid=True,
            last_updated=10,
            current_event=7,
            current_constant=True,
            current_speed=-2,
            effective_preempt=0.5,
            has_scroll=False,
            coordinate=TimePosition.of(20),
        )
        head = TargetPosition(7, TimePosition.of(20))
        tail = TargetPosition(7, TimePosition.of(20.125))
        with (
            patch.object(timescale, "_require_group", return_value=prepared),
            patch.object(timescale, "Options", SimpleNamespace(disable_timescale=False)),
        ):

            def progress():
                return timescale.shared_connector_progress(group, head, tail, 9.75, 10.125, 10)

            assert progress() == (True, 0, 1.5)
            prepared.current_constant = False
            assert not progress()[0]
            prepared.current_constant = True
            tail.event_ref = 8
            assert not progress()[0]
            prepared.current_speed = 0
            assert progress() == (True, 1, 0.75)
            prepared.has_scroll = True
            assert not progress()[0]

    def test_projected_guide_error_stays_within_quality_budget(self):
        # The distance to a chord, measured perpendicular to the edge in screen space.
        for kind in (EaseType.LINEAR, EaseType.IN_QUAD, EaseType.OUT_QUAD, EaseType.OUT_IN_QUAD, EaseType.IN_OUT_SINE):
            for dx, dy in ((0.005, 0.3), (0.3, 0.004), (0.08, 0.05), (0.11, 0.041), (1.5, 0.5)):
                for quality in (0.5, 1, 2):
                    count = render.elevated_guide_count(kind, dx, dy, quality)
                    if count == 0:
                        continue  # delegated to the generic sampler
                    tolerance = render.CONNECTOR_CURVE_ERROR / (2 * quality**2)
                    for i in range(count):
                        lo = render.ease(kind, i / count)
                        hi = render.ease(kind, (i + 1) / count)
                        width = (hi - lo) * dx
                        height = dy / count
                        length = (width**2 + height**2) ** 0.5
                        for j in range(1, 32):
                            f = j / 32
                            x = (render.ease(kind, (i + f) / count) - lo) * dx
                            assert abs(x - f * width) * height <= (tolerance + 1e-10) * length
        assert render.elevated_guide_count(EaseType.OUT_QUAD, 0.05, 0.1, 1) == 3
        assert render.elevated_guide_count(EaseType.OUT_IN_QUAD, 1, 1, 1) == 0

    def test_projected_guide_preserves_endpoints_depth_and_opacity(self):
        style: Any = SimpleNamespace(normal_sprite=Mock(), active_sprite=Mock(is_available=True), alpha=0.6, quality=1)
        head = layout.identity_stage_transform()
        tail = layout.identity_stage_transform()
        head.projection.elevation = -0.5
        tail.projection.elevation = 0.5
        tail.projection.a12 = 0.2
        z = ZIndexes(16, 1, 2, 3)
        DynamicLayout.w_scale = 0.12
        with (
            patch.object(render, "approach", return_value=1.0),
            patch.object(render, "tilt_width_factor", return_value=1.0),
            patch.object(render, "screen", return_value=SimpleNamespace(b=-1, t=1, l=-1, r=1)),
        ):
            assert render.draw_elevated_connector(
                style, ConnectorVisualState.WAITING, EaseType.IN_OUT_SINE, -1, 1, 1, 1, 0.7, 0.5, 1, head, tail, z, z, 0
            )
        calls = style.normal_sprite.draw.call_args_list
        assert len(calls) > 1
        assert calls[0].args[0].bl.x == -0.24
        assert calls[-1].args[0].tr.x == 0.24
        assert calls[0].kwargs["z"] == (16, 0.5, 2, 3)
        assert all(call.kwargs["a"] == 0.3 for call in calls)
        for a, b in pairwise(calls):
            assert a.args[0].tl == b.args[0].bl
            assert a.args[0].tr == b.args[0].br

    def test_staged_slide_preserves_active_and_released_layers(self):
        style: Any = SimpleNamespace(normal_sprite=Mock(), active_sprite=Mock(is_available=True), alpha=0.6, quality=1)
        head = layout.identity_stage_transform()
        tail = layout.identity_stage_transform()
        tail.projection.a12 = 0.25
        tail.projection.elevation = 1
        z, za = ZIndexes(16, 1, 2, 3), ZIndexes(16, 1, 2, 4)
        DynamicLayout.w_scale = 0.12
        with (
            patch.object(render, "approach", return_value=1.0),
            patch.object(render, "tilt_width_factor", return_value=1.0),
            patch.object(render, "screen", return_value=SimpleNamespace(b=-1, t=1, l=-1, r=1)),
            patch.object(render, "Options", SimpleNamespace(connector_animation=True)),
            patch.object(render, "connector_animation_mix", return_value=0.97),
        ):
            for state in (ConnectorVisualState.ACTIVE, ConnectorVisualState.INACTIVE):
                assert render.draw_elevated_connector(
                    style, state, EaseType.LINEAR, -1, 1, 1, 1, 0.7, 1, 1, head, tail, z, za, 0, slide=True
                )
        style.active_sprite.draw.assert_called_once()
        style.normal_sprite.draw.assert_called_once()
        assert style.active_sprite.draw.call_args.kwargs == {"z": za.tuple, "a": 0.6}
        assert style.normal_sprite.draw.call_args.kwargs == {"z": z.tuple, "a": 0.3}

    def test_slide_culling_preserves_wide_and_entering_strips(self):
        style: Any = SimpleNamespace(
            normal_sprite=Mock(),
            active_sprite=Mock(),
            alpha=0.6,
            quality=1,
            z_normal=ZIndexes(16, 1, 2, 3),
            active_z4=4,
        )
        DynamicLayout.w_scale = 0.12
        DynamicLayout.h_scale = -1
        DynamicLayout.stage_tilt = 1
        curve = +render.StaticSlideCurve
        with (
            patch.object(render, "screen", return_value=SimpleNamespace(b=-1, t=1, l=-1, r=1)),
            patch.object(layout.ApproachCache, "at", lambda self, p: p),
            patch.object(render, "Options", SimpleNamespace(alternative_approach_curve=True)),
            patch.object(render, "time", return_value=0),
        ):
            for lane, size, tail_lane, visible in (
                (24, 1, 24, False),
                (-24, 1, -24, False),
                (12, 4, 12, True),
                (24, 1, 0, True),
            ):
                head = SimpleNamespace(lane=lane, size=size)
                tail = SimpleNamespace(lane=tail_lane, size=size)
                curve.prepare(EaseType.LINEAR, head, tail)
                style.normal_sprite.reset_mock()
                assert render.draw_static_slide_span(
                    curve, EaseType.LINEAR, style, ConnectorVisualState.WAITING, head, tail, 0.9, 0.7, 0
                )
                assert style.normal_sprite.draw.called == visible

    def test_static_curve_keeps_general_subdivision_estimate(self):
        head = SimpleNamespace(lane=-2.5, size=1.5)
        tail = SimpleNamespace(lane=3.5, size=0.75)
        DynamicLayout.w_scale = 0.15
        for kind in (EaseType.LINEAR, EaseType.IN_QUAD, EaseType.OUT_QUAD):
            curve = +render.StaticSlideCurve
            curve.prepare(kind, head, tail)
            for start, end in ((0.1, 0.3), (0.99, 0.95), (0.5, 0.5), (0, 1)):
                expected = render.connector_curve_detail(kind, 0, 1, 0, 1, 6.75, 5.25, start, end)
                assert curve.detail(layout.tilt_width_factor(start), layout.tilt_width_factor(end)) == expected

    def test_sliced_note_matches_full_projection_with_and_without_rotation(self):
        DynamicLayout.w_scale = 0.13
        DynamicLayout.h_scale = -1.5
        DynamicLayout.t = 0.7
        DynamicLayout.x_translate = 0.1
        for angle in (0.0, 0.35):
            DynamicLayout.rotate_cos = cos(angle)
            DynamicLayout.rotate_sin = sin(angle)
            for l, r, travel in ((-6, -4, 0.4), (1, 1.1, 0.83), (0, 0, 1), (-3, 5, 0.95)):
                left, middle, right = layout.layout_note_body_slices_by_edges(l, r, travel)
                span = r - l
                width = max(
                    ((span - 1) * layout.NOTE_SPAN_WIDTH + layout.NOTE_BASE_WIDTH)
                    / (2 * layout.NOTE_REFERENCE_LANE_WIDTH),
                    0,
                )
                cap = min(
                    layout.NOTE_TEXTURE_CAP_WIDTH
                    / (layout.NOTE_REFERENCE_PIXELS_PER_UNIT * layout.NOTE_REFERENCE_LANE_WIDTH),
                    width,
                )
                fraction = cap / max(2 * width, 1e-9)
                full = layout.layout_note_body_quad(
                    (l + r) / 2, span, width, 0, 1 - 2 * layout.NOTE_VERTICAL_INSET, travel
                )
                for a, b, outer_l, inner_l, inner_r, outer_r in (
                    (full.bl, full.br, left.bl, middle.bl, middle.br, right.br),
                    (full.tl, full.tr, left.tl, middle.tl, middle.tr, right.tr),
                ):
                    assert inner_l == lerp(a, b, fraction)
                    assert inner_r == lerp(b, a, fraction)
                    assert outer_l == lerp(inner_l, a, layout.NOTE_CAP_INVERSE_SCALE)
                    assert outer_r == lerp(inner_r, b, layout.NOTE_CAP_INVERSE_SCALE)
                assert left.br == middle.bl
                assert middle.tr == right.tl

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
            patch.object(render, "screen", return_value=SimpleNamespace(b=-2, t=2, l=-2, r=2)),
            patch.object(render, "Options", SimpleNamespace(connector_animation=True)),
            patch.object(render.StaticSlideCurve, "detail", side_effect=[33, 1, 0]),
        ):

            def draw(start: float, end: float, state: ConnectorVisualState = ConnectorVisualState.ACTIVE):
                return render.draw_static_slide_span(
                    +render.StaticSlideCurve, EaseType.LINEAR, style, state, note, note, start, end, 0.25
                )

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
            patch.object(sim_line, "static_note_progress", side_effect=[-1, 0.5]) as progress,
            patch.object(sim_line, "ActiveSkin", skin),
            patch.object(sim_line, "approach", return_value=0.25),
            patch.object(sim_line, "layout_sim_line", return_value=+sim_line.Quad) as layout,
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

    def test_attachment_progress_at_judgment_and_on_rewind(self):
        head = SimpleNamespace(beat=1, target_time=2)
        tail = SimpleNamespace(beat=2, target_time=4)
        note = SimpleNamespace(
            is_attached=True,
            attach_head_ref=SimpleNamespace(get=lambda: head),
            attach_tail_ref=SimpleNamespace(get=lambda: tail),
            head_ease_frac=0.75,
        )
        first, second = +TrajectoryCache, +TrajectoryCache
        with patch.object(
            timescale_consumer, "_basic_progress", side_effect=lambda n, cache, now: 0.5 if n is head else 0.25
        ) as sample:
            for now, expected, calls in ((1, 0.3125, 2), (2, 0.4375, 1), (3, 0.625, 1), (1, 0.3125, 2)):
                sample.reset_mock()
                assert timescale_consumer.note_progress(note, first, second, now) == expected
                assert sample.call_count == calls
            tail.beat = head.beat
            tail.target_time = head.target_time
            for now in (2, 3):
                sample.reset_mock()
                assert timescale_consumer.note_progress(note, first, second, now) == 1
                sample.assert_not_called()
            assert timescale_consumer.note_progress(note, first, second, 1) == 0.3125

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
            static_slide=False,
            simple_guide=False,
            stage_strip=False,
            paired_progress=False,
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
            patch.object(connector_render, "note_visual_progress", side_effect=[-1, -0.1]),
        ):
            connector.Connector.update_parallel(obj)
        obj.draw_hitbox.assert_called_once()
        obj.draw_fake_damage_head.assert_called_once()

        # A shared transform at equal progress collapses before either transform is read.
        obj.shared_stage_transform = True
        with (
            patch.object(connector, "time", return_value=0),
            patch.object(connector, "offset_adjusted_time", return_value=0),
            patch.object(connector_render, "note_visual_progress", return_value=0.5),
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
