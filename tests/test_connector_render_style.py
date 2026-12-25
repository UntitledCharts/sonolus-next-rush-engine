"""Prepared connector styles preserve compiled drawing across states and rewinds."""

import gzip
import struct
import unittest
from math import isclose
from typing import Any, cast

from sonolus.backend.blocks import PlayBlock
from sonolus.backend.interpret import Interpreter
from sonolus.backend.node import FunctionNode
from sonolus.backend.ops import Op
from sonolus.build.engine import package_engine, unpackage_data
from sonolus.script.archetype import PlayArchetype, entity_memory, imported
from sonolus.script.engine import EngineData, PlayMode

from sekai.lib.connector import (
    ConnectorKind,
    ConnectorLayer,
    ConnectorRenderInfo,
    ConnectorVisualState,
    SegmentPresentation,
    draw_connector,
    get_connector_render_info,
)
from sekai.lib.ease import EaseType
from sekai.lib.layout import DynamicLayout, blend_stage_transform, identity_stage_transform
from sekai.lib.options import Options
from sekai.lib.skin import BaseSkin, init_skin
from sekai.lib.stage import VisualMask


class RenderStyleProbe(PlayArchetype):
    kind: ConnectorKind = imported()
    layer: ConnectorLayer = imported()
    state: ConnectorVisualState = imported()
    presentation: SegmentPresentation = imported()
    ease_type: EaseType = imported()
    head_lane: float = imported()
    head_size: float = imported()
    tail_lane: float = imported()
    tail_size: float = imported()
    head_progress: float = imported()
    head_time: float = imported()
    head_frac: float = imported()
    segment_lane: float = imported()
    tail_progress: float = imported()
    duration: float = imported()
    geometry: int = imported()
    style: ConnectorRenderInfo = entity_memory()

    def preprocess(self):
        init_skin()
        DynamicLayout.progress_start = 0
        DynamicLayout.progress_cutoff = 1.1
        DynamicLayout.t = 0.7
        DynamicLayout.w_scale = 0.12
        DynamicLayout.h_scale = -1.4
        DynamicLayout.stage_tilt = 1
        DynamicLayout.size_zoom = 1
        DynamicLayout.rotate = 0
        DynamicLayout.rotate_sin = 0
        DynamicLayout.rotate_cos = 1

    def initialize(self):
        self.style = get_connector_render_info(self.kind, self.layer, 10, self.segment_lane)


def render_probe(probe, renderer, style=None):
    head = identity_stage_transform()
    tail = identity_stage_transform()
    if probe.geometry in {1, 2, 4}:
        head.sr = 0.4
        head.tx = 0.2
        head.projection.elevation = 1
        tail @= head
        if probe.geometry == 2:
            tail.sr = -0.2
            tail.ty = 0.2
        if probe.geometry == 4:
            tail.projection.a12 = 0.2
            tail.projection.elevation = 2
    bar = probe.geometry in {5, 6, 7, 8, 9, 10}
    if bar:
        head.projection.elevation = 5.375
        head.projection.a12 = 0.6
        tail @= head
        tail.ty = -0.24
        if probe.geometry == 7:
            tail.sr = 0.75
        elif probe.geometry == 9:
            tail.ty = 0
        elif probe.geometry == 10:
            tail.ty = -1e-6
    mask = VisualMask(-2, 2, probe.geometry in {3, 8}, 1)

    def elevation_transform(interp_frac, elevation_frac):
        return blend_stage_transform(head, tail, elevation_frac)

    renderer(
        kind=probe.kind,
        visual_state=probe.state,
        ease_type=probe.ease_type,
        head_lane=probe.head_lane,
        head_size=probe.head_size,
        head_visual_progress=probe.head_progress,
        head_target_time=probe.head_time,
        head_ease_frac=probe.head_frac,
        tail_lane=probe.tail_lane,
        tail_size=probe.tail_size,
        tail_visual_progress=probe.tail_progress,
        tail_target_time=10 + probe.duration,
        tail_ease_frac=1,
        segment_head_target_time=10,
        segment_head_lane=probe.segment_lane,
        segment_head_alpha=1 if bar else 0.4,
        segment_tail_target_time=10 + probe.duration,
        segment_tail_alpha=0.5 if bar else 0.9,
        head_alpha_frac=0.0 if bar else -1.0,
        tail_alpha_frac=1.0 if bar else -1.0,
        layer=probe.layer,
        presentation=probe.presentation,
        bypass_tail_target_time_check=True,
        head_transform=head,
        tail_transform=tail,
        head_note_alpha=1,
        tail_note_alpha=1,
        head_mask=mask,
        tail_mask=mask,
        shared_transform=probe.geometry in {0, 1, 3},
        ease_over_elevation=probe.geometry == 4 or bar,
        unattached_endpoints=bar and probe.geometry != 6,
        elevation_transform=elevation_transform,
        render_info=style,
    )


class UncachedStyleProbe(RenderStyleProbe):
    def update_parallel(self):
        render_probe(self, draw_connector)


class CachedStyleProbe(RenderStyleProbe):
    def update_parallel(self):
        render_probe(self, draw_connector, self.style)


class RenderCounter(Interpreter):
    def __init__(self, missing_sprites=False):
        super().__init__()
        self.ops = 0
        self.draws = []
        self.missing_sprites = missing_sprites

    def run(self, node):
        if isinstance(node, FunctionNode):
            self.ops += 1
            if node.func in (Op.Draw, Op.DrawCurvedLR):
                self.draws.append([self.run(arg) for arg in node.args])
                return 0
            if node.func == Op.HasSkinSprite:
                sprite_id = self.run(node.args[0])
                return int(sprite_id >= 0 and (not self.missing_sprites or sprite_id % 3 == 0))
        return super().run(node)


def load_probe(archetypes):
    packaged = package_engine(EngineData(play=PlayMode(archetypes=archetypes)))
    payload = cast(dict[str, Any], unpackage_data(packaged.play_data))
    nodes = []
    for node in payload["nodes"]:
        nodes.append(
            node["value"] if "value" in node else FunctionNode(Op(node["func"]), tuple(nodes[i] for i in node["args"]))
        )
    raw_rom = gzip.decompress(packaged.rom)
    rom = list(struct.unpack(f"<{len(raw_rom) // 4}f", raw_rom))
    return payload, nodes, rom


def prepare_probe(compiled, archetype_index, values, *, missing_sprites=False, options=None):
    payload, nodes, rom = compiled
    runner = RenderCounter(missing_sprites)
    runner.blocks = {block: [0.0] * 8192 for block in PlayBlock}
    runner.blocks[PlayBlock.EngineRom] = rom
    runner.blocks[PlayBlock.RuntimeEnvironment][:3] = [0, 16 / 9, 0]
    for name, field in vars(type(Options)).items():
        if hasattr(field, "info") and hasattr(field, "index"):
            runner.set(PlayBlock.LevelOption, field.index, (options or {}).get(name, field.info.default))
    archetype = payload["archetypes"][archetype_index]
    for field in archetype["imports"]:
        runner.set(PlayBlock.EntityData, field["index"], values[field["name"]])
    runner.run(nodes[archetype["preprocess"]["index"]])
    runner.set(PlayBlock.RuntimeUpdate, 0, 3)  # Prepare at a different time from every render sample.
    runner.run(nodes[archetype["initialize"]["index"]])
    return runner, nodes[archetype["updateParallel"]["index"]]


def default_probe_values(**overrides):
    return {
        "kind": ConnectorKind.ACTIVE_NORMAL,
        "layer": ConnectorLayer.TOP,
        "state": ConnectorVisualState.WAITING,
        "presentation": SegmentPresentation.DEFAULT,
        "ease_type": EaseType.IN_QUAD,
        "head_lane": -4,
        "head_size": 1,
        "tail_lane": 4,
        "tail_size": 2,
        "head_progress": 1,
        "head_time": 10,
        "head_frac": 0,
        "segment_lane": -4,
        "tail_progress": 0.2,
        "duration": 1,
        "geometry": 0,
    } | overrides


class ConnectorRenderStyleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.compiled = load_probe([UncachedStyleProbe, CachedStyleProbe])

    def assert_render_equal(self, values, *, missing_sprites=False, options=None):
        before, before_node = prepare_probe(self.compiled, 0, values, missing_sprites=missing_sprites, options=options)
        after, after_node = prepare_probe(self.compiled, 1, values, missing_sprites=missing_sprites, options=options)
        stored_style = after.blocks[PlayBlock.EntityMemory].copy()
        for now in (9, 10.5, 9.5, 10.75):
            for runner, node in ((before, before_node), (after, after_node)):
                runner.set(PlayBlock.RuntimeUpdate, 0, now)
                runner.draws.clear()
                runner.ops = 0
                runner.run(node)
            assert before.draws == after.draws
            assert stored_style == after.blocks[PlayBlock.EntityMemory]

    def test_all_kinds_layers_and_states_keep_sprite_and_depth_order(self):
        for index, kind in enumerate(ConnectorKind):
            with self.subTest(kind=kind):
                self.assert_render_equal(
                    default_probe_values(
                        kind=kind,
                        layer=list(ConnectorLayer)[index % len(ConnectorLayer)],
                        state=list(ConnectorVisualState)[index % len(ConnectorVisualState)],
                    )
                )

    def test_geometry_animation_options_and_missing_skin_fallbacks(self):
        for geometry in range(5):
            for presentation in SegmentPresentation:
                for missing_sprites in (False, True):
                    with self.subTest(geometry=geometry, presentation=presentation, missing_sprites=missing_sprites):
                        self.assert_render_equal(
                            default_probe_values(
                                kind=ConnectorKind.FAKE_ACTIVE_CRITICAL_BLUE,
                                geometry=geometry,
                                presentation=presentation,
                                state=ConnectorVisualState.ACTIVE,
                                ease_type=EaseType.IN_OUT_STEP if geometry == 3 else EaseType.OUT_QUAD,
                            ),
                            missing_sprites=missing_sprites,
                            options={
                                "slide_quality": 2,
                                "slide_alpha": 0.6,
                                "alternative_approach_curve": geometry == 2,
                            },
                        )

    def test_disabled_fake_notes_and_zero_alpha_still_hide_connectors(self):
        for options in ({"disable_fake_notes": True}, {"slide_alpha": 0}):
            self.assert_render_equal(default_probe_values(kind=ConnectorKind.FAKE_ACTIVE_NORMAL), options=options)

    def test_only_default_guides_use_the_active_color_after_the_chain_head(self):
        values = default_probe_values(kind=ConnectorKind.GUIDE_GREEN, state=ConnectorVisualState.WAITING)
        for presentation in SegmentPresentation:
            runner, node = prepare_probe(self.compiled, 1, values | {"presentation": presentation})
            for now, active in ((10, False), (10.25, True), (10.75, True), (10.1, False)):
                runner.set(PlayBlock.RuntimeUpdate, 0, now)
                runner.draws.clear()
                runner.run(node)
                visible = [row[0] for row in runner.draws if row[10] > 1e-8]
                assert (BaseSkin.guide_green_active.id in visible) == (
                    presentation == SegmentPresentation.DEFAULT and active
                )
                assert visible

    def test_same_beat_guide_preserves_bisection_opacity_and_depth(self):
        # No Signal's straight bars join translated stages at equal height.
        values = default_probe_values(
            kind=ConnectorKind.GUIDE_NEUTRAL,
            ease_type=EaseType.LINEAR,
            head_lane=6.125,
            tail_lane=6.125,
            head_size=0.125,
            tail_size=0.125,
            head_progress=1,
            tail_progress=1,
            duration=0,
        )

        def render(geometry, alpha, quality, now: float = 9, animation=True):
            runner, node = prepare_probe(
                self.compiled,
                1,
                values | {"geometry": geometry},
                options={"guide_alpha": alpha, "guide_quality": quality, "connector_animation": animation},
            )
            runner.set(PlayBlock.RuntimeUpdate, 0, now)
            runner.ops = 0
            runner.run(node)
            return runner

        for alpha, quality, count in ((0.6, 1, 32), (1, 2, 128), (0.35, 0.5, 16), (0, 1, 0)):
            runner = render(5, alpha, quality)
            assert len(runner.draws) == count
            for i, row in enumerate(runner.draws):
                assert isclose(row[10], alpha * (1 - 0.5 * (i + 0.5) / count))
                assert isclose(row[2], -0.1 - 0.24 * i / count)
                assert isclose(row[4], -0.1 - 0.24 * (i + 1) / count)
        fast = render(5, 0.6, 1)
        generic = render(6, 0.6, 1)
        assert fast.ops * 2 < generic.ops
        assert fast.draws[0][9] == generic.draws[0][9]
        assert fast.draws[0][11:] == generic.draws[0][11:]
        assert render(7, 0.6, 1).draws != fast.draws
        assert not render(8, 0.6, 1).draws
        # Coincident edges have no area. Even a subpixel separation must keep every slice.
        collapsed = render(9, 0.6, 1)
        assert not collapsed.draws
        assert collapsed.ops * 2 < fast.ops
        assert len(render(10, 0.6, 1).draws) == 32
        # Halfway through the fade, each slice uses the same mix but its own opacity.
        animated = render(5, 0.6, 1, now=10.375)
        assert len(animated.draws) == 64
        for i, row in enumerate(fast.draws):
            normal, active = animated.draws[2 * i : 2 * i + 2]
            assert normal[1:9] == active[1:9] == row[1:9]
            assert isclose(normal[10], row[10] / 2)
            assert isclose(active[10], row[10] / 2 / (1 - normal[10] * 0.8))
        assert [q[10] for q in render(5, 0.6, 1, now=10.375, animation=False).draws] == [q[10] for q in fast.draws]

    def test_lane_fade_matches_generic_samples_in_both_directions(self):
        # With constant lane and width, changing the easing must not move an edge.
        # A quadratic ease forces the generic renderer with the same alpha grid.
        for start, end in [(1, 0.2), (0.2, 1), (1.2, -0.2)]:
            for now, quality, animation in [(9, 1, True), (10.375, 2, True), (10.375, 0.5, False)]:
                with self.subTest(start=start, end=end, now=now, quality=quality):
                    runners = []
                    for easing in (EaseType.LINEAR, EaseType.IN_QUAD):
                        values = default_probe_values(
                            kind=ConnectorKind.GUIDE_RED,
                            ease_type=easing,
                            head_lane=-4,
                            tail_lane=-4,
                            head_size=1,
                            tail_size=1,
                            head_progress=start,
                            tail_progress=end,
                        )
                        runner, node = prepare_probe(
                            self.compiled,
                            1,
                            values,
                            options={"guide_quality": quality, "connector_animation": animation},
                        )
                        runner.set(PlayBlock.RuntimeUpdate, 0, now)
                        runner.ops = 0
                        runner.run(node)
                        runners.append(runner)
                    fast, generic = runners
                    assert len(fast.draws) > 1
                    assert fast.draws == generic.draws
                    assert fast.ops < generic.ops

    def test_active_slide_layers_keep_phase_and_inactive_brightness(self):
        for kind in (ConnectorKind.ACTIVE_NORMAL, ConnectorKind.ACTIVE_CRITICAL):

            def draw(state, now, animation=True, kind=kind):
                runner, node = prepare_probe(
                    self.compiled,
                    1,
                    default_probe_values(kind=kind, state=state),
                    options={"slide_alpha": 0.6, "connector_animation": animation},
                )
                runner.set(PlayBlock.RuntimeUpdate, 0, now)
                runner.run(node)
                return runner.draws

            waiting = draw(ConnectorVisualState.WAITING, 10)
            assert waiting
            assert draw(ConnectorVisualState.ACTIVE, 10.001) == draw(ConnectorVisualState.WAITING, 10.001)
            assert draw(ConnectorVisualState.ACTIVE, 10.25, animation=False) == draw(
                ConnectorVisualState.WAITING, 10.25
            )
            peak = draw(ConnectorVisualState.ACTIVE, 10.249)
            half = draw(ConnectorVisualState.ACTIVE, 10.125)
            released = draw(ConnectorVisualState.INACTIVE, 10.125)
            assert len(released) == len(peak) == len(waiting)
            assert len(half) == 2 * len(waiting)
            for i, row in enumerate(waiting):
                normal, active = half[2 * i : 2 * i + 2]
                assert normal[0] == row[0] != peak[i][0] == active[0]
                assert peak[i][1:10] == normal[1:10] == active[1:10] == row[1:10]
                assert peak[i][11:-2] == active[11:-2]
                assert peak[i][-1] == active[-1]
                assert isclose(peak[i][10], row[10])
                assert isclose(normal[10], row[10] / 2)
                assert isclose(active[10], normal[10] / (1 - normal[10] * 0.8))
                assert isclose(released[i][10], row[10] / 2)

    def test_slide_pairing_respects_stage_depth_and_mask_boundaries(self):
        # Damage uses the same geometry sampler without merging. Compare the
        # projected edges, including partial slices created by the clipper.
        base_depth = 0.0
        for geometry in (0, 1, 2, 3):

            def draw(kind, geometry=geometry):
                runner, node = prepare_probe(
                    self.compiled,
                    1,
                    default_probe_values(kind=kind, geometry=geometry, head_size=0.35, tail_size=0.35),
                    options={"slide_quality": 2},
                )
                runner.set(PlayBlock.RuntimeUpdate, 0, 9)
                runner.run(node)
                return runner.draws

            reference = draw(ConnectorKind.DAMAGE)
            merged = draw(ConnectorKind.ACTIVE_CRITICAL)
            assert reference
            assert merged
            if geometry == 2:
                # Different endpoint transforms must remain separate.
                assert [r[1:9] for r in merged] == [r[1:9] for r in reference]
                continue
            assert len(merged) < len(reference), (geometry, len(merged), len(reference))
            assert merged[0][1:3] == reference[0][1:3]
            assert merged[-1][3:7] == reference[-1][3:7]
            # Slide and damage use different base layers. Only the stage
            # elevation should change the depth of a slide.
            if geometry == 0:
                base_depth = merged[0][-3]
            assert {r[-3] for r in merged} == {base_depth + (1 if geometry == 1 else 0)}
            if geometry == 1:
                # A shared stage rotates both sides. Reconstruct the original
                # middle edge using the two normalized quadratic controls.
                i = 0
                for row in merged:
                    assert row[1:3] == reference[i][1:3]
                    if len(row) == 19:
                        assert row[11] == 2
                        for side, (u, v) in enumerate(((row[12], row[13]), (row[14], row[15]))):
                            u, v = (u + 1) / 2, (v + 1) / 2
                            for axis in (1, 2):
                                bl, tl, tr, br = row[axis : axis + 8 : 2]
                                control = (bl * (1 - u) + br * u) * (1 - v) + (tl * (1 - u) + tr * u) * v
                                ends = (bl + tl) if side == 0 else (br + tr)
                                assert isclose(
                                    (ends + 2 * control) / 4, reference[i][axis + 2 + side * 2], abs_tol=1e-8
                                )
                        i += 1
                    assert row[3:7] == reference[i][3:7]
                    i += 1
                assert i == len(reference)

    def test_cached_style_reduces_render_work(self):
        values = default_probe_values(state=ConnectorVisualState.ACTIVE)
        before, before_node = prepare_probe(self.compiled, 0, values)
        after, after_node = prepare_probe(self.compiled, 1, values)
        for runner, node in ((before, before_node), (after, after_node)):
            runner.set(PlayBlock.RuntimeUpdate, 0, 9)
            runner.ops = 0
            runner.run(node)
        assert before.draws
        assert before.draws == after.draws
        assert after.ops < before.ops


if __name__ == "__main__":
    unittest.main()
