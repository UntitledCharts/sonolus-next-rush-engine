from sonolus.script.interval import lerp, unlerp_clamped
from sonolus.script.quad import Quad
from sonolus.script.record import Record
from sonolus.script.runtime import time
from sonolus.script.sprite import Sprite

from sekai.lib.layer import get_z, layers
from sekai.lib.layout import (
    DynamicLayout,
    NoteStageParams,
    current_layout_transform,
    judge_line_travel,
    layout_slot_effect,
    layout_slot_glow_effect,
    lerp_point,
    transformed_vec_at,
)

SLOT_GLOW_EFFECT_DURATION = 0.25
SLOT_EFFECT_DURATION = 0.5


class SlotEffectLayout(Record):
    camera_version: int
    quad: Quad
    elevation: float

    def draw(
        self,
        sprite: Sprite,
        start_time: float,
        end_time: float,
        lane: float,
        y_offset: float,
        stage: NoteStageParams,
        *,
        glow_size: float | None = None,
    ):
        self._update(stage, lane, y_offset, glow_size=glow_size)
        draw_slot_effect(
            sprite, start_time, end_time, lane, layout=self.quad, elevation=self.elevation, glow=glow_size is not None
        )

    def _update(self, stage: NoteStageParams, lane: float, y_offset: float, *, glow_size: float | None = None):
        # Stage parameters and lane are fixed at the hit. Only the camera can move the slot.
        if self.camera_version == DynamicLayout.camera_version:
            return
        self.camera_version = DynamicLayout.camera_version
        travel = judge_line_travel(y_offset)
        if glow_size is None:
            self.quad @= layout_slot_effect(lane, travel)
        else:
            self.quad @= layout_slot_glow_effect(lane, travel, glow_size, 1.0)
        if stage.has_transform():
            transform = stage.screen_transform(current_layout_transform())
            if glow_size is None:
                self.quad @= transform.transform_quad(self.quad)
            else:
                self.quad @= transform.transform_billboard(self.quad, transformed_vec_at(lane, travel))
            self.elevation = transform.elevation


def draw_slot_effect(
    sprite: Sprite,
    start_time: float,
    end_time: float,
    lane: float,
    *,
    layout: Quad,
    elevation: float = 0.0,
    glow: bool = False,
):
    progress = unlerp_clamped(start_time, end_time, time())
    layer = layers.slot_glow_effect if glow else layers.slot_effect
    z = get_z(layer, start_time, lane, elevation=elevation, invert_time=True)
    quad = +layout
    # The glow shrinks toward its bottom edge during the last fifth of its lifetime.
    if glow and progress > 0.8:
        height = unlerp_clamped(1, 0.8, progress)
        quad.tl @= lerp_point(layout.bl, layout.tl, height)
        quad.tr @= lerp_point(layout.br, layout.tr, height)
    sprite.draw(quad, z=z.tuple, a=lerp(1, 0, progress))
