"""Skill notifications stay on screen alongside the score and life bars."""

import unittest
from contextlib import ExitStack
from itertools import pairwise
from math import isclose
from types import SimpleNamespace
from unittest.mock import patch

from sonolus.script.debug import simulation_context
from sonolus.script.quad import Rect
from sonolus.script.sprite import Sprite, SpriteGroup

from sekai.lib import custom_elements, events, layout
from sekai.lib.options import SkillMode, Version
from sekai.lib.skin import SkillIconSpriteSet, UINumberSpriteSet


class SkillUiLayoutTests(unittest.TestCase):
    def setUp(self):
        stack = self.enterContext(ExitStack())
        stack.enter_context(simulation_context())
        self.aspect = 8 / 5
        self.notch_left = 0.0
        self.notch_right = 0.0
        self.config = SimpleNamespace(ui_version=Version.v3)
        self.fixed_layout = SimpleNamespace(fixed_w_scale=0.2, fixed_h_scale=-1.5, t=0.9)
        self.draws = []
        skin = SimpleNamespace(
            skill_bar_score=Sprite(100),
            skill_bar_life=Sprite(101),
            skill_bar_judgment=Sprite(102),
            skill_icon=SkillIconSpriteSet(SpriteGroup(200, 5)),
            skill_number=UINumberSpriteSet(SpriteGroup(300, 18)),
        )
        for module in (events, layout):
            for name, value in (
                ("LevelConfig", self.config),
                ("Layout", self.fixed_layout),
                ("aspect_ratio", lambda: self.aspect),
                ("screen", lambda: Rect(l=-self.aspect, r=self.aspect, b=-1, t=1)),
            ):
                stack.enter_context(patch.object(module, name, value, create=True))
        stack.enter_context(
            patch.object(
                layout,
                "safe_area",
                lambda: Rect(l=-self.aspect + self.notch_left, r=self.aspect - self.notch_right, b=-1, t=1),
            )
        )
        stack.enter_context(patch.object(events, "Options", SimpleNamespace(hide_ui=0, skill_effect=True)))
        stack.enter_context(patch.object(events, "ActiveSkin", skin))
        stack.enter_context(
            patch.object(
                layout,
                "runtime_ui",
                return_value=SimpleNamespace(
                    primary_metric_config=SimpleNamespace(scale=1),
                    secondary_metric_config=SimpleNamespace(scale=1),
                ),
            )
        )
        stack.enter_context(patch.object(Sprite, "is_available", property(lambda sprite: True)))
        stack.enter_context(
            patch.object(Sprite, "draw", lambda sprite, quad, z=0, a=1: self.draws.append((sprite.id, +quad, a)))
        )

    def configure(self, aspect, notch_left, notch_right):
        self.aspect = aspect
        self.notch_left = notch_left
        self.notch_right = notch_right
        scale = min(1, aspect / (16 / 9))
        self.fixed_layout.fixed_w_scale = 0.2 * scale
        self.fixed_layout.fixed_h_scale = -1.5 * scale
        layout.init_ui_margin()

    def draw_skill(self, draw_time, effect, level=5):
        self.draws.clear()
        events.draw_skill_bar(draw_time, 2, effect, level, 300, 1.25, 5.5)

    def test_skill_group_stays_on_screen_during_animation(self):
        for aspect in (8 / 5, 4 / 3, 16 / 9, 21 / 9):
            for notch_left, notch_right in ((0, 0), (0.1, 0), (0, 0.1)):
                self.configure(aspect, notch_left, notch_right)
                for effect in (SkillMode.SCORE, SkillMode.HEAL, SkillMode.JUDGMENT):
                    for draw_time in (0, 0.125, 0.25, 1, 1.5, 1.625, 2, 2.75, 2.875, 3):
                        with self.subTest(
                            aspect=aspect, notch=(notch_left, notch_right), effect=effect, time=draw_time
                        ):
                            self.draw_skill(draw_time, effect)
                            assert len(self.draws) > 2
                            for sprite_id, quad, alpha in self.draws:
                                if sprite_id in (100, 101, 102) or alpha == 0:
                                    continue
                                for point in (quad.bl, quad.br, quad.tl, quad.tr):
                                    assert -aspect <= point.x <= aspect
                                    assert -1 <= point.y <= 1

    def test_settled_skill_bar_uses_hud_anchor(self):
        for aspect in (8 / 5, 4 / 3, 16 / 9, 21 / 9):
            for notch_left, notch_right in ((0, 0), (0.1, 0), (0, 0.1)):
                with self.subTest(aspect=aspect, notch=(notch_left, notch_right)):
                    self.configure(aspect, notch_left, notch_right)
                    self.draw_skill(1, SkillMode.SCORE)
                    quad = self.draws[0][1]
                    unit = min(1, aspect / (16 / 9)) / 5
                    half_height = 1 / unit
                    reserved = 120 / 540 if notch_left or notch_right else 0
                    safe_aspect = (2 * aspect - notch_left - notch_right - reserved) / 2
                    anchor_x = -(half_height - 0.1) * safe_aspect * unit
                    anchor_y = (half_height - 0.1) * unit
                    assert isclose((quad.bl.x + quad.tr.x) / 2, anchor_x + 1.7111 * unit)
                    assert isclose((quad.bl.y + quad.tr.y) / 2, anchor_y - 3.22 * unit)
                    assert isclose(quad.br.x - quad.bl.x, 4.08 * unit)
                    assert isclose(quad.tl.y - quad.bl.y, 1.36 * unit)

    def test_v1_skill_notification_does_not_follow_the_stage_camera(self):
        self.config.ui_version = Version.v1
        for aspect in (4 / 3, 16 / 9, 21 / 9):
            with self.subTest(aspect=aspect):
                self.configure(aspect, 0.1, 0.1)
                self.draw_skill(2, SkillMode.SCORE)
                expected = self.draws.copy()
                camera = SimpleNamespace(
                    w_scale=0.35, h_scale=-2, t=1.3, x_translate=-0.3, rotate_cos=0.8, rotate_sin=0.6
                )
                with patch.object(layout, "DynamicLayout", camera):
                    self.draw_skill(2, SkillMode.SCORE)
                assert self.draws == expected
                assert [sprite_id for sprite_id, _, _ in self.draws[2:]] == [
                    300 + events.SKILL_GLYPH_L,
                    300 + events.SKILL_GLYPH_V,
                    300 + events.SKILL_GLYPH_DOT,
                    305,
                ]

    def test_v1_skill_level_uses_reference_spacing_for_each_supported_level(self):
        self.config.ui_version = Version.v1
        self.configure(16 / 9, 0, 0)
        for level, dot_gap in enumerate((10, 7, 5, 3, 6), 1):
            with self.subTest(level=level):
                self.draw_skill(1, SkillMode.HEAL, level)
                dot, digit = (quad for _, quad, _ in self.draws[-2:])
                digit_pad = (13, 11, 9, 9, 10)[level - 1]
                dot_right = dot.tl.x + (dot.tr.x - dot.tl.x) * 29 / 48
                digit_left = digit.tl.x + (digit.tr.x - digit.tl.x) * digit_pad / 48
                assert isclose((digit_left - dot_right) * 540, dot_gap)

    def test_score_cache_keeps_digits_alpha_and_geometry_after_rewinds(self):
        skin = SimpleNamespace(ui_number=UINumberSpriteSet(SpriteGroup(300, 18)))
        options = SimpleNamespace(hide_ui=0, custom_score_bar=True)
        with (
            patch.object(custom_elements, "LevelConfig", self.config),
            patch.object(custom_elements, "aspect_ratio", lambda: self.aspect),
            patch.object(custom_elements, "runtime_ui", layout.runtime_ui),
            patch.object(custom_elements, "ActiveSkin", skin),
            patch.object(custom_elements, "Options", options),
        ):
            for version in (Version.v1, Version.v3):
                self.config.ui_version = version
                self.configure(16 / 9, 0, 0)
                cache = +custom_elements.ScoreBarCache
                for score in (0, 9, 10, 7654321, 10000000, 0):
                    self.draws.clear()
                    custom_elements.draw_score_bar_number(score, 0, 0.25)
                    expected = self.draws.copy()
                    assert len(expected) == 8
                    self.draws.clear()
                    custom_elements.draw_score_bar_number(score, 0, 1, cache)
                    assert [s for s, _, _ in self.draws] == [s for s, _, _ in expected]
                    self.draws.clear()
                    with patch.object(custom_elements.UILayout, "draw_number", side_effect=AssertionError("rebuilt")):
                        custom_elements.draw_score_bar_number(score + 0.5, 0, 0.25, cache)
                    assert self.draws == expected

    def test_v1_hud_number_centers_scale_with_their_bar(self):
        self.config.ui_version = Version.v1
        runtime = layout.runtime_ui()
        number = UINumberSpriteSet(SpriteGroup(300, 18))
        with (
            patch.object(custom_elements, "LevelConfig", self.config),
            patch.object(custom_elements, "aspect_ratio", lambda: self.aspect),
            patch.object(custom_elements, "runtime_ui", return_value=runtime),
            patch.object(
                custom_elements, "ActiveSkin", SimpleNamespace(ui_number=number, life=SimpleNamespace(number=number))
            ),
            patch.object(
                custom_elements, "Options", SimpleNamespace(hide_ui=0, custom_life_bar=True, custom_score_bar=True)
            ),
        ):
            for aspect, scale in ((4 / 3, 0.75), (16 / 9, 1), (21 / 9, 1.25)):
                with self.subTest(aspect=aspect, scale=scale):
                    self.configure(aspect, 0, 0)
                    runtime.primary_metric_config.scale = scale
                    runtime.secondary_metric_config.scale = scale
                    pixel = min(1, aspect / (16 / 9)) * scale / 540

                    self.draws.clear()
                    custom_elements.draw_life_number(575, 0)
                    life = [(quad.tl.x + quad.tr.x) / 2 for _, quad, _ in self.draws]
                    assert len(life) == 3
                    assert isclose(life[-1], layout.layout_life_bar().tr.x - 186.06 * pixel)
                    assert all(isclose(b - a, 24.1056 * pixel) for a, b in pairwise(life))

                    self.draws.clear()
                    custom_elements.draw_score_bar_number(510000, 0)
                    score = [(quad.tl.x + quad.tr.x) / 2 for _, quad, _ in self.draws]
                    assert len(score) == 8
                    assert isclose(score[-1], layout.layout_score_bar().tl.x + 388.56 * pixel)
                    assert all(isclose(b - a, 34.56 * pixel) for a, b in pairwise(score))

                    self.draws.clear()
                    custom_elements.draw_score_bar_raw_number(2750, 0, 0.35)
                    added = [(quad.tl.x + quad.tr.x) / 2 for _, quad, _ in self.draws]
                    assert [sprite for sprite, _, _ in self.draws] == [311, 302, 307, 305, 300]
                    assert isclose(added[0] - score[-1], 41.04 * pixel)
                    assert all(isclose(b - a, 21.6 * pixel) for a, b in pairwise(added))

    def test_v1_gauges_register_to_their_frame_at_all_scales(self):
        self.config.ui_version = Version.v1
        for aspect, scale in ((4 / 3, 0.75), (16 / 9, 1), (21 / 9, 1.25)):
            with self.subTest(aspect=aspect, scale=scale):
                self.configure(aspect, 0.1, 0.1)
                runtime = layout.runtime_ui()
                runtime.primary_metric_config.scale = scale
                runtime.secondary_metric_config.scale = scale
                score = layout.layout_score_bar()
                gauge = layout.layout_score_gauge()
                mask = layout.layout_score_gauge(0.5, layout.ScoreGaugeType.MASK)
                assert isclose((gauge.tl.x - score.tl.x) / (score.tr.x - score.tl.x), 126 / 800)
                assert isclose((score.tl.y - gauge.tl.y) / (score.tl.y - score.bl.y), 58 / 170)
                mask_width = mask.tr.x - mask.tl.x
                assert isclose(mask.tl.x + mask_width * 18 / 600, (gauge.tl.x + gauge.tr.x) / 2)
                assert isclose(mask.tl.x + mask_width * 599 / 600, gauge.tr.x)

                life = layout.layout_life_bar()
                body = layout.layout_life_gauge(1000)
                cap = layout.layout_life_gauge(1000, edge=True)
                assert isclose((body.tl.x - life.tl.x) / (life.tr.x - life.tl.x), 79 / 400)
                assert isclose(body.tr.x, cap.tl.x)
                assert isclose((cap.tr.x - life.tl.x) / (life.tr.x - life.tl.x), 272 / 400)


if __name__ == "__main__":
    unittest.main()
