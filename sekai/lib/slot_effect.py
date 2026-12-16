from math import ceil, floor
from typing import TYPE_CHECKING

from sonolus.script.array import Array, Dim
from sonolus.script.globals import level_memory
from sonolus.script.interval import Interval, unlerp_clamped
from sonolus.script.record import Record
from sonolus.script.runtime import time
from sonolus.script.sprite import Sprite

from sekai.lib.layer import get_z, layers
from sekai.lib.layout import (
    DynamicLayout,
    StageScreenTransform,
    approach,
    layout_slot_effect,
    layout_slot_glow_effect,
    tilt_depth,
    transformed_vec_at,
    visible_lane_range_at,
)
from sekai.lib.options import Options
from sekai.lib.particle import ActiveParticles
from sekai.lib.skin import BaseSkin
from sekai.lib.slot_animation import slot_appearance, slot_glow_appearance

SLOT_GLOW_EFFECT_DURATION = 0.25
SLOT_EFFECT_DURATION = 0.5

SLOT_EFFECT_LIMIT = 12.0


# Slot IDs are engine bindings, independent of the external skin's texture layout.
# Keep the sparse binding-to-state map in ROM, not in LevelMemory.
_SLOT_SPRITE_IDS = tuple(
    i for i, name in enumerate(BaseSkin._sprites_) if name.startswith("Sekai Slot") and "Slider Hold" not in name
)
_SLOT_SPRITE_INDEX = {sprite_id: index for index, sprite_id in enumerate(_SLOT_SPRITE_IDS)}
SLOT_KIND_COUNT = len(_SLOT_SPRITE_IDS)
_SLOT_STATE_INDICES = Array(*(_SLOT_SPRITE_INDEX.get(i, -1) for i in range(len(BaseSkin._sprites_))))


class SlotGeneration(Record):
    generation: float
    group_id: float
    epoch: int


# Sonolus resolves the exact dimension from the registered skin at import time.
if TYPE_CHECKING:
    _SlotCount = int
else:
    _SlotCount = Dim[SLOT_KIND_COUNT + 13]


@level_memory
class SlotEffectHandler:
    epoch: int
    slots: Array[SlotGeneration, _SlotCount]
    aura_limits: Array[int, Dim[13]]


def clear_slot_effects():
    # Invalidating all entries takes one write, including repeated Watch skip callbacks.
    SlotEffectHandler.epoch += 1


def _slot_pool_index(sprite: Sprite, pool_id: int) -> int:
    if pool_id >= 0:
        return SLOT_KIND_COUNT + pool_id % 13
    index = _SLOT_STATE_INDICES[sprite.id]
    assert index >= 0, "Unregistered slot effect sprite"
    return index


def next_slot_generation(sprite: Sprite, group_id: float, count: int = 1, pool_id: int = -1) -> float:
    entry = SlotEffectHandler.slots[_slot_pool_index(sprite, pool_id)]
    if pool_id >= 0:
        family = pool_id % 13
        SlotEffectHandler.aura_limits[family] = max(SlotEffectHandler.aura_limits[family], pool_id // 13)
    epoch = SlotEffectHandler.epoch + 1
    if entry.epoch != epoch:
        entry.generation = -1
        entry.epoch = epoch
        entry.group_id = -1
    if entry.group_id != group_id:
        entry.generation += count
        entry.group_id = group_id
    return entry.generation - count + 1


def is_slot_generation_visible(sprite: Sprite, generation: float, pool_id: int = -1) -> bool:
    entry = SlotEffectHandler.slots[_slot_pool_index(sprite, pool_id)]
    return entry.epoch == SlotEffectHandler.epoch + 1 and entry.generation - generation < _slot_generation_limit(
        pool_id
    )


def _slot_generation_limit(pool_id: int) -> float:
    limit = SLOT_EFFECT_LIMIT
    if pool_id >= 0:
        limit = max(limit, SlotEffectHandler.aura_limits[pool_id % 13])
    return limit


def _first_visible_slot(sprite: Sprite, generation: float, left: int, first: int, last: int, pool_id: int) -> int:
    if first >= last:
        return last
    entry = SlotEffectHandler.slots[_slot_pool_index(sprite, pool_id)]
    if entry.epoch != SlotEffectHandler.epoch + 1:
        return last
    current = entry.generation
    limit = _slot_generation_limit(pool_id)
    if current - (generation + first - left) < limit:
        return first
    if not current - (generation + (last - 1) - left) < limit:
        return last
    first += 1
    last -= 1
    while first < last:
        middle = first + (last - first) // 2
        if current - (generation + middle - left) < limit:
            last = middle
        else:
            first = middle + 1
    return first


def slot_glow_progress_height(progress: float) -> float:
    return slot_glow_appearance(progress)[0]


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
    height, a = slot_glow_appearance(progress)
    layout = transform.transform_billboard(
        layout_slot_glow_effect(lane, size, height, y_offset=y_offset),
        transformed_vec_at(lane, approach(1 - y_offset)),
    )
    z = get_z(layers.slot_glow_effect, start_time, lane, elevation=transform.elevation, invert_time=True)
    lightweight = 0.25 if ActiveParticles.lightweight.is_available else 1
    sprite.draw(layout, z=z.tuple, a=a * lightweight)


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
    scale, a = slot_appearance(progress)
    layout = transform.transform_quad(layout_slot_effect(lane, y_offset=y_offset, scale=scale))
    z = get_z(layers.slot_effect, start_time, lane, elevation=transform.elevation, invert_time=True)
    lightweight = 0.25 if ActiveParticles.lightweight.is_available else 1
    sprite.draw(layout, z=z.tuple, a=a * lightweight)


def draw_slot_effects_in_range(
    sprite: Sprite,
    start_time: float,
    end_time: float,
    left: int,
    right: int,
    shift: float,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
    bounds: Interval | None = None,
    generation: float | None = None,
    pool_id: int = -1,
):
    """Draw slot effects at lanes i + 0.5 + shift for i in [left, right), skipping off-screen slots."""
    progress = unlerp_clamped(start_time, end_time, time())
    scale, a = slot_appearance(progress, pool_id)
    lightweight = 0.25 if ActiveParticles.lightweight.is_available else 1
    travel = approach(1 - y_offset)
    nh = DynamicLayout.note_h * scale
    lo_b, hi_b = visible_lane_range_at(tilt_depth(1 + nh, travel), transform)
    lo_t, hi_t = visible_lane_range_at(tilt_depth(1 - nh, travel), transform)
    lo = min(lo_b, lo_t)
    hi = max(hi_b, hi_t)
    first = max(left, floor(lo - shift) - 1)
    last = min(right, ceil(hi - shift) + 1)
    if generation is not None:
        first = _first_visible_slot(sprite, generation, left, first, last, pool_id)
    for i in range(first, last):
        lane = i + 0.5 + shift
        left_edge = lane - 0.485 * scale
        right_edge = lane + 0.485 * scale
        if bounds is not None:
            left_edge = max(left_edge, bounds.start)
            right_edge = min(right_edge, bounds.end)
        if right_edge <= left_edge:
            continue
        center = (left_edge + right_edge) / 2
        size = (right_edge - left_edge) / 2
        layout = transform.transform_quad(layout_slot_effect(center, y_offset=y_offset, size=size, height_scale=scale))
        z = get_z(layers.slot_effect, start_time, lane, elevation=transform.elevation, invert_time=True)
        sprite.draw(layout, z=z.tuple, a=a * lightweight)


def draw_slot_glow_effects_in_range(
    sprite: Sprite,
    start_time: float,
    end_time: float,
    left: int,
    right: int,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
    shift: float = 0.0,
    bounds: Interval | None = None,
    generation: float | None = None,
    pool_id: int = -1,
):
    """Draw per-lane slot glows on the stage's grid, skipping off-screen slots."""
    progress = unlerp_clamped(start_time, end_time, time())
    height, a = slot_glow_appearance(progress, pool_id)
    lightweight = 0.25 if ActiveParticles.lightweight.is_available else 1
    travel = approach(1 - y_offset)
    lo, hi = visible_lane_range_at(travel, transform)
    # The glow top edge spreads outward by the factor s, so widen the range accordingly.
    s = 1 + 0.25 * Options.slot_effect_size
    lo = min(lo, lo / s)
    hi = max(hi, hi / s)
    first = max(left, floor(lo - shift) - 1)
    last = min(right, ceil(hi - shift) + 1)
    if generation is not None:
        first = _first_visible_slot(sprite, generation, left, first, last, pool_id)
    for i in range(first, last):
        lane = i + 0.5 + shift
        left_edge = lane - 0.5
        right_edge = lane + 0.5
        if bounds is not None:
            left_edge = max(left_edge, bounds.start)
            right_edge = min(right_edge, bounds.end)
        if right_edge <= left_edge:
            continue
        center = (left_edge + right_edge) / 2
        size = (right_edge - left_edge) / 2
        layout = transform.transform_billboard(
            layout_slot_glow_effect(center, size, height, y_offset=y_offset),
            transformed_vec_at(center, travel),
        )
        z = get_z(layers.slot_glow_effect, start_time, lane, elevation=transform.elevation, invert_time=True)
        sprite.draw(layout, z=z.tuple, a=a * lightweight)
