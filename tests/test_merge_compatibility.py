"""Regression coverage for RUSH features integrated with upstream elevation."""

import unittest
from math import isclose
from struct import pack, unpack
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from sonolus.script.interval import Interval
from sonolus.script.quad import Rect
from sonolus.script.vec import Vec2

from sekai.level_utils import LevelNote, build_level
from sekai.lib import layer, layout
from sekai.lib.ease import EaseType
from sekai.lib.level_config import EngineRevision
from sekai.lib.note import NoteKind
from sekai.lib.options import StageCoverNoteSpeedCompensation
from sekai.play import note as play_note
from sekai.watch import note as watch_note


class ElevationCompatibilityTests(unittest.TestCase):
    def setUp(self):
        self.options = SimpleNamespace(
            stage_cover_scroll_speed_compensation=StageCoverNoteSpeedCompensation.OFF,
            alternative_approach_curve=False,
        )
        for name, value in (
            ("Options", self.options),
            ("LevelConfig", SimpleNamespace(dynamic_stages=True, revision=EngineRevision.LATEST)),
            ("Layout", SimpleNamespace(approach_start=0, field_h=1)),
        ):
            patcher = patch.object(layout, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(layout, "screen", return_value=Rect(l=-1, r=1, b=-1, t=1))
        patcher.start()
        self.addCleanup(patcher.stop)
        self.camera = layout.LayoutTransform(
            t=0, w_scale=0.1, h_scale=-0.5, x_translate=0, rotate=0, stage_tilt=1, size_zoom=1
        )

    def test_level_builder_preserves_per_note_elevation(self):
        level = build_level(
            name="elevation-regression",
            title="Elevation Regression",
            bgm=b"",
            entities=[LevelNote(beat=1, lane=0, size=1, kind=NoteKind.NORM_TAP, elevation=1.5)],
        )
        notes = [entity for entity in level.data.entities if isinstance(entity, play_note.BaseNote)]
        assert len(notes) == 1
        assert notes[0].elevation == 1.5

    def test_cached_input_windows_keep_rush_judgment_and_offset(self):
        fake = SimpleNamespace(
            kind=NoteKind.NORM_TAP,
            target_time=2,
            judgment_window=SimpleNamespace(bad=Interval(-0.12, 0.12), perfect=Interval(-0.04, 0.04)),
        )
        with patch.object(play_note, "input_offset", return_value=0.025):
            play_note.BaseNote.prepare_input_intervals(cast(play_note.BaseNote, fake))
        assert isclose(fake.unadjusted_input_interval.start, 1.88)
        assert isclose(fake.input_interval.start, 1.905)
        assert isclose(fake.input_interval.end, 2.145)
        assert isclose(fake.perfect_window_end, 0.04)

    def test_cached_damage_tick_window_respects_active_head(self):
        fake = SimpleNamespace(
            kind=NoteKind.HIDE_DAMAGE_TICK,
            beat=4,
            target_time=2,
            judgment_window=SimpleNamespace(bad=Interval(-0.12, 0.12), perfect=Interval(-0.04, 0.04)),
            active_head_ref=SimpleNamespace(index=1, get=lambda: SimpleNamespace(beat=3.5)),
        )
        with (
            patch.object(play_note, "damage_tick_input_start_beat", return_value=3),
            patch.object(play_note, "beat_to_time", side_effect=lambda beat: beat / 2),
            patch.object(play_note, "input_offset", return_value=-0.025),
        ):
            play_note.BaseNote.prepare_input_intervals(cast(play_note.BaseNote, fake))
        assert isclose(fake.unadjusted_input_interval.start, 1.75)
        assert isclose(fake.unadjusted_input_interval.end, 2)
        assert isclose(fake.input_interval.start, 1.725)
        assert isclose(fake.input_interval.end, 1.975)

    def test_same_beat_attachment_uses_elevation_fraction_in_both_modes(self):
        for cls in (play_note.BaseNote, watch_note.WatchBaseNote):
            with self.subTest(mode=cls.__name__):
                fake = SimpleNamespace(
                    is_attached=True,
                    connector_ease=EaseType.IN_QUAD,
                    attach_head_ref=SimpleNamespace(get=lambda: SimpleNamespace(beat=1, target_time=2, elevation=0)),
                    attach_tail_ref=SimpleNamespace(get=lambda: SimpleNamespace(beat=1, target_time=2, elevation=4)),
                    target_time=2,
                    elevation=2,
                )
                cls.prepare_attachment(fake)  # pyright: ignore[reportArgumentType]
                assert fake.attach_eased_frac == 0.25
                head = cls.head_ease_frac.fget
                tail = cls.tail_ease_frac.fget
                assert head is not None
                assert tail is not None
                fake.head_ease_frac = head(fake)
                assert fake.head_ease_frac == 0.5
                assert tail(fake) == 0.5

    def test_revision_two_elevation_is_independent_of_stage_tilt(self):
        for tilt in (0.0, 0.5, 1.0):
            with self.subTest(tilt=tilt):
                self.camera.stage_tilt = tilt
                base_y = -0.5
                lane_width = self.camera.w_scale * (tilt + (1 - tilt) * layout.STAGE_WIDTH_MID)
                layout.LevelConfig.revision = EngineRevision.APPARENT_ELEVATION
                projection = layout.elevation_projection(self.camera, 2)
                assert isclose(projection.apply(Vec2(0, base_y)).y, base_y + 2 * lane_width)
                assert isclose(projection.elevation, 2)
                layout.LevelConfig.revision = EngineRevision.SONOLUS_1_1_0
                legacy_projection = layout.elevation_projection(self.camera, 2)
                assert isclose(legacy_projection.apply(Vec2(0, base_y)).y, base_y + 2 * lane_width * tilt)

    def test_elevated_note_input_and_visual_geometry_agree(self):
        for module, cls in ((play_note, play_note.BaseNote), (watch_note, watch_note.WatchBaseNote)):
            with self.subTest(mode=module.__name__):
                fake = SimpleNamespace(stage_ref=SimpleNamespace(index=0), lane=0, elevation=2)
                fake._basic_stage_transform_at = cls._basic_stage_transform_at.__get__(fake)
                with (
                    patch.object(module, "camera_layout_transform_at_time", return_value=self.camera),
                    patch.object(module, "current_layout_transform", return_value=self.camera),
                ):
                    context = +module.InputGeometryContext
                    context.time = 1
                    geometry = cls._basic_input_geometry.__get__(fake)(context)
                    visual = cls._basic_visual_stage_transform.__get__(fake)()
                for transform in (geometry.transform, visual):
                    target = transform.to_screen_transform().apply(Vec2(0, -0.5))
                    assert isclose(target.y, -0.3)
                    assert isclose(transform.projection.elevation, 2)

    def test_hitbox_uses_static_stage_extents_during_dynamic_camera(self):
        layout.Layout.w_scale = 0.1
        layout.Layout.t = 0.4
        layout.Layout.h_scale = -0.6
        hitbox = layout.compute_hitbox(self.camera, 0, 1, 0.5, stage_transform=layout.IDENTITY_STAGE_SCREEN_TRANSFORM)
        assert isclose(hitbox.bounds.tl.y - hitbox.target.l.y, 0.1 * 3.5 / 1.19)
        assert isclose(hitbox.target.l.y - hitbox.bounds.bl.y, 0.8)

    def test_custom_layers_follow_elevation_order(self):
        with (
            patch.object(layer.runtime, "is_preview", return_value=False),
            patch.object(layer.runtime, "time", return_value=0),
        ):
            normal = layer.get_z(layer.LAYER_NOTE_ARROW)
            critical = layer.get_z(layer.LAYER_NOTE_ARROW_CRITICAL)
            raised = layer.get_z(layer.layers.note_body, elevation=1)
            assert normal.tuple == critical.tuple
            assert critical.tuple < layer.get_z(layer.layers.slot_glow_effect).tuple
            assert critical.tuple < raised.tuple
            assert layer.get_z(layer.LAYER_COVER).tuple < layer.get_z(layer.layers.note_body).tuple

    def test_note_overlap_uses_time_start_lane_and_held_depth(self):
        with patch.object(layer.runtime, "is_preview", return_value=False):
            early_trace = layer.get_note_z(layer.layers.note_slim_body, 9, 6)
            later_tap = layer.get_note_z(layer.layers.note_body, 10, 5)
            left_tap = layer.get_note_z(layer.layers.note_body, 10, 4)
            held_head = layer.get_note_z(layer.layers.note_body, 1, 4, held=True)
            later_held_head = layer.get_note_z(layer.layers.note_body, 2, 4, held=True)
            assert later_tap.tuple < early_trace.tuple
            assert later_tap.tuple < left_tap.tuple
            assert held_head.tuple < later_held_head.tuple < later_tap.tuple
            center = layer.get_note_z(layer.layers.note_tick, 10, 5, icon=True)
            nearby_tap = layer.get_note_z(layer.layers.note_body, 9.95, 5)
            earlier_tap = layer.get_note_z(layer.layers.note_body, 9.85, 5)
            assert nearby_tap.tuple < center.tuple < earlier_tap.tuple

    def test_note_lane_order_survives_float32_rounding(self):
        def float32_key(z):
            return tuple(unpack("<f", pack("<f", value))[0] for value in z.tuple)

        with patch.object(layer.runtime, "is_preview", return_value=False):
            for target_time in (0, 180, 600, 1000, 2000, 3600):
                for held in (False, True):
                    for icon in (False, True):
                        with self.subTest(time=target_time, held=held, icon=icon):
                            keys = [
                                float32_key(
                                    layer.get_note_z(
                                        layer.layers.note_body, target_time, lane / 2, held=held, icon=icon
                                    )
                                )
                                for lane in range(25)
                            ]
                            assert len(set(keys)) == len(keys)
                            assert keys == sorted(keys, reverse=not held)
                            ties = [
                                float32_key(
                                    layer.get_note_z(layer.layers.note_body, target_time, 12, etc, held=held, icon=icon)
                                )
                                for etc in range(12)
                            ]
                            assert len(set(ties)) == len(ties)
                            assert ties == sorted(ties)

    def test_slot_order_preserves_connector_options_and_preview(self):
        with (
            patch.object(layer.runtime, "is_preview", return_value=False),
            patch.object(layer.runtime, "time", return_value=0),
        ):
            guide = layer.get_z(layer.layers.guide_connector_bottom)
            connector = layer.get_z(layer.layers.active_slide_connector_top)
            slot = layer.get_z(layer.layers.slot_effect)
            note = layer.get_note_z(layer.layers.note_body, 0, 0)
            assert guide.tuple < connector.tuple < slot.tuple < note.tuple
            assert (
                layer.get_z(layer.layers.slot_glow_effect).tuple
                < layer.get_z(layer.layers.active_slide_connector_over).tuple
            )
        with (
            patch.object(layer.runtime, "is_preview", return_value=True),
            patch.object(layer.runtime, "time", return_value=0),
        ):
            assert layer.get_z(layer.LAYER_NOTE_ARROW).tuple < layer.get_z(layer.LAYER_NOTE_ARROW_CRITICAL).tuple


if __name__ == "__main__":
    unittest.main()
