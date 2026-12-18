from sonolus.script.interval import lerp, unlerp_clamped
from sonolus.script.runtime import time
from sonolus.script.sprite import Sprite

from sekai.lib.layer import get_z, layers
from sekai.lib.layout import (
    StageScreenTransform,
    judge_line_travel,
    layout_slot_effect,
    layout_slot_glow_effect,
    transformed_vec_at,
)

SLOT_GLOW_EFFECT_DURATION = 0.25
SLOT_EFFECT_DURATION = 0.5


def draw_slot_glow_effect(
    sprite: Sprite,
    start_time: float,
    end_time: float,
    lane: float,
    size: float,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
):
    progress = unlerp_clamped(start_time, end_time, time())
    height = unlerp_clamped(1, 0.8, progress)
    travel = judge_line_travel(y_offset)
    layout = transform.transform_billboard(
        layout_slot_glow_effect(lane, travel, size, height),
        transformed_vec_at(lane, travel),
    )
    z = get_z(layers.slot_glow_effect, start_time, lane, elevation=transform.elevation, invert_time=True)
    a = lerp(1, 0, progress)
    sprite.draw(layout, z=z.tuple, a=a)


def draw_slot_effect(
    sprite: Sprite,
    start_time: float,
    end_time: float,
    lane: float,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
):
    progress = unlerp_clamped(start_time, end_time, time())
    layout = transform.transform_quad(layout_slot_effect(lane, judge_line_travel(y_offset)))
    z = get_z(layers.slot_effect, start_time, lane, elevation=transform.elevation, invert_time=True)
    a = lerp(1, 0, progress)
    sprite.draw(layout, z=z.tuple, a=a)
