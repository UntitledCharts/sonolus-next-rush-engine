from __future__ import annotations

from typing import TYPE_CHECKING, cast

from sonolus.script.interval import lerp
from sonolus.script.runtime import time

from sekai.lib.connector import ConnectorKind, DamageConnectorKind, get_connector_fractions
from sekai.lib.ease import EaseType
from sekai.lib.layout import StageTransform, blend_stage_transform
from sekai.lib.note import draw_slide_note_head
from sekai.lib.options import Options
from sekai.lib.stage import masked_note_extents_by_limits

if TYPE_CHECKING:
    from sekai.play.connector import Connector, SlideManager
    from sekai.play.note import BaseNote
    from sekai.watch.connector import WatchConnector, WatchSlideManager
    from sekai.watch.note import WatchBaseNote


def _segment_fractions(
    ease_type: EaseType, head: BaseNote | WatchBaseNote, tail: BaseNote | WatchBaseNote
) -> tuple[float, float]:
    return get_connector_fractions(
        ease_type, head.target_time, head.head_ease_frac, tail.target_time, tail.tail_ease_frac, time()
    )


def _head_extents(
    head: BaseNote | WatchBaseNote, tail: BaseNote | WatchBaseNote, interp_frac: float
) -> tuple[float, float]:
    head_mask = head.visual_mask
    tail_mask = tail.visual_mask
    return masked_note_extents_by_limits(
        lerp(head.visual_lane, tail.visual_lane, interp_frac),
        lerp(head.size, tail.size, interp_frac),
        lerp(head_mask.left, tail_mask.left, interp_frac),
        lerp(head_mask.right, tail_mask.right, interp_frac),
        head_mask.enabled and tail_mask.enabled,
    )


def update_visual_head(manager: SlideManager | WatchSlideManager, connector: Connector | WatchConnector):
    head = connector.head
    tail = connector.tail
    frac, interp_frac = _segment_fractions(connector.ease_type, head, tail)
    manager.visual_lane, manager.visual_size = _head_extents(head, tail, interp_frac)
    manager.visual_y_offset = lerp(head.visual_y_offset, tail.visual_y_offset, frac)


def draw_fake_damage_head(connector: Connector | WatchConnector):
    if (
        connector.render_info.base_kind != ConnectorKind.FAKE_DAMAGE
        or connector.active_head_ref.index > 0
        or Options.disable_fake_notes
        or not connector.visual_active_interval.start <= time() < connector.visual_active_interval.end
    ):
        return
    head = connector.head
    tail = connector.tail
    frac, interp_frac = _segment_fractions(connector.ease_type, head, tail)
    lane, size = _head_extents(head, tail, interp_frac)
    if size <= 0:
        return
    transform = blend_stage_transform(head.visual_stage_transform(), tail.visual_stage_transform(), interp_frac)
    draw_slide_note_head(
        connector.segment_head.kind,
        cast(DamageConnectorKind, connector.kind),
        lane,
        size,
        connector.segment_head.target_time,
        1.0 - lerp(head.visual_y_offset, tail.visual_y_offset, frac),
        transform=transform.to_screen_transform(),
        note_alpha=lerp(head.visual_note_alpha, tail.visual_note_alpha, frac),
        style=connector.segment_head.style,
    )


def active_segment_transform_and_note_alpha(
    manager: SlideManager | WatchSlideManager, *, skipping: bool = False
) -> tuple[StageTransform, float]:
    # The cached segment is valid only while playback moves forward.
    if skipping or time() < manager.segment_cursor_time:
        manager.segment_head_ref.index = manager.active_head_ref.index
    head_ref = +manager.segment_head_ref
    next_ref = +head_ref.get().next_ref
    while next_ref.index > 0 and time() >= next_ref.get().target_time:
        head_ref.index = next_ref.index
        next_ref.index = head_ref.get().next_ref.index
    manager.segment_head_ref.index = head_ref.index
    manager.segment_cursor_time = time()
    seg_head = head_ref.get()
    result = seg_head.visual_stage_transform()
    note_alpha = seg_head.visual_note_alpha
    if next_ref.index > 0:
        seg_tail = next_ref.get()
        frac, interp_frac = _segment_fractions(seg_head.connector_ease, seg_head, seg_tail)
        result @= blend_stage_transform(
            result,
            seg_tail.visual_stage_transform(),
            interp_frac,
        )
        note_alpha = lerp(note_alpha, seg_tail.visual_note_alpha, frac)
    return result, note_alpha
