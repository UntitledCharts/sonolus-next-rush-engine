from __future__ import annotations

from collections.abc import Callable
from enum import IntEnum
from math import atan2, ceil, cos, floor, inf, log, pi, sin, sqrt
from struct import pack, unpack
from typing import TYPE_CHECKING, Any, Literal, assert_never, cast, overload

from sonolus.script.archetype import EntityRef
from sonolus.script.array import Array, Dim
from sonolus.script.containers import VarArray
from sonolus.script.easing import ease_in_circ, ease_in_out_circ, ease_out_circ, ease_out_cubic, ease_out_in_circ
from sonolus.script.effect import Effect, LoopedEffectHandle
from sonolus.script.interval import clamp, lerp, remap_clamped
from sonolus.script.particle import Particle, ParticleHandle
from sonolus.script.quad import Quad, QuadLike
from sonolus.script.record import Record
from sonolus.script.runtime import screen, time
from sonolus.script.sprite import Sprite
from sonolus.script.timing import beat_to_time
from sonolus.script.values import alloc
from sonolus.script.vec import Vec2

from sekai.lib.buckets import SLIDE_TICK_JUDGMENT_WINDOW
from sekai.lib.ease import (
    EaseType,
    ease,
    ease_overshoot,
    is_curved_ease,
    is_in_step_ease,
    is_step_ease,
    safe_unlerp,
    safe_unlerp_clamped,
)
from sekai.lib.effect import Effects
from sekai.lib.layer import Layer, ZIndexes, get_z, layers
from sekai.lib.layout import (
    IDENTITY_STAGE_SCREEN_TRANSFORM,
    DynamicLayout,
    ElevationTransformPreparation,
    LinearEffectLayout,
    StageScreenTransform,
    StageTransform,
    approach,
    blend_stage_transform,
    clip_progress_to_screen,
    conservative_progress_bounds,
    current_stage_tilt,
    get_alpha,
    identity_stage_transform,
    iter_slot_lanes,
    judge_line_travel,
    layout_circular_effect,
    layout_elevation_connector,
    layout_slide_connector_segment,
    layout_slot_glow_effect,
    lerp_point,
    rotate_with_camera,
    segment_outside_progress_range,
    stage_projection_blend_frac,
    stage_transform_is_identity,
    tilt_width_factor,
    transformed_vec_at,
)
from sekai.lib.note_geometry import (
    fixed_lane_distance,
    input_geometry,
    outside_flat_view,
    prepare_connector_elevation,
    share_stage_transform,
    share_trajectory,
)
from sekai.lib.note_style import NoteStyle
from sekai.lib.options import Options
from sekai.lib.particle import ActiveParticles, get_styled_connector_particles
from sekai.lib.skin import (
    ActiveConnectorSpriteSet,
    ActiveSkin,
    get_styled_active_connector_sprites,
    get_styled_damage_connector_sprites,
)
from sekai.lib.stage import InputGeometry, InputGeometryContext, VisualMask, interpolate_visual_masks, stage_visual_mask
from sekai.lib.timescale import (
    MIN_START_TIME,
    group_preempt_time,
    iter_timescale_changes_in_group_from_time,
    register_group_window,
    timescale_change_archetype,
)
from sekai.lib.timescale_consumer import (
    basic_note_offset_bounds,
    connector_approach_start,
    connector_visibility_end,
    connector_visibility_start,
    note_progress,
    register_note_group_window,
)
from sekai.lib.timescale_visibility import SPAWN_PADDING

if TYPE_CHECKING:
    from sekai.play.connector import Connector
    from sekai.play.note import BaseNote
    from sekai.watch.connector import WatchConnector
    from sekai.watch.note import WatchBaseNote


type PrepareElevation = Callable[[], ElevationTransformPreparation]

CONNECTOR_TRAIL_SPAWN_PERIOD = 0.1
CONNECTOR_SLOT_SPAWN_PERIOD = 0.2
CONNECTOR_THROUGH_JUDGE_LINE_DESPAWN_DELAY = 5.0
CONNECTOR_LENIENCY = 1
CONNECTOR_ZERO_SIZE_FALLBACK = 1e-3
CONNECTOR_SCREEN_MARGIN = 0.01
CONNECTOR_ALPHA_ERROR = 1 / 192
CONNECTOR_ALPHA_SEGMENT_LENGTH = 2 * (32 / 1080)
CONNECTOR_MIN_SEGMENT_LENGTH = 2 * (4 / 1080)
CONNECTOR_CURVE_ERROR = 2 * (2 / 1080)
CONNECTOR_CURVE_PIECES = 8
CONNECTOR_CURVE_PIECE_THRESHOLD = 32


def connector_endpoint_ease(ease_type: EaseType, ease_frac: float) -> float:
    # Keep step endpoints at their note positions.
    if ease_frac <= 0:
        return 0.0
    if ease_frac >= 1:
        return 1.0
    return ease(ease_type, ease_frac)


def get_connector_interp_frac(
    ease_type: EaseType,
    head_ease_frac: float,
    tail_ease_frac: float,
    target_ease_frac: float,
    fallback_frac: float,
) -> float:
    if is_in_step_ease(ease_type):
        return 0.0
    return get_connector_interp_frac_from_eased_endpoints(
        ease_type,
        connector_endpoint_ease(ease_type, head_ease_frac),
        connector_endpoint_ease(ease_type, tail_ease_frac),
        target_ease_frac,
        fallback_frac,
    )


def get_connector_interp_frac_from_eased_endpoints(
    ease_type: EaseType,
    head_eased: float,
    tail_eased: float,
    target_ease_frac: float,
    fallback_frac: float,
) -> float:
    return safe_unlerp(
        head_eased,
        tail_eased,
        ease(ease_type, target_ease_frac),
        fallback_frac,
    )


def get_connector_fractions(
    ease_type: EaseType,
    head_target_time: float,
    head_ease_frac: float,
    tail_target_time: float,
    tail_ease_frac: float,
    target_time: float,
) -> tuple[float, float]:
    target_frac = safe_unlerp_clamped(head_target_time, tail_target_time, target_time)
    target_ease_frac = lerp(head_ease_frac, tail_ease_frac, target_frac)
    interp_frac = get_connector_interp_frac(
        ease_type,
        head_ease_frac,
        tail_ease_frac,
        target_ease_frac,
        target_frac,
    )
    return target_frac, interp_frac


def compute_slide_input_bounds(
    ease_type: EaseType, head: BaseNote | WatchBaseNote, tail: BaseNote | WatchBaseNote, t: float, leniency: float
) -> Quad:
    head_ease_frac = head.head_ease_frac
    tail_ease_frac = tail.tail_ease_frac
    if head.beat == tail.beat and (head.has_time_attachment or tail.has_time_attachment):
        head_ease_frac = 0.0
        tail_ease_frac = 1.0
    input_frac, input_interp_frac = get_connector_fractions(
        ease_type,
        head.target_time,
        head_ease_frac,
        tail.target_time,
        tail_ease_frac,
        t,
    )
    # Account for input offset by querying camera and stage geometry at the input timestamp.
    context = InputGeometryContext.at(t)
    head_geometry = input_geometry(head, context)
    tail_geometry = input_geometry(tail, context)
    geometry = +InputGeometry
    geometry.lane = lerp(head_geometry.lane, tail_geometry.lane, input_interp_frac)
    geometry.mask @= interpolate_visual_masks(head_geometry.mask, tail_geometry.mask, input_interp_frac)
    geometry.y_offset = lerp(head_geometry.y_offset, tail_geometry.y_offset, input_frac)
    if head.beat == tail.beat:
        preparation = alloc(ElevationTransformPreparation)
        prepare_connector_elevation(preparation, head, tail, context)
        geometry.transform @= preparation.at(input_interp_frac, input_frac)
    else:
        geometry.transform @= blend_stage_transform(head_geometry.transform, tail_geometry.transform, input_interp_frac)
    return geometry.hitbox(context.layout, lerp(head.size, tail.size, input_interp_frac), leniency).bounds


def _connector_alpha_position(note: Any) -> float:
    if note.is_attached:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        if head.beat == tail.beat:
            return lerp(head.elevation, tail.elevation, note.head_ease_frac)
    return note.elevation


def _connector_alpha_root_frac(note: Any, head: Any, tail: Any) -> float:
    if note.index == head.index:
        return 0.0
    if note.index == tail.index:
        return 1.0
    if note.is_attached and note.attach_head_ref.index == head.index and note.attach_tail_ref.index == tail.index:
        return note.head_ease_frac
    return -1.0


def get_connector_alpha_frac(note: Any, segment_head: Any, segment_tail: Any) -> float:
    """Return linear alpha progress from authored time or elevation."""
    if segment_head.beat != segment_tail.beat:
        return safe_unlerp_clamped(segment_head.target_time, segment_tail.target_time, note.target_time)
    if note.index == segment_head.index:
        return 0.0
    if note.index == segment_tail.index:
        return 1.0

    # Attachment fractions handle equal note heights on stages with different elevations.
    source_ref = +segment_head.ref()
    if not segment_head.is_attached:
        source_ref @= segment_tail.ref()
        if not segment_tail.is_attached:
            source_ref @= note.ref()
    source = source_ref.get()
    if source.is_attached:
        head = source.attach_head_ref.get()
        tail = source.attach_tail_ref.get()
        if head.beat == tail.beat:
            start = _connector_alpha_root_frac(segment_head, head, tail)
            end = _connector_alpha_root_frac(segment_tail, head, tail)
            position = _connector_alpha_root_frac(note, head, tail)
            if min(start, end, position) >= 0:
                return safe_unlerp_clamped(start, end, position)

    return safe_unlerp_clamped(
        _connector_alpha_position(segment_head),
        _connector_alpha_position(segment_tail),
        _connector_alpha_position(note),
    )


class ConnectorKind(IntEnum):
    NONE = 0

    ACTIVE_NORMAL = 1
    ACTIVE_CRITICAL = 2
    DAMAGE = 3
    FAKE_ACTIVE_NORMAL = 51
    FAKE_ACTIVE_CRITICAL = 52
    FAKE_DAMAGE = 53

    ACTIVE_NORMAL_NEUTRAL = 11
    ACTIVE_NORMAL_RED = 12
    ACTIVE_NORMAL_GREEN = 13
    ACTIVE_NORMAL_BLUE = 14
    ACTIVE_NORMAL_YELLOW = 15
    ACTIVE_NORMAL_PURPLE = 16
    ACTIVE_NORMAL_CYAN = 17
    ACTIVE_NORMAL_BLACK = 18
    ACTIVE_CRITICAL_NEUTRAL = 21
    ACTIVE_CRITICAL_RED = 22
    ACTIVE_CRITICAL_GREEN = 23
    ACTIVE_CRITICAL_BLUE = 24
    ACTIVE_CRITICAL_YELLOW = 25
    ACTIVE_CRITICAL_PURPLE = 26
    ACTIVE_CRITICAL_CYAN = 27
    ACTIVE_CRITICAL_BLACK = 28
    DAMAGE_NEUTRAL = 31
    DAMAGE_RED = 32
    DAMAGE_GREEN = 33
    DAMAGE_BLUE = 34
    DAMAGE_YELLOW = 35
    DAMAGE_PURPLE = 36
    DAMAGE_CYAN = 37
    DAMAGE_BLACK = 38
    FAKE_ACTIVE_NORMAL_NEUTRAL = 61
    FAKE_ACTIVE_NORMAL_RED = 62
    FAKE_ACTIVE_NORMAL_GREEN = 63
    FAKE_ACTIVE_NORMAL_BLUE = 64
    FAKE_ACTIVE_NORMAL_YELLOW = 65
    FAKE_ACTIVE_NORMAL_PURPLE = 66
    FAKE_ACTIVE_NORMAL_CYAN = 67
    FAKE_ACTIVE_NORMAL_BLACK = 68
    FAKE_ACTIVE_CRITICAL_NEUTRAL = 71
    FAKE_ACTIVE_CRITICAL_RED = 72
    FAKE_ACTIVE_CRITICAL_GREEN = 73
    FAKE_ACTIVE_CRITICAL_BLUE = 74
    FAKE_ACTIVE_CRITICAL_YELLOW = 75
    FAKE_ACTIVE_CRITICAL_PURPLE = 76
    FAKE_ACTIVE_CRITICAL_CYAN = 77
    FAKE_ACTIVE_CRITICAL_BLACK = 78
    FAKE_DAMAGE_NEUTRAL = 81
    FAKE_DAMAGE_RED = 82
    FAKE_DAMAGE_GREEN = 83
    FAKE_DAMAGE_BLUE = 84
    FAKE_DAMAGE_YELLOW = 85
    FAKE_DAMAGE_PURPLE = 86
    FAKE_DAMAGE_CYAN = 87
    FAKE_DAMAGE_BLACK = 88

    GUIDE_NEUTRAL = 101
    GUIDE_RED = 102
    GUIDE_GREEN = 103
    GUIDE_BLUE = 104
    GUIDE_YELLOW = 105
    GUIDE_PURPLE = 106
    GUIDE_CYAN = 107
    GUIDE_BLACK = 108


class ConnectorLayer(IntEnum):
    TOP = 0
    BOTTOM = 1
    UNDER = 2
    OVER = 3


class SegmentPresentation(IntEnum):
    DEFAULT = 0
    FULL_SCREEN = 1


ActiveConnectorKind = Literal[
    ConnectorKind.ACTIVE_NORMAL,
    ConnectorKind.ACTIVE_CRITICAL,
    ConnectorKind.FAKE_ACTIVE_NORMAL,
    ConnectorKind.FAKE_ACTIVE_CRITICAL,
    ConnectorKind.ACTIVE_NORMAL_NEUTRAL,
    ConnectorKind.ACTIVE_NORMAL_RED,
    ConnectorKind.ACTIVE_NORMAL_GREEN,
    ConnectorKind.ACTIVE_NORMAL_BLUE,
    ConnectorKind.ACTIVE_NORMAL_YELLOW,
    ConnectorKind.ACTIVE_NORMAL_PURPLE,
    ConnectorKind.ACTIVE_NORMAL_CYAN,
    ConnectorKind.ACTIVE_NORMAL_BLACK,
    ConnectorKind.ACTIVE_CRITICAL_NEUTRAL,
    ConnectorKind.ACTIVE_CRITICAL_RED,
    ConnectorKind.ACTIVE_CRITICAL_GREEN,
    ConnectorKind.ACTIVE_CRITICAL_BLUE,
    ConnectorKind.ACTIVE_CRITICAL_YELLOW,
    ConnectorKind.ACTIVE_CRITICAL_PURPLE,
    ConnectorKind.ACTIVE_CRITICAL_CYAN,
    ConnectorKind.ACTIVE_CRITICAL_BLACK,
    ConnectorKind.FAKE_ACTIVE_NORMAL_NEUTRAL,
    ConnectorKind.FAKE_ACTIVE_NORMAL_RED,
    ConnectorKind.FAKE_ACTIVE_NORMAL_GREEN,
    ConnectorKind.FAKE_ACTIVE_NORMAL_BLUE,
    ConnectorKind.FAKE_ACTIVE_NORMAL_YELLOW,
    ConnectorKind.FAKE_ACTIVE_NORMAL_PURPLE,
    ConnectorKind.FAKE_ACTIVE_NORMAL_CYAN,
    ConnectorKind.FAKE_ACTIVE_NORMAL_BLACK,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_NEUTRAL,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_RED,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_GREEN,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_BLUE,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_YELLOW,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_PURPLE,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_CYAN,
    ConnectorKind.FAKE_ACTIVE_CRITICAL_BLACK,
]

DamageConnectorKind = Literal[
    ConnectorKind.DAMAGE,
    ConnectorKind.FAKE_DAMAGE,
    ConnectorKind.DAMAGE_NEUTRAL,
    ConnectorKind.DAMAGE_RED,
    ConnectorKind.DAMAGE_GREEN,
    ConnectorKind.DAMAGE_BLUE,
    ConnectorKind.DAMAGE_YELLOW,
    ConnectorKind.DAMAGE_PURPLE,
    ConnectorKind.DAMAGE_CYAN,
    ConnectorKind.DAMAGE_BLACK,
    ConnectorKind.FAKE_DAMAGE_NEUTRAL,
    ConnectorKind.FAKE_DAMAGE_RED,
    ConnectorKind.FAKE_DAMAGE_GREEN,
    ConnectorKind.FAKE_DAMAGE_BLUE,
    ConnectorKind.FAKE_DAMAGE_YELLOW,
    ConnectorKind.FAKE_DAMAGE_PURPLE,
    ConnectorKind.FAKE_DAMAGE_CYAN,
    ConnectorKind.FAKE_DAMAGE_BLACK,
]

SlideConnectorKind = ActiveConnectorKind | DamageConnectorKind

GuideConnectorKind = Literal[
    ConnectorKind.GUIDE_NEUTRAL,
    ConnectorKind.GUIDE_RED,
    ConnectorKind.GUIDE_GREEN,
    ConnectorKind.GUIDE_BLUE,
    ConnectorKind.GUIDE_YELLOW,
    ConnectorKind.GUIDE_PURPLE,
    ConnectorKind.GUIDE_CYAN,
    ConnectorKind.GUIDE_BLACK,
]

BaseActiveConnectorKind = Literal[
    ConnectorKind.ACTIVE_NORMAL,
    ConnectorKind.ACTIVE_CRITICAL,
    ConnectorKind.FAKE_ACTIVE_NORMAL,
    ConnectorKind.FAKE_ACTIVE_CRITICAL,
]
BaseDamageConnectorKind = Literal[ConnectorKind.DAMAGE, ConnectorKind.FAKE_DAMAGE]
BaseConnectorKind = BaseActiveConnectorKind | BaseDamageConnectorKind | GuideConnectorKind | Literal[ConnectorKind.NONE]


class ConnectorVisualState(IntEnum):
    WAITING = 0
    INACTIVE = 1
    ACTIVE = 2


class ConnectorMaskStatus(IntEnum):
    OUTSIDE = -1
    NEEDS_CLIPPING = 0
    INSIDE = 1


@overload
def get_connector_base_kind(kind: ActiveConnectorKind) -> BaseActiveConnectorKind: ...


@overload
def get_connector_base_kind(kind: DamageConnectorKind) -> BaseDamageConnectorKind: ...


@overload
def get_connector_base_kind(
    kind: ActiveConnectorKind | DamageConnectorKind,
) -> BaseActiveConnectorKind | BaseDamageConnectorKind: ...


@overload
def get_connector_base_kind(kind: GuideConnectorKind) -> GuideConnectorKind: ...


@overload
def get_connector_base_kind(kind: ConnectorKind) -> BaseConnectorKind: ...


def get_connector_base_kind(kind: ConnectorKind) -> BaseConnectorKind:
    if ConnectorKind.ACTIVE_NORMAL_NEUTRAL <= kind <= ConnectorKind.ACTIVE_NORMAL_BLACK:
        return ConnectorKind.ACTIVE_NORMAL
    if ConnectorKind.ACTIVE_CRITICAL_NEUTRAL <= kind <= ConnectorKind.ACTIVE_CRITICAL_BLACK:
        return ConnectorKind.ACTIVE_CRITICAL
    if ConnectorKind.DAMAGE_NEUTRAL <= kind <= ConnectorKind.DAMAGE_BLACK:
        return ConnectorKind.DAMAGE
    if ConnectorKind.FAKE_ACTIVE_NORMAL_NEUTRAL <= kind <= ConnectorKind.FAKE_ACTIVE_NORMAL_BLACK:
        return ConnectorKind.FAKE_ACTIVE_NORMAL
    if ConnectorKind.FAKE_ACTIVE_CRITICAL_NEUTRAL <= kind <= ConnectorKind.FAKE_ACTIVE_CRITICAL_BLACK:
        return ConnectorKind.FAKE_ACTIVE_CRITICAL
    if ConnectorKind.FAKE_DAMAGE_NEUTRAL <= kind <= ConnectorKind.FAKE_DAMAGE_BLACK:
        return ConnectorKind.FAKE_DAMAGE
    return cast(BaseConnectorKind, kind)


def get_connector_style(kind: ConnectorKind) -> NoteStyle:
    """Return the note color override, or DEFAULT for guides and uncolored kinds."""
    if get_connector_base_kind(kind) != kind:
        return cast(NoteStyle, kind % 10)
    return NoteStyle.DEFAULT


def is_guide_connector(base_kind: BaseConnectorKind) -> bool:
    return ConnectorKind.GUIDE_NEUTRAL <= base_kind <= ConnectorKind.GUIDE_BLACK


def is_fake_active_connector(kind: ConnectorKind, *, base_kind: BaseConnectorKind | None = None) -> bool:
    if base_kind is None:
        base_kind = get_connector_base_kind(kind)
    return base_kind in {ConnectorKind.FAKE_ACTIVE_NORMAL, ConnectorKind.FAKE_ACTIVE_CRITICAL}


def is_fake_connector(kind: ConnectorKind) -> bool:
    return is_fake_active_connector(kind) or get_connector_base_kind(kind) == ConnectorKind.FAKE_DAMAGE


def should_show_connector_hitbox(kind: ConnectorKind, *, base_kind: BaseConnectorKind | None = None) -> bool:
    # Damage connectors handle input, but their ticks already show the input bounds.
    if base_kind is None:
        base_kind = get_connector_base_kind(kind)
    return base_kind in {ConnectorKind.ACTIVE_NORMAL, ConnectorKind.ACTIVE_CRITICAL}


def get_connector_input_leniency(kind: ConnectorKind, *, base_kind: BaseConnectorKind | None = None) -> float:
    if base_kind is None:
        base_kind = get_connector_base_kind(kind)
    if base_kind == ConnectorKind.DAMAGE:
        return 0.0
    return CONNECTOR_LENIENCY


def get_active_connector_sprites(kind: ActiveConnectorKind) -> ActiveConnectorSpriteSet:
    result = +ActiveConnectorSpriteSet
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            result @= ActiveSkin.active_slide_connector
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                result @= get_styled_active_connector_sprites(get_connector_style(kind), False)
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            result @= ActiveSkin.critical_active_slide_connector
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                result @= get_styled_active_connector_sprites(get_connector_style(kind), True)
        case _:
            assert_never(base_kind)
    return result


def get_guide_connector_sprite(kind: GuideConnectorKind) -> Sprite:
    result = +Sprite
    match kind:
        case ConnectorKind.GUIDE_NEUTRAL:
            result @= ActiveSkin.guide_neutral
        case ConnectorKind.GUIDE_RED:
            result @= ActiveSkin.guide_red
        case ConnectorKind.GUIDE_GREEN:
            result @= ActiveSkin.guide_green
        case ConnectorKind.GUIDE_BLUE:
            result @= ActiveSkin.guide_blue
        case ConnectorKind.GUIDE_YELLOW:
            result @= ActiveSkin.guide_yellow
        case ConnectorKind.GUIDE_PURPLE:
            result @= ActiveSkin.guide_purple
        case ConnectorKind.GUIDE_CYAN:
            result @= ActiveSkin.guide_cyan
        case ConnectorKind.GUIDE_BLACK:
            result @= ActiveSkin.guide_black
        case _:
            assert_never(kind)
    return result


def get_damage_connector_sprite(kind: ConnectorKind = ConnectorKind.DAMAGE) -> Sprite:
    result = +Sprite
    result @= ActiveSkin.damage_slide_connector
    if get_connector_style(kind) != NoteStyle.DEFAULT:
        result @= get_styled_damage_connector_sprites(get_connector_style(kind)).connection.normal
    return result


def get_damage_connector_active_sprite(kind: ConnectorKind = ConnectorKind.DAMAGE) -> Sprite:
    result = +Sprite
    result @= ActiveSkin.damage_slide_connector_active
    if get_connector_style(kind) != NoteStyle.DEFAULT:
        result @= get_styled_damage_connector_sprites(get_connector_style(kind)).connection.active
    return result


def get_connector_depth_layer(base_kind: BaseConnectorKind, layer: ConnectorLayer) -> Layer:
    result = +Layer
    active = base_kind in {
        ConnectorKind.ACTIVE_NORMAL,
        ConnectorKind.ACTIVE_CRITICAL,
        ConnectorKind.FAKE_ACTIVE_NORMAL,
        ConnectorKind.FAKE_ACTIVE_CRITICAL,
    }
    match layer:
        case ConnectorLayer.TOP:
            if active:
                result @= layers.active_slide_connector_top
            else:
                result @= layers.guide_connector_top
        case ConnectorLayer.BOTTOM:
            if active:
                result @= layers.active_slide_connector_bottom
            else:
                result @= layers.guide_connector_bottom
        case ConnectorLayer.UNDER:
            if active:
                result @= layers.active_slide_connector_under
            else:
                result @= layers.guide_connector_under
        case ConnectorLayer.OVER:
            if active:
                result @= layers.active_slide_connector_over
            else:
                result @= layers.guide_connector_over
        case _:
            assert_never(layer)
    return result


def get_connector_depth_order(base_kind: BaseConnectorKind, active: bool = False) -> int:
    match base_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            return 3 - active
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            return 1 - active
        case ConnectorKind.DAMAGE | ConnectorKind.FAKE_DAMAGE:
            return 9 - active
        case (
            ConnectorKind.GUIDE_NEUTRAL
            | ConnectorKind.GUIDE_RED
            | ConnectorKind.GUIDE_GREEN
            | ConnectorKind.GUIDE_BLUE
            | ConnectorKind.GUIDE_YELLOW
            | ConnectorKind.GUIDE_PURPLE
            | ConnectorKind.GUIDE_CYAN
            | ConnectorKind.GUIDE_BLACK
        ):
            return base_kind - ConnectorKind.GUIDE_NEUTRAL
        case ConnectorKind.NONE:
            return 0
        case _:
            assert_never(base_kind)


def get_connector_z(
    kind: ConnectorKind, target_time: float, lane: float, active: bool, layer: ConnectorLayer, *, elevation: float = 0.0
) -> ZIndexes:
    result = +ZIndexes
    base_kind = get_connector_base_kind(kind)
    if base_kind != ConnectorKind.NONE:
        result @= get_z(
            get_connector_depth_layer(base_kind, layer),
            time=target_time,
            lane=lane,
            etc=get_connector_depth_order(base_kind, active),
            elevation=elevation,
            invert_time=True,
        )
    return result


def get_guide_connector_layer_z(
    layer: ConnectorLayer, target_time: float, lane: float, etc: int, *, elevation: float = 0.0
) -> ZIndexes:
    return get_z(
        get_connector_depth_layer(ConnectorKind.GUIDE_NEUTRAL, layer),
        time=target_time,
        lane=lane,
        etc=etc,
        elevation=elevation,
        invert_time=True,
    )


def get_active_connector_z_offset(kind: ActiveConnectorKind | DamageConnectorKind, active: bool) -> int:
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case (
            ConnectorKind.ACTIVE_NORMAL
            | ConnectorKind.FAKE_ACTIVE_NORMAL
            | ConnectorKind.ACTIVE_CRITICAL
            | ConnectorKind.FAKE_ACTIVE_CRITICAL
            | ConnectorKind.DAMAGE
            | ConnectorKind.FAKE_DAMAGE
        ):
            return get_connector_depth_order(base_kind, active)
        case _:
            assert_never(base_kind)


def get_connector_alpha_option(kind: ConnectorKind, *, base_kind: BaseConnectorKind | None = None) -> float:
    if base_kind is None:
        base_kind = get_connector_base_kind(kind)
    match base_kind:
        case (
            ConnectorKind.ACTIVE_NORMAL
            | ConnectorKind.FAKE_ACTIVE_NORMAL
            | ConnectorKind.ACTIVE_CRITICAL
            | ConnectorKind.FAKE_ACTIVE_CRITICAL
        ):
            return Options.slide_alpha
        case ConnectorKind.DAMAGE | ConnectorKind.FAKE_DAMAGE:
            return Options.slide_alpha
        case (
            ConnectorKind.GUIDE_NEUTRAL
            | ConnectorKind.GUIDE_RED
            | ConnectorKind.GUIDE_GREEN
            | ConnectorKind.GUIDE_BLUE
            | ConnectorKind.GUIDE_YELLOW
            | ConnectorKind.GUIDE_PURPLE
            | ConnectorKind.GUIDE_CYAN
            | ConnectorKind.GUIDE_BLACK
        ):
            return Options.guide_alpha
        case ConnectorKind.NONE:
            return 0.0
        case _:
            assert_never(base_kind)


def get_connector_quality_option(kind: ConnectorKind, *, base_kind: BaseConnectorKind | None = None) -> float:
    if base_kind is None:
        base_kind = get_connector_base_kind(kind)
    match base_kind:
        case (
            ConnectorKind.ACTIVE_NORMAL
            | ConnectorKind.FAKE_ACTIVE_NORMAL
            | ConnectorKind.ACTIVE_CRITICAL
            | ConnectorKind.FAKE_ACTIVE_CRITICAL
        ):
            return Options.slide_quality
        case ConnectorKind.DAMAGE | ConnectorKind.FAKE_DAMAGE:
            return Options.slide_quality
        case (
            ConnectorKind.GUIDE_NEUTRAL
            | ConnectorKind.GUIDE_RED
            | ConnectorKind.GUIDE_GREEN
            | ConnectorKind.GUIDE_BLUE
            | ConnectorKind.GUIDE_YELLOW
            | ConnectorKind.GUIDE_PURPLE
            | ConnectorKind.GUIDE_CYAN
            | ConnectorKind.GUIDE_BLACK
        ):
            return Options.guide_quality
        case ConnectorKind.NONE:
            return 0
        case _:
            assert_never(base_kind)


class ConnectorRenderInfo(Record):
    base_kind: BaseConnectorKind
    normal_sprite: Sprite
    active_sprite: Sprite
    depth_layer: Layer
    normal_depth_order: int
    alpha: float
    quality: float
    head_alpha_frac: float
    tail_alpha_frac: float


def get_connector_render_info(kind: ConnectorKind, layer: ConnectorLayer) -> ConnectorRenderInfo:
    normal_sprite = Sprite(-1)
    active_sprite = Sprite(-1)
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case (
            ConnectorKind.ACTIVE_NORMAL
            | ConnectorKind.ACTIVE_CRITICAL
            | ConnectorKind.FAKE_ACTIVE_NORMAL
            | ConnectorKind.FAKE_ACTIVE_CRITICAL
        ):
            sprites = get_active_connector_sprites(cast(ActiveConnectorKind, kind))
            normal_sprite @= sprites.connection.normal
            active_sprite @= sprites.connection.active
        case (
            ConnectorKind.GUIDE_NEUTRAL
            | ConnectorKind.GUIDE_RED
            | ConnectorKind.GUIDE_GREEN
            | ConnectorKind.GUIDE_BLUE
            | ConnectorKind.GUIDE_YELLOW
            | ConnectorKind.GUIDE_PURPLE
            | ConnectorKind.GUIDE_CYAN
            | ConnectorKind.GUIDE_BLACK
        ):
            sprites = get_guide_connector_sprite(cast(GuideConnectorKind, kind))
            normal_sprite @= sprites
        case ConnectorKind.DAMAGE:
            normal_sprite @= get_damage_connector_sprite(kind)
            active_sprite @= get_damage_connector_active_sprite(kind)
        case ConnectorKind.FAKE_DAMAGE:
            normal_sprite @= get_damage_connector_sprite(kind)
        case ConnectorKind.NONE:
            pass
        case _:
            assert_never(base_kind)

    result = ConnectorRenderInfo(
        base_kind=base_kind,
        normal_sprite=normal_sprite,
        active_sprite=active_sprite,
        depth_layer=Layer(0, 0),
        normal_depth_order=0,
        alpha=get_connector_alpha_option(kind, base_kind=base_kind),
        quality=get_connector_quality_option(kind, base_kind=base_kind),
        head_alpha_frac=0.0,
        tail_alpha_frac=1.0,
    )
    if Options.disable_fake_notes and is_fake_connector(base_kind):
        result.alpha = 0.0
    if base_kind != ConnectorKind.NONE:
        result.depth_layer = get_connector_depth_layer(base_kind, layer)
        result.normal_depth_order = get_connector_depth_order(base_kind)
    return result


def connector_notes_ready(connector: Connector | WatchConnector) -> bool:
    # The endpoint notes may be hidden even when the connector is visible.
    return (
        connector.head.preprocess_done
        and connector.tail.preprocess_done
        and connector.segment_head.preprocess_done
        and connector.segment_tail.preprocess_done
        and (connector.active_head_ref.index <= 0 or connector.active_head.preprocess_done)
        and (connector.active_tail_ref.index <= 0 or connector.active_tail.preprocess_done)
    )


def prepare_note_connector(connector: Connector | WatchConnector):
    head, tail = connector.head, connector.tail
    segment_head, segment_tail = connector.segment_head, connector.segment_tail
    connector.visual_active_interval.start = min(head.target_time, tail.target_time)
    connector.visual_active_interval.end = max(head.target_time, tail.target_time)
    connector.ease_over_elevation = head.beat == tail.beat
    connector.time_attachment_slice = connector.ease_over_elevation and (
        head.has_time_attachment or tail.has_time_attachment
    )
    connector.shared_stage_transform = share_stage_transform(head, tail)
    connector.shared_trajectory = share_trajectory(head, tail)
    connector.identity_stage = (
        connector.shared_stage_transform
        and head.elevation == 0
        and (head.stage_ref.index <= 0 or head.stage_ref.get().first_transform_change_ref.index <= 0)
    )
    prepare_connector_band(connector)
    connector.kind = segment_head.segment_kind
    connector.render_info = get_connector_render_info(connector.kind, segment_head.segment_layer)
    connector.ease_type = head.connector_ease
    if connector.shared_trajectory and connector.shared_stage_transform:
        # The ribbon has no height. The slide can still have a head and hitboxes.
        connector.render_info.alpha = 0.0
    elif is_guide_connector(connector.render_info.base_kind):
        # The authored opacity domain is fixed, even on moving stages.
        connector.render_info.head_alpha_frac = get_connector_alpha_frac(head, segment_head, segment_tail)
        connector.render_info.tail_alpha_frac = get_connector_alpha_frac(tail, segment_head, segment_tail)
        if connector.shared_stage_transform and segment_head.segment_through_judge_line:
            connector.stopped_progress.prepare(head, tail)


def prepare_connector_lifetime(connector: Connector | WatchConnector, *, play_offset: float | None = None) -> float:
    """Schedule the connector and return when its ribbon can first draw.

    Play can spawn it earlier to own a slide or update its replay stream.
    """
    head, tail = connector.head, connector.tail
    group = connector.segment_head.timescale_group
    active_start = connector.visual_active_interval.start
    if play_offset is not None:
        active_start += min(0, play_offset)
    start = min(active_start, connector_approach_start(head, tail))
    # Hidden active sections still provide slide-head ownership and hitboxes.
    if connector.active_head_ref.index <= 0:
        connector.end_time = connector_visibility_end(head, tail, group, connector.end_time, start)
        start = connector_visibility_start(head, tail, group, start, connector.end_time)
        if start >= connector.end_time or connector.end_time <= MIN_START_TIME:
            return inf

    spawn = start
    if play_offset is not None and connector.active_head_ref.index > 0:
        active_start = min(active_start, connector.active_head.target_time + min(0, play_offset))
        spawn = min(spawn, active_start)
        if connector.head_ref.index == connector.active_head_ref.index:
            # The manager spawned in initialize starts updating on the next frame.
            spawn = min(spawn, head.spawn_eligibility_time, tail.spawn_eligibility_time)

    head.extend_stage_windows(spawn - 1.0, connector.end_time + 1.0)
    tail.extend_stage_windows(spawn - 1.0, connector.end_time + 1.0)
    register_note_group_window(head, spawn, connector.end_time)
    register_note_group_window(tail, spawn, connector.end_time)
    register_group_window(group, spawn, connector.end_time)

    # Keep the stage and group windows even if the ribbon can skip updates.
    trim_guide_lifetime(connector, start)
    connector.scheduled_spawn_time = active_start if is_collapsed_slide(connector) else spawn
    return start


def is_collapsed_slide(connector: Connector | WatchConnector) -> bool:
    # A zero-length segment can still own a longer slide and its effects.
    return (
        connector.shared_trajectory
        and connector.shared_stage_transform
        and connector.active_head_ref.index > 0
        and connector.active_head.target_time == connector.active_tail.target_time
    )


def trim_guide_lifetime(connector: Connector | WatchConnector, start: float):
    """Despawn a guide once both ends are past the judge line and cannot return to the screen."""
    if (
        connector.active_head_ref.index > 0
        or not connector.segment_head.segment_through_judge_line
        or not is_guide_connector(connector.render_info.base_kind)
    ):
        return
    head, tail = connector.head, connector.tail
    if head.is_attached or tail.is_attached or head.timescale_group.index != tail.timescale_group.index:
        return
    # The distance from either hit stays linear within one constant-speed event.
    ref = head.target_position.event_ref
    if ref <= 0 or ref != tail.target_position.event_ref:
        return
    event = timescale_change_archetype().at(ref)
    speed = event.timescale
    if speed <= 0:
        return
    if event.next_ref.index > 0 and (
        event.event_end <= connector.end_time or not is_in_step_ease(event.timescale_ease)
    ):
        return
    # Progress is 1 at the hit, then grows by speed / preempt. Account for
    # the largest stage offset and leave the usual spawn margin for rounding.
    offset = max(0.0, basic_note_offset_bounds(head).end, basic_note_offset_bounds(tail).end)
    distance = (conservative_progress_bounds().end - 1 + offset) * group_preempt_time(head.timescale_group)
    end = connector.visual_active_interval.end + distance / speed + SPAWN_PADDING
    if start < end < connector.end_time:
        connector.end_time = end


def _unprojected_elevation(note: BaseNote | WatchBaseNote) -> float:
    if note.stage_ref.index > 0:
        return note.stage_ref.get().props.elevation + note.elevation
    return note.elevation


def draw_note_connector(connector: Connector | WatchConnector, visual_state: ConnectorVisualState):
    head = connector.head
    tail = connector.tail
    segment_head = connector.segment_head
    segment_tail = connector.segment_tail
    if connector.render_info.alpha <= 0:
        return
    shared_stage_transform = connector.shared_stage_transform
    tail_note_alpha = tail.visual_note_alpha
    head_note_alpha = tail_note_alpha if shared_stage_transform else head.visual_note_alpha
    if head_note_alpha <= 0 and tail_note_alpha <= 0:
        return
    tail_offset = tail.visual_y_offset
    head_offset = tail_offset if shared_stage_transform else head.visual_y_offset
    head_frac = 0.0
    if connector.stopped_progress.applies_to(tail):
        head_passed = False
        head_visual_progress = connector.stopped_progress.head - head_offset
        tail_visual_progress = connector.stopped_progress.tail - tail_offset
    else:
        tail_progress = note_progress(tail, connector.tail_trajectory_first, connector.tail_trajectory_second, time())
        tail_visual_progress = tail_progress - tail_offset
        head_passed = time() >= head.target_time and not segment_head.segment_through_judge_line
        if head_passed:
            head_frac = safe_unlerp_clamped(head.target_time, tail.target_time, time())
            head_visual_progress = 1.0 - lerp(head_offset, tail_offset, head_frac)
        elif connector.shared_trajectory:
            # Different stages can also coincide for part of their animation.
            if (
                head_offset == tail_offset
                and head.elevation == tail.elevation
                and segment_head.segment_presentation == SegmentPresentation.DEFAULT
                and (head.stage_ref.index <= 0 or not head.stage_ref.get().props.has_transform())
                and (tail.stage_ref.index <= 0 or not tail.stage_ref.get().props.has_transform())
            ):
                return
            head_visual_progress = tail_progress - head_offset
        else:
            head_visual_progress = (
                note_progress(head, connector.head_trajectory_first, connector.head_trajectory_second, time())
                - head_offset
            )
    if segment_head.segment_presentation == SegmentPresentation.DEFAULT and segment_outside_progress_range(
        head_visual_progress, tail_visual_progress
    ):
        return

    head_transform = +StageTransform
    tail_transform = +StageTransform
    # Only a shared stage can discard the pivot without affecting rotation blends.
    if connector.identity_stage or (shared_stage_transform and not tail.has_stage_transform()):
        if segment_head.segment_presentation == SegmentPresentation.DEFAULT and (
            max(head_visual_progress, tail_visual_progress) <= DynamicLayout.connector_start
            or min(head_visual_progress, tail_visual_progress) >= DynamicLayout.connector_cutoff
        ):
            return
        tail_transform @= identity_stage_transform()
    else:
        if outside_flat_view(connector.lane_distance, head_visual_progress, tail_visual_progress):
            return
        tail_transform @= tail.visual_stage_transform()
        if (
            connector.band_radius > 0
            and tail_transform.projection.elevation == 0
            and not tail.stage_ref.get().props.mask_notes
            and connector_band_off_screen(
                tail.stage_ref.get().props.pivot_lane + connector.band_rel_lane,
                connector.band_radius,
                head_visual_progress,
                tail_visual_progress,
                tail_transform,
            )
        ):
            return
    head_mask = +VisualMask
    tail_mask = +VisualMask
    if shared_stage_transform:
        # Both notes are unattached and share the same pivot and mask.
        head_transform @= tail_transform
        if tail.stage_ref.index > 0:
            stage = tail.stage_ref.get().props
            head_lane = stage.pivot_lane + head.rel_lane
            tail_lane = stage.pivot_lane + tail.rel_lane
            tail_mask @= stage_visual_mask(stage, tail.stage_ref.index)
            head_mask @= tail_mask
        else:
            head_lane = head.lane
            tail_lane = tail.lane
    else:
        tail_mask @= tail.visual_mask
        head_transform @= head.visual_stage_transform()
        head_mask @= head.visual_mask
        head_lane = head.visual_lane
        tail_lane = tail.visual_lane
    head_size = head.size
    head_target_time = head.target_time
    head_ease_frac = head.head_ease_frac
    tail_ease_frac = tail.tail_ease_frac
    if head_passed:
        head_target_time = time()
        head_note_alpha = lerp(head_note_alpha, tail_note_alpha, head_frac)
        if not is_in_step_ease(connector.ease_type) and head_frac > 0:
            head_ease_frac = lerp(head.head_ease_frac, tail_ease_frac, head_frac)
            head_interp_frac = get_connector_interp_frac(
                connector.ease_type,
                head.head_ease_frac,
                tail_ease_frac,
                head_ease_frac,
                head_frac,
            )
            head_lane = lerp(head_lane, tail_lane, head_interp_frac)
            head_size = lerp(head_size, tail.size, head_interp_frac)
            if head_mask.enabled and tail_mask.enabled:
                head_mask.left = lerp(head_mask.left, tail_mask.left, head_interp_frac)
                head_mask.right = lerp(head_mask.right, tail_mask.right, head_interp_frac)
            if not shared_stage_transform:
                head_transform @= blend_stage_transform(head_transform, tail_transform, head_interp_frac)

    if connector.time_attachment_slice:
        # Same-beat slices of time attachments use their own elevation span.
        head_ease_frac = 0.0
        tail_ease_frac = 1.0

    elevation_preparation = alloc(ElevationTransformPreparation)
    elevation_preparation.ready = False

    def prepare_elevation() -> ElevationTransformPreparation:
        if connector.ease_over_elevation and not elevation_preparation.ready:
            prepare_connector_elevation(elevation_preparation, head, tail)
        return elevation_preparation

    info = connector.render_info
    if is_guide_connector(info.base_kind):
        head_alpha_frac = info.head_alpha_frac
        if head_passed:
            if segment_head.beat == segment_tail.beat:
                head_alpha_frac = lerp(head_alpha_frac, info.tail_alpha_frac, head_frac)
            else:
                head_alpha_frac = safe_unlerp_clamped(segment_head.target_time, segment_tail.target_time, time())
        head_note_alpha *= lerp(segment_head.segment_alpha, segment_tail.segment_alpha, head_alpha_frac)
        tail_note_alpha *= lerp(segment_head.segment_alpha, segment_tail.segment_alpha, info.tail_alpha_frac)

    # Compare heights before projection. When only height rises on one stage, clamping
    # cannot bend either edge. One quad keeps the head's depth. Descending spans use
    # the rounded, interpolated tail depth and gradients need a depth for each strip.
    straight_elevation = (
        connector.ease_over_elevation
        and not head.is_attached
        and not tail.is_attached
        and (
            _unprojected_elevation(head) == _unprojected_elevation(tail)
            or (
                head.stage_ref.index == tail.stage_ref.index
                and head.elevation < tail.elevation
                and head_lane == tail_lane
                and head_size == tail.size
                and head_note_alpha == tail_note_alpha
            )
        )
    )
    draw_connector(
        render_info=connector.render_info,
        visual_state=visual_state,
        ease_type=connector.ease_type,
        head_lane=head_lane,
        head_size=head_size,
        head_visual_progress=head_visual_progress,
        head_target_time=head_target_time,
        head_ease_frac=head_ease_frac,
        tail_lane=tail_lane,
        tail_size=tail.size,
        tail_visual_progress=tail_visual_progress,
        tail_target_time=tail.target_time,
        tail_ease_frac=tail_ease_frac,
        straight_elevation=straight_elevation,
        segment_head_target_time=segment_head.target_time,
        segment_head_lane=segment_head.lane,
        presentation=segment_head.segment_presentation,
        bypass_tail_target_time_check=segment_head.segment_through_judge_line,
        head_transform=head_transform,
        tail_transform=tail_transform,
        shared_transform=shared_stage_transform,
        head_alpha=head_note_alpha,
        tail_alpha=tail_note_alpha,
        head_mask=head_mask,
        tail_mask=tail_mask,
        ease_over_elevation=connector.ease_over_elevation,
        prepare_elevation=prepare_elevation,
    )


def draw_connector(
    render_info: ConnectorRenderInfo,
    visual_state: ConnectorVisualState,
    ease_type: EaseType,
    head_lane: float,
    head_size: float,
    head_visual_progress: float,
    head_target_time: float,
    head_ease_frac: float,
    tail_lane: float,
    tail_size: float,
    tail_visual_progress: float,
    tail_target_time: float,
    tail_ease_frac: float,
    segment_head_target_time: float,
    segment_head_lane: float,
    presentation: SegmentPresentation,
    bypass_tail_target_time_check: bool,
    head_transform: StageTransform | None,
    tail_transform: StageTransform | None,
    head_alpha: float,
    tail_alpha: float,
    head_mask: VisualMask | None = None,
    tail_mask: VisualMask | None = None,
    shared_transform: bool = False,
    ease_over_elevation: bool = False,
    prepare_elevation: PrepareElevation | None = None,
    straight_elevation: bool = False,
):
    match presentation:
        case SegmentPresentation.DEFAULT:
            if (
                head_visual_progress == tail_visual_progress
                and not (ease_over_elevation and not shared_transform)
                and (shared_transform or head_transform == tail_transform)
            ):
                return
        case SegmentPresentation.FULL_SCREEN:
            if head_target_time == tail_target_time or not (
                min(head_target_time, tail_target_time) <= time() <= max(head_target_time, tail_target_time)
            ):
                return
        case _:
            assert_never(presentation)

    base_kind = render_info.base_kind
    if base_kind == ConnectorKind.NONE or (head_alpha <= 0 and tail_alpha <= 0):
        return
    active_sprite = render_info.active_sprite
    if is_guide_connector(base_kind) or base_kind == ConnectorKind.FAKE_DAMAGE:
        visual_state = ConnectorVisualState.WAITING
    elif visual_state == ConnectorVisualState.INACTIVE and base_kind in (
        ConnectorKind.FAKE_ACTIVE_NORMAL,
        ConnectorKind.FAKE_ACTIVE_CRITICAL,
    ):
        visual_state = ConnectorVisualState.ACTIVE

    if time() >= tail_target_time and not bypass_tail_target_time_check:
        return

    z_normal = get_z(
        render_info.depth_layer,
        time=segment_head_target_time,
        lane=segment_head_lane,
        etc=render_info.normal_depth_order,
        invert_time=True,
    )
    z_active = +z_normal
    if visual_state == ConnectorVisualState.ACTIVE:
        if active_sprite.is_available:
            z_active @= get_z(
                render_info.depth_layer,
                time=segment_head_target_time,
                lane=segment_head_lane,
                etc=render_info.normal_depth_order - 1,
                invert_time=True,
            )
        else:
            visual_state = ConnectorVisualState.WAITING

    match presentation:
        case SegmentPresentation.DEFAULT:
            # Split in-out steps at the jump.
            piece_count = 1
            split_frac = 1.0
            if ease_type == EaseType.IN_OUT_STEP and (
                head_ease_frac < 0.5 < tail_ease_frac or (ease_over_elevation and tail_ease_frac < 0.5 < head_ease_frac)
            ):
                piece_count = 2
                split_frac = (0.5 - head_ease_frac) / (tail_ease_frac - head_ease_frac)
            for piece in range(piece_count):
                first_piece = piece == 0
                last_piece = piece == piece_count - 1
                piece_ease_type = ease_type
                constant_interp_frac = -1.0
                if is_step_ease(ease_type):
                    piece_ease_type = EaseType.NONE
                    constant_interp_frac = get_connector_interp_frac(
                        ease_type,
                        head_ease_frac,
                        tail_ease_frac,
                        ((head_ease_frac if first_piece else 0.5) + (tail_ease_frac if last_piece else 0.5)) / 2,
                        0.0,
                    )
                draw_connector_default(
                    render_info=render_info,
                    visual_state=visual_state,
                    ease_type=piece_ease_type,
                    z_normal=z_normal,
                    z_active=z_active,
                    head_lane=head_lane,
                    head_size=head_size,
                    head_visual_progress=(
                        head_visual_progress
                        if first_piece
                        else lerp(head_visual_progress, tail_visual_progress, split_frac)
                    ),
                    head_target_time=(
                        head_target_time if first_piece else lerp(head_target_time, tail_target_time, split_frac)
                    ),
                    head_ease_frac=head_ease_frac if first_piece else 0.5,
                    head_alpha=head_alpha if first_piece else lerp(head_alpha, tail_alpha, split_frac),
                    tail_lane=tail_lane,
                    tail_size=tail_size,
                    tail_visual_progress=(
                        tail_visual_progress
                        if last_piece
                        else lerp(head_visual_progress, tail_visual_progress, split_frac)
                    ),
                    tail_target_time=(
                        tail_target_time if last_piece else lerp(head_target_time, tail_target_time, split_frac)
                    ),
                    tail_ease_frac=tail_ease_frac if last_piece else 0.5,
                    tail_alpha=tail_alpha if last_piece else lerp(head_alpha, tail_alpha, split_frac),
                    head_transform=head_transform,
                    tail_transform=tail_transform,
                    head_mask=head_mask,
                    tail_mask=tail_mask,
                    shared_transform=shared_transform,
                    constant_interp_frac=constant_interp_frac,
                    ease_over_elevation=ease_over_elevation,
                    prepare_elevation=prepare_elevation,
                    straight_elevation=straight_elevation,
                    elevation_start_frac=0.0 if first_piece else split_frac,
                    elevation_end_frac=1.0 if last_piece else split_frac,
                )
        case SegmentPresentation.FULL_SCREEN:
            if head_transform is not None and tail_transform is not None:
                judge_frac = safe_unlerp_clamped(head_target_time, tail_target_time, time())
                elevation = lerp(head_transform.projection.elevation, tail_transform.projection.elevation, judge_frac)
                z_normal.z2 += elevation
                z_active.z2 += elevation
            draw_connector_full_screen(
                render_info=render_info,
                visual_state=visual_state,
                z_normal=z_normal,
                z_active=z_active,
                head_target_time=head_target_time,
                head_alpha=head_alpha,
                tail_target_time=tail_target_time,
                tail_alpha=tail_alpha,
            )
        case _:
            assert_never(presentation)


def masked_connector_extents_by_limits(
    lane: float,
    size: float,
    mask_left: float,
    mask_right: float,
) -> tuple[float, float, float]:
    """Return the masked lane, render size, and masked size for a connector endpoint."""
    if mask_right < mask_left:
        mask_left = (mask_left + mask_right) / 2
        mask_right = mask_left
    masked_left = clamp(lane - size, mask_left, mask_right)
    masked_right = clamp(lane + size, mask_left, mask_right)
    masked_size = (masked_right - masked_left) / 2
    mask_size = max(0.0, (mask_right - mask_left) / 2)
    render_size = min(masked_size if masked_size > 0 else CONNECTOR_ZERO_SIZE_FALLBACK, mask_size)
    render_lane = clamp((masked_left + masked_right) / 2, mask_left + render_size, mask_right - render_size)
    return render_lane, render_size, masked_size


class ConnectorRenderCache(Record):
    transform_valid: bool
    constant_transform: bool
    translation_only: bool
    no_stage_rotation: bool
    rigid_transform: bool
    interp_frac: float
    transform: StageScreenTransform
    edge_valid: bool
    left: Vec2
    right: Vec2
    elevation: float

    def prepare_transform(self, head: StageTransform, tail: StageTransform, constant_transform: bool):
        self.constant_transform = constant_transform
        if constant_transform:
            self.translation_only = head.sr == 0 and head.projection == IDENTITY_STAGE_SCREEN_TRANSFORM
        else:
            self.no_stage_rotation = head.sr == 0 and tail.sr == 0
            self.rigid_transform = (
                head.projection == IDENTITY_STAGE_SCREEN_TRANSFORM
                and tail.projection == IDENTITY_STAGE_SCREEN_TRANSFORM
            )
            self.translation_only = self.no_stage_rotation and self.rigid_transform

    def update_transform(self, head: StageTransform, tail: StageTransform, interp_frac: float):
        if not self.transform_valid or (not self.constant_transform and self.interp_frac != interp_frac):
            if self.constant_transform:
                self.transform @= head.to_screen_transform()
            elif self.no_stage_rotation:
                projection_frac = stage_projection_blend_frac(head.projection, tail.projection, interp_frac)
                self.transform @= StageScreenTransform(
                    a00=lerp(head.projection.a00, tail.projection.a00, projection_frac),
                    a01=lerp(head.projection.a01, tail.projection.a01, projection_frac),
                    a02=lerp(head.projection.a02, tail.projection.a02, projection_frac)
                    + lerp(head.tx, tail.tx, interp_frac),
                    a10=lerp(head.projection.a10, tail.projection.a10, projection_frac),
                    a11=lerp(head.projection.a11, tail.projection.a11, projection_frac),
                    a12=lerp(head.projection.a12, tail.projection.a12, projection_frac)
                    + lerp(head.ty, tail.ty, interp_frac),
                    elevation=lerp(head.projection.elevation, tail.projection.elevation, projection_frac),
                )
            elif self.rigid_transform:
                rotation = lerp(head.sr, tail.sr, interp_frac)
                stage_cos = cos(rotation)
                stage_sin = sin(rotation)
                pivot_x = lerp(head.px, tail.px, interp_frac)
                pivot_y = lerp(head.py, tail.py, interp_frac)
                self.transform @= StageScreenTransform(
                    a00=stage_cos,
                    a01=stage_sin,
                    a02=pivot_x * (1 - stage_cos) - stage_sin * pivot_y + lerp(head.tx, tail.tx, interp_frac),
                    a10=-stage_sin,
                    a11=stage_cos,
                    a12=pivot_y * (1 - stage_cos) + stage_sin * pivot_x + lerp(head.ty, tail.ty, interp_frac),
                    elevation=0.0,
                )
            else:
                self.transform @= blend_stage_transform(head, tail, interp_frac).to_screen_transform()
            self.interp_frac = interp_frac
            self.transform_valid = True

    def project_edge(self, lane: float, size: float, travel: float):
        width = tilt_width_factor(travel)
        left_x = (lane - size) * width * DynamicLayout.w_scale + DynamicLayout.x_translate
        right_x = (lane + size) * width * DynamicLayout.w_scale + DynamicLayout.x_translate
        y = travel * DynamicLayout.h_scale + DynamicLayout.t
        if DynamicLayout.rotate != 0:
            self.left @= rotate_with_camera(Vec2(left_x, y))
            self.right @= rotate_with_camera(Vec2(right_x, y))
        else:
            self.left @= Vec2(left_x, y)
            self.right @= Vec2(right_x, y)

    def set_segment_quad(self, quad: Quad, start_left: Vec2, start_right: Vec2, start_travel: float, end_travel: float):
        if start_travel >= end_travel:
            quad @= Quad(bl=start_left, br=start_right, tl=self.left, tr=self.right)
        else:
            quad @= Quad(bl=self.left, br=self.right, tl=start_left, tr=start_right)

    def project_fixed_edge(self, lane: float, size: float, travel: float, has_transform: bool):
        self.project_edge(lane, size if size > 0 else CONNECTOR_ZERO_SIZE_FALLBACK, travel)
        if has_transform:
            self.left @= self.transform.apply(self.left)
            self.right @= self.transform.apply(self.right)

    def update_edge(
        self,
        lane: float,
        size: float,
        travel: float,
        interp_frac: float,
        has_transform: bool,
        head: StageTransform | None,
        tail: StageTransform | None,
        ease_over_elevation: bool = False,
        elevation_transform: ElevationTransformPreparation | None = None,
        elevation_frac: float = 0.0,
    ):
        self.project_edge(lane, size, travel)
        self.elevation = 0.0
        if has_transform:
            assert head is not None
            assert tail is not None
            if ease_over_elevation:
                assert elevation_transform is not None
                transform = elevation_transform.at(interp_frac, elevation_frac).to_screen_transform()
                self.left @= transform.apply(self.left)
                self.right @= transform.apply(self.right)
                self.elevation = transform.elevation
            elif self.translation_only:
                if self.constant_transform:
                    x_offset = head.tx
                    y_offset = head.ty
                else:
                    x_offset = lerp(head.tx, tail.tx, interp_frac)
                    y_offset = lerp(head.ty, tail.ty, interp_frac)
                self.left.x += x_offset
                self.left.y += y_offset
                self.right.x += x_offset
                self.right.y += y_offset
            else:
                self.update_transform(head, tail, interp_frac)
                self.left @= self.transform.apply(self.left)
                self.right @= self.transform.apply(self.right)
                self.elevation = self.transform.elevation
        self.edge_valid = True


def connector_mask_status(
    start_lane: float, start_size: float, end_lane: float, end_size: float, left: float, right: float
) -> ConnectorMaskStatus:
    """Classify a connector whose edges each move in one direction."""
    # Let clipping handle zero-width endpoints so their fallback widths respect the mask.
    if start_size <= 0 or end_size <= 0:
        return ConnectorMaskStatus.NEEDS_CLIPPING
    left_min = min(start_lane - start_size, end_lane - end_size)
    right_max = max(start_lane + start_size, end_lane + end_size)
    if right_max <= left or left_min >= right:
        return ConnectorMaskStatus.OUTSIDE
    if left_min >= left and right_max <= right:
        return ConnectorMaskStatus.INSIDE
    return ConnectorMaskStatus.NEEDS_CLIPPING


def fixed_connector_span_length(
    start_lane: float,
    start_size: float,
    start_travel: float,
    end_lane: float,
    end_size: float,
    end_travel: float,
    transform: StageTransform | None,
    has_transform: bool,
) -> float:
    """Estimate the longer projected edge when both endpoints use the same transform."""
    start_width = tilt_width_factor(start_travel) * DynamicLayout.w_scale
    end_width = tilt_width_factor(end_travel) * DynamicLayout.w_scale
    left_change = (end_lane - end_size) * end_width - (start_lane - start_size) * start_width
    right_change = (end_lane + end_size) * end_width - (start_lane + start_size) * start_width
    y_change = (end_travel - start_travel) * DynamicLayout.h_scale
    if has_transform and transform is not None:
        p = transform.projection
        if p.a00 != 1 or p.a01 != 0 or p.a10 != 0 or p.a11 != 1:
            left = rotate_with_camera(Vec2(left_change, y_change))
            right = rotate_with_camera(Vec2(right_change, y_change))
            return sqrt(
                max(
                    (p.a00 * left.x + p.a01 * left.y) ** 2 + (p.a10 * left.x + p.a11 * left.y) ** 2,
                    (p.a00 * right.x + p.a01 * right.y) ** 2 + (p.a10 * right.x + p.a11 * right.y) ** 2,
                )
            )
    # Fixed rotations and translations do not change the edge lengths.
    return sqrt(max(left_change**2, right_change**2) + y_change**2)


def connector_segment_count(geometry_detail: float, alpha_range: float, quality: float, path_length: float) -> int:
    geometry_count = ceil(geometry_detail * quality)
    alpha_detail = alpha_range * quality / (2 * CONNECTOR_ALPHA_ERROR)
    alpha_count = ceil(alpha_detail)
    scaled_length = path_length * quality
    nominal_count = scaled_length / CONNECTOR_ALPHA_SEGMENT_LENGTH
    if nominal_count < alpha_count:
        error_ratio = max(1, alpha_detail / max(1, nominal_count))
        alpha_count = floor(min(alpha_count, nominal_count * sqrt(error_ratio)))
    return max(1, floor(min(max(geometry_count, alpha_count), scaled_length / CONNECTOR_MIN_SEGMENT_LENGTH)))


def draw_connector_default_segment(
    visual_state: ConnectorVisualState,
    normal_sprite: Sprite,
    active_sprite: Sprite,
    z_normal: ZIndexes,
    z_active: ZIndexes,
    base_a: float,
    start_lane: float,
    start_size: float,
    start_travel: float,
    start_interp_frac: float,
    end_lane: float,
    end_size: float,
    end_travel: float,
    end_interp_frac: float,
    has_transform: bool,
    head_transform: StageTransform | None,
    tail_transform: StageTransform | None,
    render_cache: ConnectorRenderCache,
    cache_edges: bool = False,
    ease_over_elevation: bool = False,
    elevation_transform: ElevationTransformPreparation | None = None,
    start_elevation_frac: float = 0.0,
    end_elevation_frac: float = 1.0,
):
    layout = +Quad
    segment_z_normal = +z_normal
    segment_z_active = +z_active
    if not cache_edges and not has_transform:
        layout @= layout_slide_connector_segment(start_lane, start_size, start_travel, end_lane, end_size, end_travel)
    else:
        # The draw loop invalidates this edge at clipped spans and invisible gaps.
        if not cache_edges or not render_cache.edge_valid:
            render_cache.update_edge(
                start_lane,
                start_size,
                start_travel,
                start_interp_frac,
                has_transform,
                head_transform,
                tail_transform,
                ease_over_elevation,
                elevation_transform,
                start_elevation_frac,
            )
        start_left = +render_cache.left
        start_right = +render_cache.right
        start_elevation = render_cache.elevation
        render_cache.update_edge(
            end_lane,
            end_size,
            end_travel,
            end_interp_frac,
            has_transform,
            head_transform,
            tail_transform,
            ease_over_elevation,
            elevation_transform,
            end_elevation_frac,
        )
        if has_transform:
            elevation = min(start_elevation, render_cache.elevation)
            segment_z_normal.z2 += elevation
            segment_z_active.z2 += elevation
        render_cache.set_segment_quad(layout, start_left, start_right, start_travel, end_travel)

    draw_connector_quad(layout, visual_state, normal_sprite, active_sprite, segment_z_normal, segment_z_active, base_a)


def draw_connector_masked_segment(
    visual_state: ConnectorVisualState,
    normal_sprite: Sprite,
    active_sprite: Sprite,
    z_normal: ZIndexes,
    z_active: ZIndexes,
    base_a: float,
    start_lane: float,
    start_size: float,
    start_travel: float,
    start_interp_frac: float,
    end_lane: float,
    end_size: float,
    end_travel: float,
    end_interp_frac: float,
    has_transform: bool,
    head_transform: StageTransform | None,
    tail_transform: StageTransform | None,
    render_cache: ConnectorRenderCache,
    head_mask: VisualMask,
    tail_mask: VisualMask,
    same_mask_stage: bool,
    ease_over_elevation: bool = False,
    elevation_transform: ElevationTransformPreparation | None = None,
    start_elevation_frac: float = 0.0,
    end_elevation_frac: float = 1.0,
):
    # Clipping can move the endpoints, so the previous edge cannot be reused.
    render_cache.edge_valid = False
    # Split at every edge crossing so hidden endpoints cannot discard a visible interior.
    split_fracs = VarArray[float, Dim[6]].new()
    split_fracs.append(1.0)
    if same_mask_stage:
        last_mask_left = next_mask_left = head_mask.left
        last_mask_right = next_mask_right = head_mask.right
        start_left = start_lane - start_size
        end_left = end_lane - end_size
        start_right = start_lane + start_size
        end_right = end_lane + end_size
        left_min = min(start_left, end_left)
        left_max = max(start_left, end_left)
        right_min = min(start_right, end_right)
        right_max = max(start_right, end_right)
        if left_min < head_mask.left < left_max:
            split_fracs.append((head_mask.left - start_left) / (end_left - start_left))
        if left_min < head_mask.right < left_max:
            split_fracs.append((head_mask.right - start_left) / (end_left - start_left))
        if right_min < head_mask.left < right_max:
            split_fracs.append((head_mask.left - start_right) / (end_right - start_right))
        if right_min < head_mask.right < right_max:
            split_fracs.append((head_mask.right - start_right) / (end_right - start_right))
    else:
        last_mask_left = lerp(head_mask.left, tail_mask.left, start_interp_frac)
        last_mask_right = lerp(head_mask.right, tail_mask.right, start_interp_frac)
        next_mask_left = lerp(head_mask.left, tail_mask.left, end_interp_frac)
        next_mask_right = lerp(head_mask.right, tail_mask.right, end_interp_frac)
        for distances in Array(
            Vec2(start_lane - start_size - last_mask_left, end_lane - end_size - next_mask_left),
            Vec2(start_lane - start_size - last_mask_right, end_lane - end_size - next_mask_right),
            Vec2(start_lane + start_size - last_mask_left, end_lane + end_size - next_mask_left),
            Vec2(start_lane + start_size - last_mask_right, end_lane + end_size - next_mask_right),
            Vec2(last_mask_right - last_mask_left, next_mask_right - next_mask_left),
        ):
            start_distance = distances.x
            end_distance = distances.y
            if min(start_distance, end_distance) < 0 < max(start_distance, end_distance):
                split_fracs.append(-start_distance / (end_distance - start_distance))
    split_fracs.sort()

    subsegment_start_lane, subsegment_start_size, subsegment_start_masked_size = masked_connector_extents_by_limits(
        start_lane,
        start_size,
        last_mask_left,
        last_mask_right,
    )
    subsegment_start_frac = 0.0
    subsegment_start_travel = start_travel
    subsegment_start_interp_frac = start_interp_frac
    for subsegment_end_frac in split_fracs:
        if subsegment_end_frac <= subsegment_start_frac:
            continue
        subsegment_end_lane, subsegment_end_size, subsegment_end_masked_size = masked_connector_extents_by_limits(
            lerp(start_lane, end_lane, subsegment_end_frac),
            lerp(start_size, end_size, subsegment_end_frac),
            lerp(last_mask_left, next_mask_left, subsegment_end_frac),
            lerp(last_mask_right, next_mask_right, subsegment_end_frac),
        )
        subsegment_end_travel = lerp(start_travel, end_travel, subsegment_end_frac)
        subsegment_end_interp_frac = lerp(start_interp_frac, end_interp_frac, subsegment_end_frac)
        if subsegment_start_masked_size > 0 or subsegment_end_masked_size > 0:
            draw_connector_default_segment(
                visual_state=visual_state,
                normal_sprite=normal_sprite,
                active_sprite=active_sprite,
                z_normal=z_normal,
                z_active=z_active,
                base_a=base_a,
                start_lane=subsegment_start_lane,
                start_size=subsegment_start_size,
                start_travel=subsegment_start_travel,
                start_interp_frac=subsegment_start_interp_frac,
                end_lane=subsegment_end_lane,
                end_size=subsegment_end_size,
                end_travel=subsegment_end_travel,
                end_interp_frac=subsegment_end_interp_frac,
                has_transform=has_transform,
                head_transform=head_transform,
                tail_transform=tail_transform,
                render_cache=render_cache,
                ease_over_elevation=ease_over_elevation,
                elevation_transform=elevation_transform,
                start_elevation_frac=lerp(start_elevation_frac, end_elevation_frac, subsegment_start_frac),
                end_elevation_frac=lerp(start_elevation_frac, end_elevation_frac, subsegment_end_frac),
            )
        subsegment_start_frac = subsegment_end_frac
        subsegment_start_lane = subsegment_end_lane
        subsegment_start_size = subsegment_end_size
        subsegment_start_masked_size = subsegment_end_masked_size
        subsegment_start_travel = subsegment_end_travel
        subsegment_start_interp_frac = subsegment_end_interp_frac
    render_cache.edge_valid = False


def prepare_connector_band(connector: Connector | WatchConnector):
    head, tail = connector.head, connector.tail
    # On a shared stage, the lane bounds move with the pivot. A monotone
    # ribbon stays within them even after the head passes or an end is clipped.
    connector.band_radius = 0.0
    connector.lane_distance = -1.0
    if (
        connector.shared_stage_transform
        and not connector.identity_stage
        and head.stage_ref.index > 0
        and not connector.ease_over_elevation
        and connector.segment_head.segment_presentation == SegmentPresentation.DEFAULT
        and EaseType.LINEAR <= head.connector_ease <= EaseType.OUT_IN_CIRC
        and head.head_ease_frac == 0
        and tail.tail_ease_frac == 1
        and min(head.size, tail.size) >= 0
    ):
        connector.band_rel_lane = (head.rel_lane + tail.rel_lane) / 2
        # Double the half-width to allow for sprites that extend past the sides.
        connector.band_radius = abs(head.rel_lane - tail.rel_lane) / 2 + 2 * max(
            head.size, tail.size, CONNECTOR_ZERO_SIZE_FALLBACK
        )
        connector.lane_distance = fixed_lane_distance(head, connector.band_rel_lane, connector.band_radius)


def connector_band_off_screen(
    lane: float,
    radius: float,
    start_progress: float,
    end_progress: float,
    stage: StageTransform,
) -> bool:
    """Bound a monotone connector in a lane band on a rigid stage."""
    start_travel = approach(clamp(start_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff))
    end_travel = approach(clamp(end_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff))
    transform = stage.to_screen_transform()
    # For a fixed lane, position is affine in travel even under perspective.
    first = transform.apply(transformed_vec_at(lane, start_travel))
    last = transform.apply(transformed_vec_at(lane, end_travel))
    width = max(abs(tilt_width_factor(start_travel)), abs(tilt_width_factor(end_travel)))
    padding = radius * abs(DynamicLayout.w_scale) * width
    dx, dy = padding, padding
    if DynamicLayout.rotate == 0:
        dx *= abs(transform.a00)
        dy *= abs(transform.a10)
    return (
        max(first.x, last.x) < screen().l - dx - CONNECTOR_SCREEN_MARGIN
        or min(first.x, last.x) > screen().r + dx + CONNECTOR_SCREEN_MARGIN
        or max(first.y, last.y) < screen().b - dy - CONNECTOR_SCREEN_MARGIN
        or min(first.y, last.y) > screen().t + dy + CONNECTOR_SCREEN_MARGIN
    )


def connector_is_off_screen(
    start_travel: float,
    end_travel: float,
    head_transform: StageTransform | None,
    tail_transform: StageTransform | None,
) -> bool:
    if DynamicLayout.rotate != 0:
        return False
    head_y_offset = 0.0
    tail_y_offset = 0.0
    if head_transform is not None:
        if head_transform.sr != 0 or head_transform.projection.elevation != 0:
            return False
        head_y_offset = head_transform.ty
    if tail_transform is not None:
        if tail_transform.sr != 0 or tail_transform.projection.elevation != 0:
            return False
        tail_y_offset = tail_transform.ty
    if head_y_offset != tail_y_offset:
        return False
    start_y = start_travel * DynamicLayout.h_scale + DynamicLayout.t + head_y_offset
    end_y = end_travel * DynamicLayout.h_scale + DynamicLayout.t + tail_y_offset
    return max(start_y, end_y) < screen().b or min(start_y, end_y) > screen().t


def clip_connector_progress_to_screen(
    start: float,
    end: float,
    head_transform: StageTransform | None,
) -> tuple[float, float]:
    """Trim the vertical span when screen y depends only on connector progress."""
    can_clip = DynamicLayout.rotate == 0
    if head_transform is not None and (head_transform.sr != 0 or head_transform.projection.elevation != 0):
        can_clip = False
    if can_clip:
        if head_transform is None or head_transform.ty == 0:
            start = clamp(start, DynamicLayout.connector_start, DynamicLayout.connector_cutoff)
            end = clamp(end, DynamicLayout.connector_start, DynamicLayout.connector_cutoff)
        else:
            start, end = clip_progress_to_screen(start, end, DynamicLayout.t + head_transform.ty)
    return start, end


CURVE_BINS = 16
CURVE_BIN_SAMPLES = 16
CURVE_LEVELS = 5
CURVE_TABLE_SIZE = sum(CURVE_BINS - 2**level + 1 for level in range(CURVE_LEVELS))


def _ease_derivative_bounds() -> Array:
    """Estimate slope and curvature bounds for each ease."""
    values = []
    h = 1e-4
    for ease_index in range(EaseType.OUT_IN_STEP + 1):
        ease_type = cast(EaseType, ease_index)
        curved = is_curved_ease(ease_type) or ease_type == EaseType.LINEAR
        for order in (1, 2):
            runs = []
            for i in range(CURVE_BINS):
                largest = 0.0
                for j in range(CURVE_BIN_SAMPLES + 1):
                    # Avoid jumps and vertical slopes at endpoints.
                    x = clamp((i + j / CURVE_BIN_SAMPLES) / CURVE_BINS, 1e-3, 1 - 1e-3)
                    if ease_type in (EaseType.OUT_IN_EXPO, EaseType.OUT_IN_ELASTIC) and x == 0.5:
                        # Keep midpoint samples on one side of the jump.
                        x = 0.5 - 2 * h if i < CURVE_BINS // 2 else 0.5 + 2 * h
                    before, at, after = (ease(ease_type, x + d) for d in (-h, 0, h)) if curved else (0, 0, 0)
                    derivative = (after - before) / (2 * h) if order == 1 else (after - 2 * at + before) / (h * h)
                    largest = max(largest, abs(derivative))
                runs.append(largest)
            level = [runs]
            while len(level[-1]) > 1:
                previous = level[-1]
                width = 2 ** (len(level) - 1)
                level.append([max(previous[i], previous[i + width]) for i in range(len(previous) - width)])
            values.extend(value for run in level for value in run)
    return Array(*values)


CURVE_DERIVATIVE_BOUNDS = _ease_derivative_bounds()


def ease_derivative_bounds(ease_type: EaseType, start: float, end: float) -> tuple[float, float]:
    """Look up slope and curvature on the same interval of the easing curve."""
    base = ease_type * 2 * CURVE_TABLE_SIZE
    if start == 0.0 and end == 1.0:
        # The final entry in each table covers all bins.
        slope = CURVE_DERIVATIVE_BOUNDS[base + CURVE_TABLE_SIZE - 1]
        curvature = CURVE_DERIVATIVE_BOUNDS[base + 2 * CURVE_TABLE_SIZE - 1]
    else:
        first = cast(int, clamp(floor(start * CURVE_BINS), 0, CURVE_BINS - 1))
        last = cast(int, clamp(ceil(end * CURVE_BINS) - 1, first, CURVE_BINS - 1))
        run = 1
        offset = 0
        while run * 2 <= last - first + 1:
            offset += CURVE_BINS - run + 1
            run *= 2
        left = base + offset + first
        right = base + offset + last - run + 1
        slope = max(CURVE_DERIVATIVE_BOUNDS[left], CURVE_DERIVATIVE_BOUNDS[right])
        curvature = max(
            CURVE_DERIVATIVE_BOUNDS[left + CURVE_TABLE_SIZE], CURVE_DERIVATIVE_BOUNDS[right + CURVE_TABLE_SIZE]
        )
    return slope, curvature


def connector_curve_detail(
    ease_type: EaseType,
    head_eased: float,
    tail_eased: float,
    start_ease_frac: float,
    end_ease_frac: float,
    left_change: float,
    right_change: float,
    start_travel: float,
    end_travel: float,
) -> float:
    """Estimate segments needed to limit visible curve error."""
    start_width = tilt_width_factor(start_travel)
    end_width = tilt_width_factor(end_travel)
    if (
        is_step_ease(ease_type)
        or (left_change == 0 and right_change == 0)
        or abs(tail_eased - head_eased) < 1e-6
        or min(start_width, end_width) <= 0
    ):
        return 0.0
    start = min(start_ease_frac, end_ease_frac)
    end = max(start_ease_frac, end_ease_frac)
    span = end - start
    lane_change = max(abs(left_change), abs(right_change)) / abs(tail_eased - head_eased)
    approach_rate = abs(log(end_width / start_width))
    width = max(start_width, end_width) * DynamicLayout.w_scale
    slope, curvature = ease_derivative_bounds(ease_type, start, end)
    bend = span * curvature + approach_rate * slope
    return sqrt(width * lane_change * span * bend / (8 * CONNECTOR_CURVE_ERROR))


def circular_connector_ease(ease_type: EaseType, frac: float) -> float:
    if ease_type == EaseType.IN_CIRC:
        return ease_in_circ(frac)
    if ease_type == EaseType.OUT_CIRC:
        return ease_out_circ(frac)
    if ease_type == EaseType.IN_OUT_CIRC:
        return ease_in_out_circ(frac)
    return ease_out_in_circ(frac)


class CircularConnectorSpan(Record):
    end: float
    travel: float
    interp: float
    depth: int
    middle_travel: float
    middle_interp: float


def connector_edge_distance_squared(point: Vec2, start: Vec2, end: Vec2) -> float:
    delta = end - start
    offset = point - start
    length_squared = delta.dot(delta)
    frac = clamp(offset.dot(delta) / length_squared, 0, 1) if length_squared > 0 else 0.0
    residual = offset - delta * frac
    return residual.dot(residual)


def circular_connector_fracs(
    result: VarArray[float, Dim[128]],
    ease_type: EaseType,
    start_ease_frac: float,
    end_ease_frac: float,
    start_progress: float,
    end_progress: float,
    head_lane: float,
    head_size: float,
    tail_lane: float,
    tail_size: float,
    head_eased: float,
    tail_eased: float,
    quality: float,
) -> None:
    """Approximate circular curves using their rendered screen edges."""
    result.clear()

    def interp_at(frac: float) -> float:
        return safe_unlerp(
            head_eased, tail_eased, circular_connector_ease(ease_type, lerp(start_ease_frac, end_ease_frac, frac)), frac
        )

    def edges_at(travel: float, interp: float) -> tuple[Vec2, Vec2]:
        lane = lerp(head_lane, tail_lane, interp)
        size = lerp(head_size, tail_size, interp)
        if size <= 0:
            size = CONNECTOR_ZERO_SIZE_FALLBACK
        width = tilt_width_factor(travel) * DynamicLayout.w_scale
        y = travel * DynamicLayout.h_scale
        return Vec2((lane - size) * width, y), Vec2((lane + size) * width, y)

    # Depth-first traversal through depth 16 needs at most 17 pending spans.
    pending = +Array[CircularConnectorSpan, Dim[17]]
    first = 0.0
    first_travel = approach(start_progress)
    first_left, first_right = edges_at(first_travel, interp_at(0.0))
    last_travel = approach(end_progress)
    middle_travel = approach(lerp(start_progress, end_progress, 0.5))
    pending.set_unchecked(
        0,
        CircularConnectorSpan(
            1.0,
            last_travel,
            interp_at(1.0),
            0,
            middle_travel,
            interp_at(0.5),
        ),
    )
    pending_count = 1
    tolerance = CONNECTOR_CURVE_ERROR / (2 * quality * quality)
    while pending_count > 0:
        pending_count -= 1
        # Copy before the child writes reuse this slot.
        span = +pending.get_unchecked(pending_count)
        last, last_travel, depth = span.end, span.travel, span.depth
        middle_travel, middle_interp = span.middle_travel, span.middle_interp
        last_left, last_right = edges_at(last_travel, span.interp)
        middle_left, middle_right = edges_at(middle_travel, middle_interp)
        error_squared = max(
            connector_edge_distance_squared(middle_left, first_left, last_left),
            connector_edge_distance_squared(middle_right, first_right, last_right),
        )
        left_middle_travel = 0.0
        left_middle_interp = 0.0
        right_middle_travel = 0.0
        right_middle_interp = 0.0
        for sample in Array(0.25, 0.75):
            frac = lerp(first, last, sample)
            travel = approach(lerp(start_progress, end_progress, frac))
            interp = interp_at(frac)
            left, right = edges_at(travel, interp)
            error_squared = max(
                error_squared,
                connector_edge_distance_squared(left, first_left, last_left),
                connector_edge_distance_squared(right, first_right, last_right),
            )
            if sample == 0.25:
                left_middle_travel = travel
                left_middle_interp = interp
            else:
                right_middle_travel = travel
                right_middle_interp = interp
        if error_squared <= tolerance * tolerance or depth >= 16:
            result.append(last)
            # Reuse this endpoint as the next span's start.
            first = last
            first_left @= last_left
            first_right @= last_right
        else:
            if len(result) + pending_count + 2 > 128:
                result.clear()
                return
            middle = (first + last) / 2
            # Parent quarter samples become the children's midpoints.
            pending.set_unchecked(
                pending_count,
                CircularConnectorSpan(
                    last, last_travel, span.interp, depth + 1, right_middle_travel, right_middle_interp
                ),
            )
            pending.set_unchecked(
                pending_count + 1,
                CircularConnectorSpan(
                    middle, middle_travel, middle_interp, depth + 1, left_middle_travel, left_middle_interp
                ),
            )
            pending_count += 2


def _connector_ease_turns() -> tuple[Array, Array]:
    # Derivative zeros of the SDK Back/Elastic curves, with compound joins.
    def elastic_roots(rate: float, frequency: float, phase: float, lower: float, upper: float) -> list[float]:
        angle = atan2(-frequency, rate)
        return [
            (angle + index * pi - phase) / frequency
            for index in range(-30, 31)
            if lower < (angle + index * pi - phase) / frequency < upper
        ]

    rate = 10 * log(2)
    c4, c5 = 2 * pi / 3, 2 * pi / 4.5
    back = 2 * 1.70158 / (3 * 2.70158)
    back_in_out = 2 * (1.70158 * 1.525) / (3 * (1.70158 * 1.525 + 1))
    rows = (
        [back],
        [1 - back],
        [back_in_out / 2, 0.5, 1 - back_in_out / 2],
        [(1 - back) / 2, 0.5, (1 + back) / 2],
        # Zero crossings expose the small lobes beside pinned endpoints.
        [0.025, *elastic_roots(rate, 10 * c4, -10.75 * c4, 0, 1)],
        [*elastic_roots(-rate, 10 * c4, -0.75 * c4, 0, 1), 0.975],
        [
            *elastic_roots(2 * rate, 20 * c5, -11.125 * c5, 0, 0.5),
            0.5,
            *elastic_roots(-2 * rate, 20 * c5, -11.125 * c5, 0.5, 1),
        ],
        [
            *elastic_roots(-2 * rate, 20 * c4, -0.75 * c4, 0, 0.5),
            0.5,
            *elastic_roots(2 * rate, 20 * c4, -20.75 * c4, 0.5, 1),
        ],
    )
    values: list[float] = []
    offsets = [0]
    for row in rows:
        values.extend(unpack("f", pack("f", value))[0] for value in row)
        offsets.append(len(values))
    return Array(*values), Array(*offsets)


CONNECTOR_EASE_TURNS, CONNECTOR_EASE_TURN_OFFSETS = _connector_ease_turns()


class ElevationConnectorSample(Record):
    left: Vec2
    right: Vec2
    raw_left: Vec2
    raw_right: Vec2
    rotation: float


class ElevationConnectorSpan(Record):
    end: float
    sample: ElevationConnectorSample
    middle: ElevationConnectorSample
    depth: int


def elevation_connector_edge_error(first: Vec2, last: Vec2, quarter: Vec2, middle: Vec2, three_quarters: Vec2) -> float:
    dx, dy = last.x - first.x, last.y - first.y
    length_squared = dx * dx + dy * dy
    previous = 0.0
    error_squared = 0.0
    for point in Array(quarter, middle, three_quarters):
        px, py = point.x - first.x, point.y - first.y
        projection = (px * dx + py * dy) / length_squared if length_squared > 0 else 0.0
        if projection < previous - 1e-12 or projection > 1 + 1e-12:
            return inf
        previous = projection
        frac = clamp(projection, 0, 1)
        error_squared = max(error_squared, (px - dx * frac) ** 2 + (py - dy * frac) ** 2)
    return error_squared


def elevation_connector_fracs(
    result: VarArray[float, Dim[128]],
    ease_type: EaseType,
    head_eased: float,
    tail_eased: float,
    start_ease_frac: float,
    end_ease_frac: float,
    start_visual_progress: float,
    end_visual_progress: float,
    head_lane: float,
    head_size: float,
    tail_lane: float,
    tail_size: float,
    elevation_start_frac: float,
    elevation_end_frac: float,
    start_frac: float,
    end_frac: float,
    elevation_transform: ElevationTransformPreparation,
    use_fixed_transform: bool,
    fixed_transform: StageScreenTransform,
    quality: float,
    constant_interp_frac: float,
    minimum_detail: float = 0.0,
    head_mask: VisualMask | None = None,
    tail_mask: VisualMask | None = None,
) -> None:
    """Sample projected connector edges, including stage transforms."""
    result.clear()
    if quality <= 0:
        result.append(1.0)
        return

    mask_enabled = False
    if head_mask is not None and tail_mask is not None:
        mask_enabled = head_mask.enabled and tail_mask.enabled
    constant_progress = start_visual_progress == end_visual_progress
    fixed_width = 0.0
    fixed_y = 0.0
    if constant_progress:
        travel = approach(start_visual_progress)
        fixed_width = tilt_width_factor(travel) * DynamicLayout.w_scale
        fixed_y = travel * DynamicLayout.h_scale + DynamicLayout.t

    def edges_at(frac: float) -> ElevationConnectorSample:
        global_frac = lerp(start_frac, end_frac, frac)
        interp_frac = constant_interp_frac
        if interp_frac < 0:
            interp_frac = get_connector_interp_frac_from_eased_endpoints(
                ease_type, head_eased, tail_eased, lerp(start_ease_frac, end_ease_frac, frac), global_frac
            )
        lane = lerp(head_lane, tail_lane, interp_frac)
        size = lerp(head_size, tail_size, interp_frac)
        if size <= 0:
            size = CONNECTOR_ZERO_SIZE_FALLBACK
        width = fixed_width
        y = fixed_y
        if not constant_progress:
            travel = approach(lerp(start_visual_progress, end_visual_progress, frac))
            width = tilt_width_factor(travel) * DynamicLayout.w_scale
            y = travel * DynamicLayout.h_scale + DynamicLayout.t
        transform = alloc(StageScreenTransform)
        if use_fixed_transform:
            transform @= fixed_transform
            # Only differences in rotation affect subdivision.
            rotation = 0.0
        else:
            stage = elevation_transform.at(interp_frac, lerp(elevation_start_frac, elevation_end_frac, global_frac))
            transform @= stage.to_screen_transform()
            rotation = stage.sr
        raw_left = transform.apply(rotate_with_camera(Vec2((lane - size) * width + DynamicLayout.x_translate, y)))
        raw_right = transform.apply(rotate_with_camera(Vec2((lane + size) * width + DynamicLayout.x_translate, y)))
        left = alloc(Vec2)
        right = alloc(Vec2)
        if head_mask is not None and tail_mask is not None and mask_enabled:
            mask_left = lerp(head_mask.left, tail_mask.left, interp_frac)
            mask_right = lerp(head_mask.right, tail_mask.right, interp_frac)
            left_lane = clamp(lane - size, mask_left, mask_right)
            right_lane = clamp(lane + size, mask_left, mask_right)
            left @= transform.apply(rotate_with_camera(Vec2(left_lane * width + DynamicLayout.x_translate, y)))
            right @= transform.apply(rotate_with_camera(Vec2(right_lane * width + DynamicLayout.x_translate, y)))
        else:
            left @= raw_left
            right @= raw_right
        return ElevationConnectorSample(left, right, raw_left, raw_right, rotation)

    turn_first = 0
    turn_end = 0
    if (
        EaseType.IN_BACK <= ease_type <= EaseType.OUT_IN_ELASTIC
        and constant_interp_frac < 0
        and abs(tail_eased - head_eased) >= 1e-6
        and start_ease_frac != end_ease_frac
    ):
        index = ease_type - EaseType.IN_BACK
        turn_first = cast(int, CONNECTOR_EASE_TURN_OFFSETS.get_unchecked(index))
        turn_end = cast(int, CONNECTOR_EASE_TURN_OFFSETS.get_unchecked(index + 1))
        lower = min(start_ease_frac, end_ease_frac)
        upper = max(start_ease_frac, end_ease_frac)
        while turn_first < turn_end and CONNECTOR_EASE_TURNS.get_unchecked(turn_first) <= lower:
            turn_first += 1
        while turn_first < turn_end and CONNECTOR_EASE_TURNS.get_unchecked(turn_end - 1) >= upper:
            turn_end -= 1
    turn_index = turn_first
    turn_step = 1
    if end_ease_frac < start_ease_frac:
        turn_index = turn_end - 1
        turn_step = -1
    remaining_turns = turn_end - turn_first
    pending = alloc(Array[ElevationConnectorSpan, Dim[17]])
    first = 0.0
    first_sample = edges_at(first)
    tolerance = CONNECTOR_CURVE_ERROR / (2 * quality * quality)
    while remaining_turns >= 0:
        last = 1.0
        if remaining_turns > 0:
            last = (CONNECTOR_EASE_TURNS.get_unchecked(turn_index) - start_ease_frac) / (
                end_ease_frac - start_ease_frac
            )
            turn_index += turn_step
        pending.set_unchecked(0, ElevationConnectorSpan(last, edges_at(last), edges_at((first + last) / 2), 0))
        pending_count = 1
        while pending_count > 0:
            pending_count -= 1
            # Copy before the child writes reuse this slot.
            span = +pending.get_unchecked(pending_count)
            last, depth = span.end, span.depth
            final, middle = span.sample, span.middle
            left_middle = edges_at(lerp(first, last, 0.25))
            right_middle = edges_at(lerp(first, last, 0.75))
            error_squared = max(
                elevation_connector_edge_error(
                    first_sample.left, final.left, left_middle.left, middle.left, right_middle.left
                ),
                elevation_connector_edge_error(
                    first_sample.right, final.right, left_middle.right, middle.right, right_middle.right
                ),
            )
            if mask_enabled:
                # Raw edges detect curves entering the mask between samples.
                error_squared = max(
                    error_squared,
                    elevation_connector_edge_error(
                        first_sample.raw_left,
                        final.raw_left,
                        left_middle.raw_left,
                        middle.raw_left,
                        right_middle.raw_left,
                    ),
                    elevation_connector_edge_error(
                        first_sample.raw_right,
                        final.raw_right,
                        left_middle.raw_right,
                        middle.raw_right,
                        right_middle.raw_right,
                    ),
                )
            min_rotation = min(
                first_sample.rotation, final.rotation, left_middle.rotation, middle.rotation, right_middle.rotation
            )
            max_rotation = max(
                first_sample.rotation, final.rotation, left_middle.rotation, middle.rotation, right_middle.rotation
            )
            if (
                error_squared <= tolerance * tolerance
                # Unwrapped angles prevent full turns from aliasing all samples.
                and max_rotation - min_rotation <= pi / 4
                and (last - first) * minimum_detail <= 1
            ) or depth >= 16:
                result.append(last)
                first = last
                first_sample @= final
            elif len(result) + pending_count + remaining_turns + 2 > 128:
                # Fall back to uniform sampling across the full curve.
                result.clear()
                for index in range(128):
                    result.append((index + 1) / 128)
                return
            else:
                # Parent quarter samples become the children's midpoints.
                pending.set_unchecked(pending_count, ElevationConnectorSpan(last, final, right_middle, depth + 1))
                pending.set_unchecked(
                    pending_count + 1, ElevationConnectorSpan((first + last) / 2, middle, left_middle, depth + 1)
                )
                pending_count += 2
        remaining_turns -= 1


def visible_gradient_range(layout: Quad, count: int) -> tuple[int, int]:
    """Return the first and last edge indices without changing the gradient's sample spacing."""
    first = 0
    last = count
    # For short gradients clipping costs more than drawing the extra strips.
    if count > 8:
        start = (layout.bl.x + layout.br.x) / 2
        end = (layout.tl.x + layout.tr.x) / 2
        # Double the half-width for sprite overhang, as in connector_band_off_screen.
        padding = max(abs(layout.bl.x - layout.br.x), abs(layout.tl.x - layout.tr.x)) + CONNECTOR_SCREEN_MARGIN
        lo, hi = screen().l - padding, screen().r + padding
        if start != end and (min(start, end) < lo or max(start, end) > hi):
            a = safe_unlerp_clamped(start, end, lo)
            b = safe_unlerp_clamped(start, end, hi)
            first = floor(min(a, b) * count)
            last = ceil(max(a, b) * count)
    return first, last


def draw_straight_connector(
    layout: Quad,
    visual_state: ConnectorVisualState,
    normal_sprite: Sprite,
    active_sprite: Sprite,
    z_normal: ZIndexes,
    z_active: ZIndexes,
    start_alpha: float,
    end_alpha: float,
    opacity: float,
    count: int,
    *,
    start_tip: bool = False,
    end_tip: bool = False,
):
    """Draw a gradient by subdividing two straight screen-space edges."""
    if layout.bl == layout.tl and layout.br == layout.tr:
        return
    # Keep the zero-width fallback on the tip alone. Interpolate from its center.
    bl, br, tl, tr = +layout.bl, +layout.br, +layout.tl, +layout.tr
    if start_tip:
        bl @= (bl + br) / 2
        br @= bl
    if end_tip:
        tl @= (tl + tr) / 2
        tr @= tl
    step = 1 / count
    left = +layout.bl
    right = +layout.br
    alpha = start_alpha
    first, last = visible_gradient_range(layout, count)
    if first > 0:
        frac = first * step
        left @= lerp_point(bl, tl, frac)
        right @= lerp_point(br, tr, frac)
        alpha = lerp(start_alpha, end_alpha, frac)
    i = first
    while i < last:
        i += 1
        frac = i * step
        # Share the interior edges exactly and end on the projected tail.
        next_left = +layout.tl
        next_right = +layout.tr
        if i < count:
            next_left @= lerp_point(bl, tl, frac)
            next_right @= lerp_point(br, tr, frac)
        next_alpha = lerp(start_alpha, end_alpha, frac)
        a = clamp((alpha + next_alpha) / 2 * opacity, 0, 1)
        if a > 0:
            quad = Quad(bl=left, br=right, tl=next_left, tr=next_right)
            draw_connector_quad(quad, visual_state, normal_sprite, active_sprite, z_normal, z_active, a)
        left @= next_left
        right @= next_right
        alpha = next_alpha


def draw_connector_default(
    render_info: ConnectorRenderInfo,
    visual_state: ConnectorVisualState,
    ease_type: EaseType,
    z_normal: ZIndexes,
    z_active: ZIndexes,
    head_lane: float,
    head_size: float,
    head_visual_progress: float,
    head_target_time: float,
    head_ease_frac: float,
    head_alpha: float,
    tail_lane: float,
    tail_size: float,
    tail_visual_progress: float,
    tail_target_time: float,
    tail_ease_frac: float,
    tail_alpha: float,
    head_transform: StageTransform | None = None,
    tail_transform: StageTransform | None = None,
    head_mask: VisualMask | None = None,
    tail_mask: VisualMask | None = None,
    shared_transform: bool = False,
    constant_interp_frac: float = -1.0,
    ease_over_elevation: bool = False,
    prepare_elevation: PrepareElevation | None = None,
    straight_elevation: bool = False,
    elevation_start_frac: float = 0.0,
    elevation_end_frac: float = 1.0,
):
    normal_sprite = render_info.normal_sprite
    active_sprite = render_info.active_sprite
    start_visual_progress = clamp(head_visual_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff)
    end_visual_progress = clamp(tail_visual_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff)
    # On same-beat spans, equal endpoint projections can hide a change in elevation.
    elevation_dynamic = ease_over_elevation and not shared_transform
    transforms_equal = not elevation_dynamic and (shared_transform or head_transform == tail_transform)
    if transforms_equal:
        start_visual_progress, end_visual_progress = clip_connector_progress_to_screen(
            start_visual_progress, end_visual_progress, head_transform
        )
    if start_visual_progress == end_visual_progress and (
        transforms_equal or head_visual_progress != tail_visual_progress
    ):
        return
    start_frac = safe_unlerp_clamped(head_visual_progress, tail_visual_progress, start_visual_progress, 0.0)
    end_frac = safe_unlerp_clamped(head_visual_progress, tail_visual_progress, end_visual_progress, 1.0)
    # Steps use a constant fraction. On a full curve, easing already gives the normalized position.
    full_ease = constant_interp_frac < 0 and head_ease_frac == 0 and tail_ease_frac == 1
    if full_ease:
        start_ease_frac, end_ease_frac = start_frac, end_frac
        head_eased, tail_eased = 0.0, 1.0
        start_interp_frac = ease(ease_type, start_frac)
        end_interp_frac = ease(ease_type, end_frac)
    else:
        start_ease_frac = lerp(head_ease_frac, tail_ease_frac, start_frac)
        end_ease_frac = lerp(head_ease_frac, tail_ease_frac, end_frac)
        head_eased = connector_endpoint_ease(ease_type, head_ease_frac)
        tail_eased = connector_endpoint_ease(ease_type, tail_ease_frac)
        start_interp_frac = constant_interp_frac
        end_interp_frac = constant_interp_frac
        if constant_interp_frac < 0:
            start_interp_frac = get_connector_interp_frac_from_eased_endpoints(
                ease_type, head_eased, tail_eased, start_ease_frac, start_frac
            )
            end_interp_frac = get_connector_interp_frac_from_eased_endpoints(
                ease_type, head_eased, tail_eased, end_ease_frac, end_frac
            )
    start_travel = approach(start_visual_progress)
    end_travel = approach(end_visual_progress)
    start_lane = lerp(head_lane, tail_lane, start_interp_frac)
    end_lane = lerp(head_lane, tail_lane, end_interp_frac)
    start_size = lerp(head_size, tail_size, start_interp_frac)
    end_size = lerp(head_size, tail_size, end_interp_frac)
    if head_size <= 0 and tail_size <= 0:
        return
    start_alpha = lerp(head_alpha, tail_alpha, start_frac)
    end_alpha = lerp(head_alpha, tail_alpha, end_frac)
    alpha_option = render_info.alpha
    if alpha_option <= 0 or max(start_alpha, end_alpha) <= 0:
        return
    if not elevation_dynamic and connector_is_off_screen(
        start_travel,
        end_travel,
        head_transform,
        tail_transform,
    ):
        return
    mask_enabled = False
    same_mask_stage = False
    if head_mask is not None and tail_mask is not None:
        mask_enabled = head_mask.enabled and tail_mask.enabled
        same_mask_stage = mask_enabled and head_mask.stage_index > 0 and head_mask.stage_index == tail_mask.stage_index
    if same_mask_stage and ease_overshoot(ease_type) == 0:
        assert head_mask is not None
        # Edges stay between their endpoints when the easing does not overshoot.
        mask_status = connector_mask_status(start_lane, start_size, end_lane, end_size, head_mask.left, head_mask.right)
        if mask_status == ConnectorMaskStatus.OUTSIDE:
            return
        if mask_status == ConnectorMaskStatus.INSIDE:
            mask_enabled = False

    has_transform = elevation_dynamic or (
        head_transform is not None
        and tail_transform is not None
        and not (
            stage_transform_is_identity(head_transform)
            and (transforms_equal or stage_transform_is_identity(tail_transform))
        )
    )
    constant_transform = has_transform and transforms_equal
    heterogeneous_endpoints = (has_transform and not constant_transform) or (mask_enabled and not same_mask_stage)
    use_fixed_transform = transforms_equal and not mask_enabled
    fixed_transform = +StageScreenTransform
    if has_transform and use_fixed_transform:
        assert head_transform is not None
        fixed_transform @= head_transform.to_screen_transform()
    geometry_detail = 20.0
    alpha_range = abs(end_alpha - start_alpha) * alpha_option
    if min(start_alpha, end_alpha) * alpha_option >= 1:
        alpha_range = 0.0
    quality = render_info.quality
    sample_fracs = alloc(VarArray[float, Dim[128]])
    sample_fracs.clear()
    minimum_detail = 0.0
    if ease_over_elevation and quality > 0:
        minimum_detail = alpha_range * quality / (2 * CONNECTOR_ALPHA_ERROR)
        if (
            ease_type == EaseType.LINEAR
            and start_visual_progress == end_visual_progress
            and not mask_enabled
            and start_size > 0
            and end_size > 0
            and straight_elevation
            and head_transform is not None
            and tail_transform is not None
            and head_transform.sr == tail_transform.sr
        ):
            # At fixed travel and rotation, interpolate both edges in screen space.
            layout = layout_elevation_connector(
                start_lane,
                start_size,
                end_lane,
                end_size,
                start_travel,
                head_transform.to_screen_transform(),
                tail_transform.to_screen_transform(),
            )
            segment_z_normal = +z_normal
            segment_z_active = +z_active
            segment_z_normal.z2 += head_transform.projection.elevation
            segment_z_active.z2 += head_transform.projection.elevation
            # Match the adaptive sampler's bisections and its limit.
            count = 1
            while count < minimum_detail and count < 128:
                count *= 2
            draw_straight_connector(
                layout,
                visual_state,
                normal_sprite,
                active_sprite,
                segment_z_normal,
                segment_z_active,
                start_alpha,
                end_alpha,
                alpha_option * get_alpha(head_target_time),
                count,
            )
            return
    # Step eases can split a connector into two spans that share this preparation.
    elevation_transform = prepare_elevation() if prepare_elevation is not None else None
    if ease_over_elevation and quality > 0:
        assert elevation_transform is not None
        if not has_transform:
            fixed_transform @= IDENTITY_STAGE_SCREEN_TRANSFORM
        elevation_connector_fracs(
            sample_fracs,
            ease_type,
            head_eased,
            tail_eased,
            start_ease_frac,
            end_ease_frac,
            start_visual_progress,
            end_visual_progress,
            head_lane,
            head_size,
            tail_lane,
            tail_size,
            elevation_start_frac,
            elevation_end_frac,
            start_frac,
            end_frac,
            elevation_transform,
            use_fixed_transform,
            fixed_transform,
            quality,
            constant_interp_frac,
            minimum_detail,
            head_mask,
            tail_mask,
        )
    elif (
        EaseType.IN_CIRC <= ease_type <= EaseType.OUT_IN_CIRC
        and quality > 0
        and constant_interp_frac < 0
        and not has_transform
        and not mask_enabled
        and abs(tail_eased - head_eased) >= 1e-6
        and (
            head_alpha == tail_alpha
            or min(start_alpha, end_alpha) * alpha_option >= 1
            or abs(end_alpha - start_alpha) * alpha_option * quality <= 2 * CONNECTOR_ALPHA_ERROR
        )
    ):
        circular_connector_fracs(
            sample_fracs,
            ease_type,
            start_ease_frac,
            end_ease_frac,
            start_visual_progress,
            end_visual_progress,
            head_lane,
            head_size,
            tail_lane,
            tail_size,
            head_eased,
            tail_eased,
            quality,
        )
    # On a flat stage the approach is linear and the lane width stays constant.
    straight_on_flat = current_stage_tilt() == 0 and (
        (ease_type == EaseType.LINEAR and full_ease) or (head_lane == tail_lane and head_size == tail_size)
    )
    if len(sample_fracs) > 0:
        geometry_detail = len(sample_fracs) / quality
    elif not heterogeneous_endpoints and straight_on_flat:
        geometry_detail = 0.0
    elif not heterogeneous_endpoints:
        geometry_detail = connector_curve_detail(
            ease_type,
            head_eased,
            tail_eased,
            start_ease_frac,
            end_ease_frac,
            tail_lane - tail_size - (head_lane - head_size),
            tail_lane + tail_size - (head_lane + head_size),
            start_travel,
            end_travel,
        )

    if (
        geometry_detail * quality <= 1
        and alpha_range == 0
        and (not has_transform or constant_transform)
        and not mask_enabled
    ):
        if start_size <= 0 and end_size <= 0:
            return
        layout = layout_slide_connector_segment(
            start_lane,
            start_size if start_size > 0 else CONNECTOR_ZERO_SIZE_FALLBACK,
            start_travel,
            end_lane,
            end_size if end_size > 0 else CONNECTOR_ZERO_SIZE_FALLBACK,
            end_travel,
        )
        midpoint_time = (
            lerp(head_target_time, tail_target_time, start_frac) + lerp(head_target_time, tail_target_time, end_frac)
        ) / 2
        base_a = clamp(get_alpha(midpoint_time) * (start_alpha + end_alpha) / 2 * alpha_option, 0, 1)
        if base_a > 0:
            if has_transform:
                layout @= fixed_transform.transform_quad(layout)
                segment_z_normal = +z_normal
                segment_z_active = +z_active
                segment_z_normal.z2 += fixed_transform.elevation
                segment_z_active.z2 += fixed_transform.elevation
                draw_connector_quad(
                    layout, visual_state, normal_sprite, active_sprite, segment_z_normal, segment_z_active, base_a
                )
            else:
                draw_connector_quad(layout, visual_state, normal_sprite, active_sprite, z_normal, z_active, base_a)
        return

    # Adaptive sampling already chose the edges. Only uniform sampling needs a length estimate.
    path_length = inf
    segment_count = len(sample_fracs)
    if segment_count == 0:
        vertical_span = abs((end_travel - start_travel) * DynamicLayout.h_scale)
        alpha_detail = alpha_range / (2 * CONNECTOR_ALPHA_ERROR)
        minimum_span = max(
            ceil(geometry_detail * quality) * CONNECTOR_MIN_SEGMENT_LENGTH,
            ceil(alpha_detail * quality) * CONNECTOR_ALPHA_SEGMENT_LENGTH,
        )
        if not heterogeneous_endpoints and (has_transform or vertical_span * quality < minimum_span):
            path_length = fixed_connector_span_length(
                start_lane,
                start_size,
                start_travel,
                end_lane,
                end_size,
                end_travel,
                head_transform,
                has_transform,
            )
        segment_count = connector_segment_count(geometry_detail, alpha_range, quality, path_length)

    def sample(segment_frac: float, target_frac: float, interp_frac: float):
        lane = lerp(head_lane, tail_lane, interp_frac)
        size = lerp(head_size, tail_size, interp_frac)
        travel = approach(lerp(start_visual_progress, end_visual_progress, segment_frac))
        alpha = lerp(head_alpha, tail_alpha, target_frac)
        target_time = lerp(head_target_time, tail_target_time, target_frac)
        return lane, size, travel, alpha, target_time

    def opacity(alpha: float, next_alpha: float, target_time: float, next_target_time: float) -> float:
        a = get_alpha((target_time + next_target_time) / 2) * alpha_option
        return clamp((alpha + next_alpha) / 2 * a, 0, 1)

    last_travel = start_travel
    last_lane = start_lane
    last_size = start_size
    last_alpha = start_alpha
    last_target_time = lerp(head_target_time, tail_target_time, start_frac)
    last_interp_frac = start_interp_frac
    last_elevation_frac = lerp(elevation_start_frac, elevation_end_frac, start_frac)
    render_cache = +ConnectorRenderCache
    fixed_z_normal = +z_normal
    fixed_z_active = +z_active
    if has_transform:
        assert head_transform is not None
        assert tail_transform is not None
        if use_fixed_transform:
            render_cache.transform @= fixed_transform
            fixed_z_normal.z2 += render_cache.transform.elevation
            fixed_z_active.z2 += render_cache.transform.elevation
        else:
            render_cache.prepare_transform(head_transform, tail_transform, constant_transform)
    if use_fixed_transform:
        # Advance both edges once per sample, even across gaps in the alpha gradient.
        render_cache.project_fixed_edge(start_lane, start_size, start_travel, has_transform)

        if (
            segment_count > 1
            and straight_on_flat
            and len(sample_fracs) == 0
            and start_travel >= end_travel
            and min(start_size, end_size) >= 0
        ):
            left, right = +render_cache.left, +render_cache.right
            render_cache.project_fixed_edge(end_lane, end_size, end_travel, has_transform)
            draw_straight_connector(
                Quad(bl=left, br=right, tl=render_cache.left, tr=render_cache.right),
                visual_state,
                normal_sprite,
                active_sprite,
                fixed_z_normal,
                fixed_z_active,
                start_alpha,
                end_alpha,
                alpha_option * get_alpha(head_target_time),
                segment_count,
                start_tip=start_size == 0,
                end_tip=end_size == 0,
            )
            return

        # One uniform span needs no mask or subdivision checks between samples.
        # Easing can overshoot in lane and width, but travel still decreases toward the tail.
        if (
            full_ease
            and start_travel >= end_travel
            and geometry_detail * quality <= CONNECTOR_CURVE_PIECE_THRESHOLD
            and len(sample_fracs) == 0
        ):
            i = 0
            step = 1 / segment_count
            while i < segment_count:
                i += 1
                frac = i * step
                next_frac = lerp(start_frac, end_frac, frac)
                interp_frac = ease(ease_type, next_frac)
                lane, size, travel, next_alpha, next_target_time = sample(frac, next_frac, interp_frac)
                left, right = +render_cache.left, +render_cache.right
                render_cache.project_fixed_edge(lane, size, travel, has_transform)
                a = opacity(last_alpha, next_alpha, last_target_time, next_target_time)
                if a > 0 and (last_size > 0 or size > 0):
                    quad = Quad(bl=left, br=right, tl=render_cache.left, tr=render_cache.right)
                    draw_connector_quad(
                        quad, visual_state, normal_sprite, active_sprite, fixed_z_normal, fixed_z_active, a
                    )
                last_size = size
                last_target_time = next_target_time
                last_alpha = next_alpha
            return

    # Use fewer segments where the curve bends less.
    piece_counts = VarArray[int, Dim[CONNECTOR_CURVE_PIECES]].new()
    geometry_count = ceil(geometry_detail * quality)
    if (
        not heterogeneous_endpoints
        and len(sample_fracs) == 0
        and geometry_count > CONNECTOR_CURVE_PIECE_THRESHOLD
        and geometry_count >= segment_count
    ):
        alpha_count = ceil(connector_segment_count(0.0, alpha_range, quality, path_length) / CONNECTOR_CURVE_PIECES)
        piece_start_travel = start_travel
        total = 0
        for piece in range(CONNECTOR_CURVE_PIECES):
            piece_end_travel = approach(
                lerp(start_visual_progress, end_visual_progress, (piece + 1) / CONNECTOR_CURVE_PIECES)
            )
            detail = connector_curve_detail(
                ease_type,
                head_eased,
                tail_eased,
                lerp(start_ease_frac, end_ease_frac, piece / CONNECTOR_CURVE_PIECES),
                lerp(start_ease_frac, end_ease_frac, (piece + 1) / CONNECTOR_CURVE_PIECES),
                tail_lane - tail_size - (head_lane - head_size),
                tail_lane + tail_size - (head_lane + head_size),
                piece_start_travel,
                piece_end_travel,
            )
            piece_counts.append(max(1, ceil(detail * quality), alpha_count))
            total += piece_counts[piece]
            piece_start_travel = piece_end_travel
        if total < segment_count:
            segment_count = total
        else:
            piece_counts.clear()
    if len(piece_counts) == 0:
        piece_counts.append(segment_count)
    cache_edges = segment_count > 1
    piece_size = 1 / len(piece_counts)
    for piece in range(len(piece_counts)):
        piece_start = piece * piece_size
        segment_size = piece_size / piece_counts[piece]
        for piece_segment in range(1, piece_counts[piece] + 1):
            segment_frac = piece_start + piece_segment * segment_size
            if len(sample_fracs) > 0:
                segment_frac = sample_fracs[piece_segment - 1]
            next_frac = lerp(start_frac, end_frac, segment_frac)
            next_elevation_frac = lerp(elevation_start_frac, elevation_end_frac, next_frac)
            next_interp_frac = constant_interp_frac
            if full_ease:
                next_interp_frac = ease(ease_type, next_frac)
            elif constant_interp_frac < 0:
                next_ease_frac = lerp(start_ease_frac, end_ease_frac, segment_frac)
                next_interp_frac = get_connector_interp_frac_from_eased_endpoints(
                    ease_type, head_eased, tail_eased, next_ease_frac, next_frac
                )
            next_lane, next_size, next_travel, next_alpha, next_target_time = sample(
                segment_frac, next_frac, next_interp_frac
            )
            base_a = opacity(last_alpha, next_alpha, last_target_time, next_target_time)

            segment_mask_enabled = mask_enabled
            segment_visible = base_a > 0
            if segment_visible and mask_enabled and same_mask_stage:
                assert head_mask is not None
                mask_status = connector_mask_status(
                    last_lane, last_size, next_lane, next_size, head_mask.left, head_mask.right
                )
                segment_visible = mask_status != ConnectorMaskStatus.OUTSIDE
                segment_mask_enabled = mask_status == ConnectorMaskStatus.NEEDS_CLIPPING
            if use_fixed_transform:
                left = +render_cache.left
                right = +render_cache.right
                render_cache.project_fixed_edge(next_lane, next_size, next_travel, has_transform)
                if segment_visible and (last_size > 0 or next_size > 0):
                    quad = +Quad
                    render_cache.set_segment_quad(quad, left, right, last_travel, next_travel)
                    draw_connector_quad(
                        quad, visual_state, normal_sprite, active_sprite, fixed_z_normal, fixed_z_active, base_a
                    )
            elif not segment_visible:
                render_cache.edge_valid = False
            elif segment_mask_enabled:
                assert head_mask is not None
                assert tail_mask is not None
                draw_connector_masked_segment(
                    visual_state=visual_state,
                    normal_sprite=normal_sprite,
                    active_sprite=active_sprite,
                    z_normal=z_normal,
                    z_active=z_active,
                    base_a=base_a,
                    start_lane=last_lane,
                    start_size=last_size,
                    start_travel=last_travel,
                    start_interp_frac=last_interp_frac,
                    end_lane=next_lane,
                    end_size=next_size,
                    end_travel=next_travel,
                    end_interp_frac=next_interp_frac,
                    has_transform=has_transform,
                    head_transform=head_transform,
                    tail_transform=tail_transform,
                    render_cache=render_cache,
                    head_mask=head_mask,
                    tail_mask=tail_mask,
                    same_mask_stage=same_mask_stage,
                    ease_over_elevation=ease_over_elevation,
                    elevation_transform=elevation_transform,
                    start_elevation_frac=last_elevation_frac,
                    end_elevation_frac=next_elevation_frac,
                )
            elif last_size > 0 or next_size > 0:
                # Give zero-width endpoints a small drawable width.
                draw_connector_default_segment(
                    visual_state=visual_state,
                    normal_sprite=normal_sprite,
                    active_sprite=active_sprite,
                    z_normal=z_normal,
                    z_active=z_active,
                    base_a=base_a,
                    start_lane=last_lane,
                    start_size=last_size if last_size > 0 else CONNECTOR_ZERO_SIZE_FALLBACK,
                    start_travel=last_travel,
                    start_interp_frac=last_interp_frac,
                    end_lane=next_lane,
                    end_size=next_size if next_size > 0 else CONNECTOR_ZERO_SIZE_FALLBACK,
                    end_travel=next_travel,
                    end_interp_frac=next_interp_frac,
                    has_transform=has_transform,
                    head_transform=head_transform,
                    tail_transform=tail_transform,
                    render_cache=render_cache,
                    cache_edges=cache_edges,
                    ease_over_elevation=ease_over_elevation,
                    elevation_transform=elevation_transform,
                    start_elevation_frac=last_elevation_frac,
                    end_elevation_frac=next_elevation_frac,
                )

            else:
                render_cache.edge_valid = False

            last_travel = next_travel
            last_lane = next_lane
            last_size = next_size
            last_alpha = next_alpha
            last_target_time = next_target_time
            last_interp_frac = next_interp_frac
            last_elevation_frac = next_elevation_frac


def draw_connector_full_screen(
    render_info: ConnectorRenderInfo,
    visual_state: ConnectorVisualState,
    z_normal: ZIndexes,
    z_active: ZIndexes,
    head_target_time: float,
    head_alpha: float,
    tail_target_time: float,
    tail_alpha: float,
):
    judge_frac = safe_unlerp_clamped(head_target_time, tail_target_time, time())
    judge_alpha = lerp(head_alpha, tail_alpha, judge_frac)
    base_a = clamp(get_alpha(time()) * judge_alpha * render_info.alpha, 0, 1)
    if base_a > 0:
        draw_connector_quad(
            screen(), visual_state, render_info.normal_sprite, render_info.active_sprite, z_normal, z_active, base_a
        )


def draw_connector_quad(
    layout: QuadLike,
    visual_state: ConnectorVisualState,
    normal_sprite: Sprite,
    active_sprite: Sprite,
    z_normal: ZIndexes,
    z_active: ZIndexes,
    base_a: float,
):
    match visual_state:
        case ConnectorVisualState.ACTIVE:
            if Options.connector_animation:
                a_modifier = (cos(2 * pi * time()) + 1) / 2
                normal_sprite.draw(layout, z=z_normal.tuple, a=base_a * ease_out_cubic(a_modifier))
                active_sprite.draw(layout, z=z_active.tuple, a=base_a * ease_out_cubic(1 - a_modifier))
            else:
                active_sprite.draw(layout, z=z_active.tuple, a=base_a)
        case ConnectorVisualState.INACTIVE:
            normal_sprite.draw(layout, z=z_normal.tuple, a=base_a * 0.5)
        case _:
            normal_sprite.draw(layout, z=z_normal.tuple, a=base_a)


class ActiveConnectorInfo(Record):
    # Connector entity index plus one; zero means no selection.
    visual_connector_index: int
    visual_update_time: float
    input_bounds: Quad
    active_start_time: float
    last_active_time: float
    connector_kind: ConnectorKind

    @property
    def is_active(self) -> bool:
        return self.last_active_time >= (SLIDE_TICK_JUDGMENT_WINDOW.perfect + time()).start


def update_circular_connector_particle(
    handle: ParticleHandle,
    kind: ActiveConnectorKind,
    lane: float,
    replace: bool,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
):
    if not Options.note_effect_enabled:
        return
    travel = judge_line_travel(y_offset)
    layout = transform.transform_quad(layout_circular_effect(lane, travel, w=3.5, h=2.1))
    if replace or handle.id == 0:
        particle = +Particle(-1)
        base_kind = get_connector_base_kind(kind)
        match base_kind:
            case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
                particle @= ActiveParticles.normal_slide_connector.circular
                if get_connector_style(kind) != NoteStyle.DEFAULT:
                    particle @= get_styled_connector_particles(get_connector_style(kind), False).circular
            case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
                particle @= ActiveParticles.critical_slide_connector.circular
                if get_connector_style(kind) != NoteStyle.DEFAULT:
                    particle @= get_styled_connector_particles(get_connector_style(kind), True).circular
            case _:
                assert_never(base_kind)
        replace_looped_particle(handle, particle, layout, duration=1)
    else:
        update_looped_particle(handle, layout)


def update_linear_connector_particle(
    handle: ParticleHandle,
    kind: ActiveConnectorKind,
    lane: float,
    replace: bool,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
):
    if not Options.note_effect_enabled:
        return
    travel = judge_line_travel(y_offset)
    layout = LinearEffectLayout.prepare(travel, transform).at(lane)
    particle = +Particle
    if replace or handle.id == 0:
        base_kind = get_connector_base_kind(kind)
        match base_kind:
            case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
                particle @= ActiveParticles.normal_slide_connector.linear
                if get_connector_style(kind) != NoteStyle.DEFAULT:
                    particle @= get_styled_connector_particles(get_connector_style(kind), False).linear
            case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
                particle @= ActiveParticles.critical_slide_connector.linear
                if get_connector_style(kind) != NoteStyle.DEFAULT:
                    particle @= get_styled_connector_particles(get_connector_style(kind), True).linear
            case _:
                assert_never(base_kind)
        replace_looped_particle(handle, particle, layout, duration=1)
    else:
        update_looped_particle(handle, layout)


def spawn_linear_connector_trail_particle(
    kind: ActiveConnectorKind,
    lane: float,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
):
    if not Options.note_effect_enabled:
        return
    travel = judge_line_travel(y_offset)
    layout = LinearEffectLayout.prepare(travel, transform).at(lane)
    particle = +Particle
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            particle @= ActiveParticles.normal_slide_connector.trail_linear
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                particle @= get_styled_connector_particles(get_connector_style(kind), False).trail_linear
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            particle @= ActiveParticles.critical_slide_connector.trail_linear
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                particle @= get_styled_connector_particles(get_connector_style(kind), True).trail_linear
        case _:
            assert_never(base_kind)
    particle.spawn(layout, duration=0.5 / Options.effect_animation_speed)


def spawn_connector_slot_particles(
    kind: ActiveConnectorKind,
    lane: float,
    size: float,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
):
    if not Options.note_effect_enabled:
        return
    particle = +Particle
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            particle @= ActiveParticles.normal_slide_connector.slot_linear
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                particle @= get_styled_connector_particles(get_connector_style(kind), False).slot_linear
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            particle @= ActiveParticles.critical_slide_connector.slot_linear
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                particle @= get_styled_connector_particles(get_connector_style(kind), True).slot_linear
        case _:
            assert_never(base_kind)
    travel = judge_line_travel(y_offset)
    effects = LinearEffectLayout.prepare(travel, transform)
    for slot_lane in iter_slot_lanes(lane, size):
        layout = effects.at(slot_lane)
        particle.spawn(layout, duration=0.5 / Options.effect_animation_speed)


def draw_connector_slot_glow_effect(
    kind: ActiveConnectorKind,
    start_time: float,
    lane: float,
    size: float,
    y_offset: float = 0.0,
    *,
    transform: StageScreenTransform,
):
    sprite = +Sprite
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            sprite @= ActiveSkin.active_slide_connector.slot_glow
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                sprite @= get_styled_active_connector_sprites(get_connector_style(kind), False).slot_glow
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            sprite @= ActiveSkin.critical_active_slide_connector.slot_glow
            if get_connector_style(kind) != NoteStyle.DEFAULT:
                sprite @= get_styled_active_connector_sprites(get_connector_style(kind), True).slot_glow
        case _:
            assert_never(base_kind)
    height = (3.25 + (cos((time() - start_time) * 8 * pi) + 1) / 2) / 4.25
    travel = judge_line_travel(y_offset)
    layout = transform.transform_billboard(
        layout_slot_glow_effect(lane, travel, size, height),
        transformed_vec_at(lane, travel),
    )
    z = get_z(layers.slot_glow_effect, start_time, lane, elevation=transform.elevation, invert_time=True)
    a = remap_clamped(start_time, start_time + 0.25, 0.0, 0.3, time())
    sprite.draw(layout, z=z.tuple, a=a)


def update_connector_sfx(
    handle: LoopedEffectHandle,
    kind: ActiveConnectorKind,
    replace: bool,
):
    if not Options.sfx_enabled:
        return
    if Options.auto_sfx:
        return
    effect = +Effect
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            effect @= Effects.normal_hold
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            effect @= Effects.critical_hold
        case _:
            assert_never(base_kind)
    if replace:
        replace_looped_sfx(handle, effect)
    elif handle.id == 0:
        handle @= effect.loop()


def schedule_connector_sfx(
    kind: ActiveConnectorKind,
    timescale_group: int | EntityRef,
    start_time: float,
    end_time: float,
):
    if not Options.sfx_enabled:
        return
    effect = +Effect
    base_kind = get_connector_base_kind(kind)
    match base_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            effect @= Effects.normal_hold
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            effect @= Effects.critical_hold
        case _:
            assert_never(base_kind)
    last_start_time = start_time
    hide = False
    for group in iter_timescale_changes_in_group_from_time(timescale_group, start_time):
        group_time = beat_to_time(group.beat)
        if group_time <= start_time:
            hide = group.hide_notes
            continue
        if group_time >= end_time:
            break
        if hide and not group.hide_notes:
            last_start_time = group_time
        elif not hide and group.hide_notes and group_time > last_start_time:
            schedule_looped_sfx(effect, last_start_time, group_time)
        hide = group.hide_notes
    if not hide and end_time > last_start_time:
        schedule_looped_sfx(effect, last_start_time, end_time)


def replace_looped_particle(handle: ParticleHandle, particle: Particle, layout: QuadLike, duration: float):
    if handle.id != 0:
        handle.destroy()
    handle @= particle.spawn(layout, duration / Options.effect_animation_speed, loop=True)


def update_looped_particle(handle: ParticleHandle, layout: QuadLike):
    if handle.id != 0:
        handle.move(layout)


def destroy_looped_particle(handle: ParticleHandle):
    if handle.id != 0:
        handle.destroy()
        handle.id = 0


def replace_looped_sfx(handle: LoopedEffectHandle, effect: Effect):
    if handle.id != 0:
        handle.stop()
    handle @= effect.loop()


def destroy_looped_sfx(handle: LoopedEffectHandle):
    if handle.id != 0:
        handle.stop()
        handle.id = 0


def schedule_looped_sfx(effect: Effect, start_time: float, end_time: float):
    effect.schedule_loop(start_time).stop(end_time)
