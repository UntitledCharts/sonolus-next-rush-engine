from collections.abc import Iterable
from enum import IntEnum, auto
from math import ceil, floor
from typing import Any, Literal, TypeIs, assert_never, cast

from sonolus.script.archetype import HapticType, PlayArchetype, WatchArchetype, get_archetype_by_name
from sonolus.script.bucket import Bucket, Judgment
from sonolus.script.easing import ease_in_cubic
from sonolus.script.effect import Effect
from sonolus.script.interval import Interval, lerp, unlerp_clamped
from sonolus.script.quad import Quad
from sonolus.script.runtime import is_preview, is_tutorial, is_watch, level_life, level_score, time
from sonolus.script.sprite import Sprite
from sonolus.script.vec import Vec2

from sekai.lib import archetype_names
from sekai.lib.buckets import (
    EMPTY_JUDGMENT_WINDOW,
    FLICK_CRITICAL_WINDOW,
    FLICK_NORMAL_WINDOW,
    SLIDE_END_CRITICAL_WINDOW,
    SLIDE_END_FLICK_CRITICAL_WINDOW,
    SLIDE_END_FLICK_NORMAL_WINDOW,
    SLIDE_END_NORMAL_WINDOW,
    SLIDE_END_TRACE_CRITICAL_WINDOW,
    SLIDE_END_TRACE_NORMAL_WINDOW,
    SLIDE_TICK_JUDGMENT_WINDOW,
    TAP_CRITICAL_WINDOW,
    TAP_NORMAL_WINDOW,
    TRACE_CRITICAL_WINDOW,
    TRACE_FLICK_CRITICAL_WINDOW,
    TRACE_FLICK_NORMAL_WINDOW,
    TRACE_NORMAL_WINDOW,
    Buckets,
    SekaiWindow,
)
from sekai.lib.connector import (
    ActiveConnectorKind,
    ConnectorKind,
    DamageConnectorKind,
    get_active_connector_z_offset,
    get_connector_base_kind,
    get_connector_fractions,
    get_connector_style,
)
from sekai.lib.ease import EaseType, safe_unlerp_clamped
from sekai.lib.effect import EMPTY_EFFECT, SFX_DISTANCE, Effects, first_available_effect
from sekai.lib.layer import (
    LAYER_NOTE_ARROW,
    LAYER_NOTE_ARROW_CRITICAL,
    NOTE_ORDER_STRIDE,
    Layer,
    ZIndexes,
    get_note_z,
    get_z_alt,
    layers,
)
from sekai.lib.layout import (
    IDENTITY_STAGE_SCREEN_TRANSFORM,
    NOTE_REFERENCE_LANES,
    ElevationProjectionPreparation,
    FlickDirection,
    Hitbox,
    LayoutTransform,
    NoteElevationPreparation,
    NoteStageParams,
    StageScreenTransform,
    StageTransform,
    approach,
    blend_stage_transform,
    blend_stage_transform_over_elevation,
    compute_hitbox,
    compute_stage_transform_at_elevation,
    current_layout_transform,
    get_alpha,
    hidden_amount,
    identity_stage_transform,
    iter_slot_lanes,
    layout_circular_effect,
    layout_flick_arrow,
    layout_flick_arrow_fallback,
    layout_linear_effect,
    layout_particle_lane,
    layout_regular_note_body,
    layout_regular_note_body_fallback,
    layout_rotated2_linear_effect,
    layout_slim_note_body,
    layout_slim_note_body_fallback,
    layout_tick,
    layout_tick_effect,
    transformed_vec_at,
)
from sekai.lib.level_config import LevelConfig
from sekai.lib.note_style import NoteStyle, NoteVisualFamily
from sekai.lib.options import Options, ScoreMode, Version, VibrateMode
from sekai.lib.particle import (
    EMPTY_NOTE_PARTICLE_SET,
    NoteParticleSet,
    styled_note_particles,
)
from sekai.lib.particle_manager import (
    PARTICLE_PAGE_SIZE,
    ParticlePage,
    emit_particle,
    note_effect_pool_family,
    note_particle_pool,
)
from sekai.lib.skin import (
    EMPTY_NOTE_SPRITE_SET,
    ActiveSkin,
    ArrowRenderType,
    ArrowSpriteSet,
    BodyRenderType,
    BodySpriteSet,
    NoteSpriteSet,
    styled_note_sprites,
)
from sekai.lib.slot_effect import (
    SLOT_EFFECT_DURATION,
    SLOT_GLOW_EFFECT_DURATION,
    draw_slot_effect,
    draw_slot_glow_effect,
)
from sekai.lib.stage import (
    FrameInputGeometryContext,
    InputGeometry,
    InputGeometryContext,
    StageProps,
    interpolate_visual_masks,
    masked_note_extents_by_limits,
    update_stage_mask_props,
)


class NoteKind(IntEnum):
    NORM_TAP = auto()
    CRIT_TAP = auto()

    NORM_FLICK = auto()
    CRIT_FLICK = auto()

    NORM_TRACE = auto()
    CRIT_TRACE = auto()

    NORM_TRACE_FLICK = auto()
    CRIT_TRACE_FLICK = auto()

    NORM_RELEASE = auto()
    CRIT_RELEASE = auto()

    NORM_HEAD_TAP = auto()
    CRIT_HEAD_TAP = auto()

    NORM_HEAD_FLICK = auto()
    CRIT_HEAD_FLICK = auto()

    NORM_HEAD_TRACE = auto()
    CRIT_HEAD_TRACE = auto()

    NORM_HEAD_TRACE_FLICK = auto()
    CRIT_HEAD_TRACE_FLICK = auto()

    NORM_HEAD_RELEASE = auto()
    CRIT_HEAD_RELEASE = auto()

    NORM_TAIL_TAP = auto()
    CRIT_TAIL_TAP = auto()

    NORM_TAIL_FLICK = auto()
    CRIT_TAIL_FLICK = auto()

    NORM_TAIL_TRACE = auto()
    CRIT_TAIL_TRACE = auto()

    NORM_TAIL_TRACE_FLICK = auto()
    CRIT_TAIL_TRACE_FLICK = auto()

    NORM_TAIL_RELEASE = auto()
    CRIT_TAIL_RELEASE = auto()

    NORM_TICK = auto()
    CRIT_TICK = auto()
    HIDE_TICK = auto()

    DAMAGE = auto()
    HIDE_DAMAGE_TICK = auto()

    ANCHOR = auto()


VisibleNoteKind = Literal[
    NoteKind.NORM_TAP,
    NoteKind.CRIT_TAP,
    NoteKind.NORM_FLICK,
    NoteKind.CRIT_FLICK,
    NoteKind.NORM_TRACE,
    NoteKind.CRIT_TRACE,
    NoteKind.NORM_TRACE_FLICK,
    NoteKind.CRIT_TRACE_FLICK,
    NoteKind.NORM_RELEASE,
    NoteKind.CRIT_RELEASE,
    NoteKind.NORM_HEAD_TAP,
    NoteKind.CRIT_HEAD_TAP,
    NoteKind.NORM_HEAD_FLICK,
    NoteKind.CRIT_HEAD_FLICK,
    NoteKind.NORM_HEAD_TRACE,
    NoteKind.CRIT_HEAD_TRACE,
    NoteKind.NORM_HEAD_TRACE_FLICK,
    NoteKind.CRIT_HEAD_TRACE_FLICK,
    NoteKind.NORM_HEAD_RELEASE,
    NoteKind.CRIT_HEAD_RELEASE,
    NoteKind.NORM_TAIL_TAP,
    NoteKind.CRIT_TAIL_TAP,
    NoteKind.NORM_TAIL_FLICK,
    NoteKind.CRIT_TAIL_FLICK,
    NoteKind.NORM_TAIL_TRACE,
    NoteKind.CRIT_TAIL_TRACE,
    NoteKind.NORM_TAIL_TRACE_FLICK,
    NoteKind.CRIT_TAIL_TRACE_FLICK,
    NoteKind.NORM_TAIL_RELEASE,
    NoteKind.CRIT_TAIL_RELEASE,
    NoteKind.NORM_TICK,
    NoteKind.CRIT_TICK,
    NoteKind.DAMAGE,
]


def init_score(note_archetypes: Iterable[type[PlayArchetype | WatchArchetype]]):
    match LevelConfig.score_mode:
        case ScoreMode.WEIGHTED_COMBO | ScoreMode.UNWEIGHTED_COMBO:
            level_score().update(
                perfect_multiplier=1.0,
                great_multiplier=0.7,
                good_multiplier=0.5,
                consecutive_great_multiplier=0.1,  # Note that the base tap note multiplier is 10 not 1
                consecutive_great_step=100,
                consecutive_great_cap=1000,
            )
        case ScoreMode.WEIGHTED_FLAT | ScoreMode.UNWEIGHTED_FLAT:
            level_score().update(
                perfect_multiplier=3.0,
                great_multiplier=2.0,
                good_multiplier=1.0,
            )
        case _:
            assert_never(LevelConfig.score_mode)

    match LevelConfig.score_mode:
        case ScoreMode.WEIGHTED_COMBO | ScoreMode.WEIGHTED_FLAT:
            for note_archetype in note_archetypes:
                kind = cast(NoteKind, note_archetype.key)
                match kind:
                    case NoteKind.NORM_TAP | NoteKind.NORM_HEAD_TAP | NoteKind.NORM_TAIL_TAP:
                        weight = 10
                    case NoteKind.CRIT_TAP | NoteKind.CRIT_HEAD_TAP | NoteKind.CRIT_TAIL_TAP:
                        weight = 20
                    case NoteKind.NORM_FLICK | NoteKind.NORM_HEAD_FLICK | NoteKind.NORM_TAIL_FLICK:
                        weight = 10
                    case NoteKind.CRIT_FLICK | NoteKind.CRIT_HEAD_FLICK | NoteKind.CRIT_TAIL_FLICK:
                        weight = 30
                    case NoteKind.NORM_TRACE | NoteKind.NORM_HEAD_TRACE | NoteKind.NORM_TAIL_TRACE:
                        weight = 1
                    case NoteKind.CRIT_TRACE | NoteKind.CRIT_HEAD_TRACE | NoteKind.CRIT_TAIL_TRACE:
                        weight = 2
                    case NoteKind.NORM_TRACE_FLICK | NoteKind.NORM_HEAD_TRACE_FLICK | NoteKind.NORM_TAIL_TRACE_FLICK:
                        weight = 10
                    case NoteKind.CRIT_TRACE_FLICK | NoteKind.CRIT_HEAD_TRACE_FLICK | NoteKind.CRIT_TAIL_TRACE_FLICK:
                        weight = 30
                    case NoteKind.NORM_RELEASE | NoteKind.NORM_HEAD_RELEASE | NoteKind.NORM_TAIL_RELEASE:
                        weight = 10
                    case NoteKind.CRIT_RELEASE | NoteKind.CRIT_HEAD_RELEASE | NoteKind.CRIT_TAIL_RELEASE:
                        weight = 20
                    case NoteKind.NORM_TICK | NoteKind.CRIT_TICK | NoteKind.HIDE_TICK:
                        weight = 1
                    case NoteKind.DAMAGE | NoteKind.HIDE_DAMAGE_TICK:
                        weight = 1
                    case NoteKind.ANCHOR:
                        weight = 1  # Doesn't really matter since anchors are not scored
                    case _:
                        assert_never(kind)
                note_archetype.archetype_score_multiplier = weight
        case ScoreMode.UNWEIGHTED_COMBO | ScoreMode.UNWEIGHTED_FLAT:
            for note_archetype in note_archetypes:
                note_archetype.archetype_score_multiplier = 10
        case _:
            assert_never(LevelConfig.score_mode)


def init_life(
    note_archetypes: Iterable[type[PlayArchetype | WatchArchetype]],
    initial_life: int,
):
    for note_archetype in note_archetypes:
        init_note_life(note_archetype)
    level_life().update(initial=initial_life, maximum=max(2000, initial_life + 1000))


def init_note_life(archetype: type[PlayArchetype | WatchArchetype]):
    kind = cast(NoteKind, archetype.key)
    match kind:
        case (
            NoteKind.NORM_TAP
            | NoteKind.CRIT_TAP
            | NoteKind.NORM_FLICK
            | NoteKind.CRIT_FLICK
            | NoteKind.NORM_TRACE
            | NoteKind.CRIT_TRACE
            | NoteKind.NORM_TRACE_FLICK
            | NoteKind.CRIT_TRACE_FLICK
            | NoteKind.NORM_RELEASE
            | NoteKind.CRIT_RELEASE
            | NoteKind.NORM_HEAD_TAP
            | NoteKind.CRIT_HEAD_TAP
            | NoteKind.NORM_HEAD_FLICK
            | NoteKind.CRIT_HEAD_FLICK
            | NoteKind.NORM_HEAD_TRACE
            | NoteKind.CRIT_HEAD_TRACE
            | NoteKind.NORM_HEAD_TRACE_FLICK
            | NoteKind.CRIT_HEAD_TRACE_FLICK
            | NoteKind.NORM_HEAD_RELEASE
            | NoteKind.CRIT_HEAD_RELEASE
            | NoteKind.NORM_TAIL_TAP
            | NoteKind.CRIT_TAIL_TAP
            | NoteKind.NORM_TAIL_FLICK
            | NoteKind.CRIT_TAIL_FLICK
            | NoteKind.NORM_TAIL_TRACE
            | NoteKind.CRIT_TAIL_TRACE
            | NoteKind.NORM_TAIL_TRACE_FLICK
            | NoteKind.CRIT_TAIL_TRACE_FLICK
            | NoteKind.NORM_TAIL_RELEASE
            | NoteKind.CRIT_TAIL_RELEASE
        ):
            archetype.life.miss_increment = -80
        case NoteKind.NORM_TICK | NoteKind.CRIT_TICK | NoteKind.HIDE_TICK | NoteKind.DAMAGE | NoteKind.HIDE_DAMAGE_TICK:
            archetype.life.miss_increment = -40
        case NoteKind.ANCHOR:
            pass
        case _:
            assert_never(kind)


def map_note_kind(kind: NoteKind) -> NoteKind:
    return kind


def mirror_flick_direction(direction: FlickDirection) -> FlickDirection:
    match direction:
        case FlickDirection.UP_OMNI:
            return FlickDirection.UP_OMNI
        case FlickDirection.DOWN_OMNI:
            return FlickDirection.DOWN_OMNI
        case FlickDirection.UP_LEFT:
            return FlickDirection.UP_RIGHT
        case FlickDirection.UP_RIGHT:
            return FlickDirection.UP_LEFT
        case FlickDirection.DOWN_LEFT:
            return FlickDirection.DOWN_RIGHT
        case FlickDirection.DOWN_RIGHT:
            return FlickDirection.DOWN_LEFT
        case _:
            assert_never(direction)


def get_attach_frac(
    head_target_time: float,
    tail_target_time: float,
    target_time: float,
) -> float:
    return safe_unlerp_clamped(head_target_time, tail_target_time, target_time)


def get_attach_frac_for_note(
    head_beat: float,
    tail_beat: float,
    head_target_time: float,
    tail_target_time: float,
    target_time: float,
    head_elevation: float,
    tail_elevation: float,
    elevation: float,
) -> float:
    # Only exact authored beat equality switches to elevation.
    if head_beat == tail_beat:
        return safe_unlerp_clamped(head_elevation, tail_elevation, elevation)
    return get_attach_frac(head_target_time, tail_target_time, target_time)


def get_attach_params(
    head_lane: float,
    head_size: float,
    tail_lane: float,
    tail_size: float,
    eased_frac: float,
) -> tuple[float, float]:
    lane = lerp(head_lane, tail_lane, eased_frac)
    size = max(0.0, lerp(head_size, tail_size, eased_frac))
    return lane, size


def _basic_stage_bounds_at(note: Any, t: float) -> Interval:
    bounds = Interval(-6, 6)
    if note.stage_ref.index > 0:
        props = +StageProps
        update_stage_mask_props(props, note.stage_ref.get().first_mask_change_ref, t)
        bounds @= Interval(props.lane - props.width, props.lane + props.width)
    return bounds


def note_aura_pool_limit(note: Any, t: float | None = None) -> int:
    if not note.is_attached and note.stage_ref.index <= 0:
        return 12
    # Only the mask track affects bounds. Sample at effect time, including at step boundaries.
    sample_time = time() if t is None else t
    if note.is_attached:
        head = _basic_stage_bounds_at(note.attach_head_ref.get(), sample_time)
        tail = _basic_stage_bounds_at(note.attach_tail_ref.get(), sample_time)
        left = lerp(head.start, tail.start, note.attach_eased_frac)
        right = lerp(head.end, tail.end, note.attach_eased_frac)
    else:
        bounds = _basic_stage_bounds_at(note, sample_time)
        left = bounds.start
        right = bounds.end
    return max(12, min(254, ceil(right - left)))


def basic_input_geometry(note: Any, context: InputGeometryContext | FrameInputGeometryContext) -> InputGeometry:
    result = +InputGeometry
    if note.stage_ref.index > 0:
        result @= context.stage_geometry(note.stage_ref.get())
        result.lane += note.rel_lane
    else:
        result.lane = note.lane
        result.stage_bounds = Interval(-6, 6)
        result.transform @= identity_stage_transform()
    if note.elevation != 0.0:
        result.params.elevation += note.elevation
        result.transform @= compute_stage_transform_at_elevation(context.layout, result.params, result.params.elevation)
    return result


def note_input_geometry(
    note: Any, context: InputGeometryContext | FrameInputGeometryContext, stage: NoteStageParams | None = None
) -> InputGeometry:
    result = +InputGeometry
    if note.is_attached:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        head_geometry = basic_input_geometry(head, context)
        tail_geometry = basic_input_geometry(tail, context)
        result.lane = lerp(head_geometry.lane, tail_geometry.lane, note.attach_eased_frac)
        result.stage_bounds.start = lerp(
            head_geometry.stage_bounds.start, tail_geometry.stage_bounds.start, note.attach_eased_frac
        )
        result.stage_bounds.end = lerp(
            head_geometry.stage_bounds.end, tail_geometry.stage_bounds.end, note.attach_eased_frac
        )
        result.mask @= interpolate_visual_masks(head_geometry.mask, tail_geometry.mask, note.attach_eased_frac)
        result.y_offset = lerp(
            head_geometry.y_offset,
            tail_geometry.y_offset,
            note.head_ease_frac,
        )
        if stage is not None:
            stage.head @= head_geometry.params
            stage.tail @= tail_geometry.params
        if head.beat == tail.beat:
            result.transform @= blend_stage_transform_over_elevation(
                context.layout, head_geometry.params, tail_geometry.params, note.attach_eased_frac, note.head_ease_frac
            )
        else:
            result.transform @= blend_stage_transform(
                head_geometry.transform,
                tail_geometry.transform,
                note.attach_eased_frac,
            )
    else:
        result @= basic_input_geometry(note, context)
        if stage is not None:
            stage.head @= result.params
    return result


def prepare_note_elevation(
    note: Any,
    camera: LayoutTransform,
    shared: ElevationProjectionPreparation,
    result: NoteElevationPreparation,
    stage: NoteStageParams | None = None,
):
    result.attached = note.is_attached
    if note.is_attached:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        head_params = head._basic_transform_params() if stage is None else stage.head
        tail_params = tail._basic_transform_params() if stage is None else stage.tail
        result.head.prepare(camera, head_params, shared)
        result.tail.prepare(camera, tail_params, shared)
        result.time_parent = head.beat != tail.beat
        result.frac = note.attach_eased_frac
        result.head_elevation = head_params.elevation
        result.tail_elevation = tail_params.elevation
        elevation_frac = note.attach_eased_frac if result.time_parent else note.head_ease_frac
        result.effective_elevation = lerp(head_params.elevation, tail_params.elevation, elevation_frac)
    else:
        params = note._basic_transform_params() if stage is None else stage.head
        result.head.prepare(camera, params, shared)
        result.effective_elevation = params.elevation


def compute_note_hitbox(note: Any) -> Hitbox:
    context = InputGeometryContext.at(note.target_time)
    geometry = note_input_geometry(note, context)
    mask = geometry.mask
    lane, size = masked_note_extents_by_limits(geometry.lane, note.size, mask.left, mask.right, mask.enabled)
    return compute_hitbox(
        context.layout,
        lane,
        size,
        get_leniency(note.kind),
        geometry.y_offset,
        stage_transform=geometry.transform.to_screen_transform(),
        stage_bounds=geometry.stage_bounds,
        height_limit=hitbox_height_limit(note.kind, note.direction),
    )


def slide_input_bounds(
    ease_type: EaseType,
    head: Any,
    tail: Any,
    context: InputGeometryContext | FrameInputGeometryContext,
    leniency: float,
) -> Quad:
    t = context.time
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
    head_stage = +NoteStageParams
    tail_stage = +NoteStageParams
    head_geometry = note_input_geometry(head, context, head_stage)
    tail_geometry = note_input_geometry(tail, context, tail_stage)
    input_lane = lerp(head_geometry.lane, tail_geometry.lane, input_interp_frac)
    input_size = lerp(head.size, tail.size, input_interp_frac)
    input_mask = interpolate_visual_masks(
        head_geometry.mask,
        tail_geometry.mask,
        input_interp_frac,
    )
    input_lane, input_size = masked_note_extents_by_limits(
        input_lane,
        input_size,
        input_mask.left,
        input_mask.right,
        input_mask.enabled,
    )
    input_y_offset = lerp(
        head_geometry.y_offset,
        tail_geometry.y_offset,
        input_frac,
    )
    input_transform = +StageTransform
    if head.beat == tail.beat:
        # Reuse the connector projection, sampling each endpoint at the hitbox time.
        projection = +ElevationProjectionPreparation
        projection.prepare(context.layout)
        start = +NoteElevationPreparation
        end = +NoteElevationPreparation
        prepare_note_elevation(head, context.layout, projection, start, head_stage)
        prepare_note_elevation(tail, context.layout, projection, end, tail_stage)
        elevation = lerp(start.effective_elevation, end.effective_elevation, input_frac)
        input_transform @= blend_stage_transform(
            start.at(projection, elevation),
            end.at(projection, elevation),
            input_interp_frac,
        )
    else:
        input_transform @= blend_stage_transform(
            head_geometry.transform,
            tail_geometry.transform,
            input_interp_frac,
        )
    return compute_hitbox(
        context.layout,
        input_lane,
        input_size,
        leniency,
        input_y_offset,
        stage_transform=input_transform.to_screen_transform(),
        stage_bounds=Interval(
            lerp(head_geometry.stage_bounds.start, tail_geometry.stage_bounds.start, input_interp_frac),
            lerp(head_geometry.stage_bounds.end, tail_geometry.stage_bounds.end, input_interp_frac),
        ),
    ).bounds


def get_note_screen_transform(note: Any) -> StageScreenTransform:
    # The stage already composed the camera projection in update_sequential.
    result = +StageScreenTransform
    if not note.is_attached and note.elevation == 0.0 and note.stage_ref.index > 0:
        result @= note.stage_ref.get().screen_transform()
    else:
        result @= note.visual_stage_transform().to_screen_transform()
    return result


def draw_note(
    kind: NoteKind,
    lane: float,
    size: float,
    visual_progress: float,
    direction: FlickDirection,
    target_time: float,
    transform: StageScreenTransform,
    note_alpha: float,
    style: NoteStyle = NoteStyle.DEFAULT,
    *,
    sprite_set: NoteSpriteSet | None = None,
    order_lane: float | None = None,
):
    travel = approach(visual_progress)
    if sprite_set is None:
        sprite_set = get_note_sprite_set(kind, direction, style)
    if order_lane is None:
        order_lane = lane - size
    body_order = note_family_order(kind)
    draw_note_body(
        sprite_set.body,
        kind,
        lane,
        size,
        travel,
        target_time,
        transform,
        note_alpha,
        etc=body_order,
        order_lane=order_lane,
    )
    draw_note_arrow(
        sprite_set.arrow,
        kind,
        lane,
        size,
        travel,
        target_time,
        direction,
        transform,
        note_alpha,
        family_order=body_order,
        order_lane=order_lane,
    )
    draw_note_tick(
        sprite_set.tick, lane, travel, target_time, transform, note_alpha, etc=body_order, order_lane=order_lane
    )


def draw_slide_note_head(
    kind: NoteKind,
    connector_kind: ActiveConnectorKind | DamageConnectorKind,
    lane: float,
    size: float,
    target_time: float,
    visual_progress: float = 1.0,
    *,
    transform: StageScreenTransform,
    note_alpha: float,
    style: NoteStyle = NoteStyle.DEFAULT,
    held: bool = False,
    order_lane: float | None = None,
):
    if hidden_amount() > 0:
        return
    if note_alpha <= 0:
        return
    connector_style = get_connector_style(connector_kind)
    if connector_style != NoteStyle.DEFAULT:
        style = connector_style
    connector_kind = get_connector_base_kind(connector_kind)
    match connector_kind:
        case ConnectorKind.ACTIVE_NORMAL | ConnectorKind.FAKE_ACTIVE_NORMAL:
            kind = note_kind_as_normal(kind)
        case ConnectorKind.ACTIVE_CRITICAL | ConnectorKind.FAKE_ACTIVE_CRITICAL:
            kind = note_kind_as_critical(kind)
        case ConnectorKind.DAMAGE | ConnectorKind.FAKE_DAMAGE:
            pass  # Keep kind as is
        case _:
            assert_never(connector_kind)
    travel = approach(visual_progress)
    sprite_set = get_note_sprite_set(kind, FlickDirection.UP_OMNI, style)
    etc = note_family_order(kind) + get_active_connector_z_offset(connector_kind, False)
    if order_lane is None:
        order_lane = lane - size
    draw_note_body(
        sprite_set.body,
        kind,
        lane,
        size,
        travel,
        target_time,
        transform,
        note_alpha,
        etc=etc,
        held=held,
        order_lane=order_lane,
    )
    draw_note_tick(
        sprite_set.tick,
        lane,
        travel,
        target_time,
        transform,
        note_alpha,
        etc=etc,
        held=held,
        order_lane=order_lane,
    )


def note_kind_as_normal(kind: NoteKind) -> NoteKind:
    match kind:
        case NoteKind.CRIT_TAP:
            return NoteKind.NORM_TAP
        case NoteKind.CRIT_FLICK:
            return NoteKind.NORM_FLICK
        case NoteKind.CRIT_TRACE:
            return NoteKind.NORM_TRACE
        case NoteKind.CRIT_TRACE_FLICK:
            return NoteKind.NORM_TRACE_FLICK
        case NoteKind.CRIT_RELEASE:
            return NoteKind.NORM_RELEASE
        case NoteKind.CRIT_HEAD_TAP:
            return NoteKind.NORM_HEAD_TAP
        case NoteKind.CRIT_HEAD_FLICK:
            return NoteKind.NORM_HEAD_FLICK
        case NoteKind.CRIT_HEAD_TRACE:
            return NoteKind.NORM_HEAD_TRACE
        case NoteKind.CRIT_HEAD_TRACE_FLICK:
            return NoteKind.NORM_HEAD_TRACE_FLICK
        case NoteKind.CRIT_HEAD_RELEASE:
            return NoteKind.NORM_HEAD_RELEASE
        case NoteKind.CRIT_TAIL_TAP:
            return NoteKind.NORM_TAIL_TAP
        case NoteKind.CRIT_TAIL_FLICK:
            return NoteKind.NORM_TAIL_FLICK
        case NoteKind.CRIT_TAIL_TRACE:
            return NoteKind.NORM_TAIL_TRACE
        case NoteKind.CRIT_TAIL_TRACE_FLICK:
            return NoteKind.NORM_TAIL_TRACE_FLICK
        case NoteKind.CRIT_TAIL_RELEASE:
            return NoteKind.NORM_TAIL_RELEASE
        case NoteKind.CRIT_TICK:
            return NoteKind.NORM_TICK
        case _:
            return kind


def note_kind_as_critical(kind: NoteKind) -> NoteKind:
    match kind:
        case NoteKind.NORM_TAP:
            return NoteKind.CRIT_TAP
        case NoteKind.NORM_FLICK:
            return NoteKind.CRIT_FLICK
        case NoteKind.NORM_TRACE:
            return NoteKind.CRIT_TRACE
        case NoteKind.NORM_TRACE_FLICK:
            return NoteKind.CRIT_TRACE_FLICK
        case NoteKind.NORM_RELEASE:
            return NoteKind.CRIT_RELEASE
        case NoteKind.NORM_HEAD_TAP:
            return NoteKind.CRIT_HEAD_TAP
        case NoteKind.NORM_HEAD_FLICK:
            return NoteKind.CRIT_HEAD_FLICK
        case NoteKind.NORM_HEAD_TRACE:
            return NoteKind.CRIT_HEAD_TRACE
        case NoteKind.NORM_HEAD_TRACE_FLICK:
            return NoteKind.CRIT_HEAD_TRACE_FLICK
        case NoteKind.NORM_HEAD_RELEASE:
            return NoteKind.CRIT_HEAD_RELEASE
        case NoteKind.NORM_TAIL_TAP:
            return NoteKind.CRIT_TAIL_TAP
        case NoteKind.NORM_TAIL_FLICK:
            return NoteKind.CRIT_TAIL_FLICK
        case NoteKind.NORM_TAIL_TRACE:
            return NoteKind.CRIT_TAIL_TRACE
        case NoteKind.NORM_TAIL_TRACE_FLICK:
            return NoteKind.CRIT_TAIL_TRACE_FLICK
        case NoteKind.NORM_TAIL_RELEASE:
            return NoteKind.CRIT_TAIL_RELEASE
        case NoteKind.NORM_TICK:
            return NoteKind.CRIT_TICK
        case _:
            return kind


def get_note_visual_family(kind: VisibleNoteKind, direction: FlickDirection) -> NoteVisualFamily:
    match kind:
        case NoteKind.NORM_TAP:
            return NoteVisualFamily.NORMAL_NOTE
        case NoteKind.CRIT_TAP:
            return NoteVisualFamily.CRITICAL_NOTE
        case NoteKind.NORM_FLICK | NoteKind.NORM_HEAD_FLICK | NoteKind.NORM_TAIL_FLICK:
            if direction in {FlickDirection.UP_OMNI, FlickDirection.UP_LEFT, FlickDirection.UP_RIGHT}:
                return NoteVisualFamily.FLICK_NOTE
            else:
                return NoteVisualFamily.DOWN_FLICK_NOTE
        case NoteKind.CRIT_FLICK | NoteKind.CRIT_HEAD_FLICK | NoteKind.CRIT_TAIL_FLICK:
            if direction in {FlickDirection.UP_OMNI, FlickDirection.UP_LEFT, FlickDirection.UP_RIGHT}:
                return NoteVisualFamily.CRITICAL_FLICK_NOTE
            else:
                return NoteVisualFamily.CRITICAL_DOWN_FLICK_NOTE
        case NoteKind.NORM_TRACE | NoteKind.NORM_HEAD_TRACE | NoteKind.NORM_TAIL_TRACE:
            return NoteVisualFamily.TRACE_NOTE
        case NoteKind.CRIT_TRACE | NoteKind.CRIT_HEAD_TRACE | NoteKind.CRIT_TAIL_TRACE:
            return NoteVisualFamily.CRITICAL_TRACE_NOTE
        case NoteKind.NORM_TRACE_FLICK | NoteKind.NORM_HEAD_TRACE_FLICK | NoteKind.NORM_TAIL_TRACE_FLICK:
            if direction in {FlickDirection.UP_OMNI, FlickDirection.UP_LEFT, FlickDirection.UP_RIGHT}:
                return NoteVisualFamily.TRACE_FLICK_NOTE
            else:
                return NoteVisualFamily.TRACE_DOWN_FLICK_NOTE
        case NoteKind.CRIT_TRACE_FLICK | NoteKind.CRIT_HEAD_TRACE_FLICK | NoteKind.CRIT_TAIL_TRACE_FLICK:
            if direction in {FlickDirection.UP_OMNI, FlickDirection.UP_LEFT, FlickDirection.UP_RIGHT}:
                return NoteVisualFamily.CRITICAL_TRACE_FLICK_NOTE
            else:
                return NoteVisualFamily.CRITICAL_TRACE_DOWN_FLICK_NOTE
        case (
            NoteKind.NORM_RELEASE
            | NoteKind.NORM_HEAD_TAP
            | NoteKind.NORM_HEAD_RELEASE
            | NoteKind.NORM_TAIL_TAP
            | NoteKind.NORM_TAIL_RELEASE
        ):
            return NoteVisualFamily.SLIDE_NOTE
        case (
            NoteKind.CRIT_RELEASE
            | NoteKind.CRIT_HEAD_TAP
            | NoteKind.CRIT_HEAD_RELEASE
            | NoteKind.CRIT_TAIL_TAP
            | NoteKind.CRIT_TAIL_RELEASE
        ):
            return NoteVisualFamily.CRITICAL_SLIDE_NOTE
        case NoteKind.NORM_TICK:
            return NoteVisualFamily.NORMAL_SLIDE_TICK_NOTE
        case NoteKind.CRIT_TICK:
            return NoteVisualFamily.CRITICAL_SLIDE_TICK_NOTE
        case NoteKind.DAMAGE:
            return NoteVisualFamily.DAMAGE_NOTE
        case _:
            assert_never(kind)


def get_note_sprite_set(
    kind: NoteKind, direction: FlickDirection, style: NoteStyle = NoteStyle.DEFAULT
) -> NoteSpriteSet:
    result = +NoteSpriteSet
    if kind in {NoteKind.HIDE_TICK, NoteKind.HIDE_DAMAGE_TICK, NoteKind.ANCHOR}:
        result @= EMPTY_NOTE_SPRITE_SET
    else:
        result @= styled_note_sprites(get_note_visual_family(cast(VisibleNoteKind, kind), direction), style)
    return result


def note_family_order(kind: NoteKind) -> int:
    """Break ties within a lane, including both ends of a hold."""
    if kind in (
        NoteKind.NORM_TRACE,
        NoteKind.CRIT_TRACE,
        NoteKind.NORM_HEAD_TRACE,
        NoteKind.CRIT_HEAD_TRACE,
        NoteKind.NORM_TAIL_TRACE,
        NoteKind.CRIT_TAIL_TRACE,
    ):
        return -2 * NOTE_ORDER_STRIDE
    if kind in (
        NoteKind.NORM_TRACE_FLICK,
        NoteKind.CRIT_TRACE_FLICK,
        NoteKind.NORM_HEAD_TRACE_FLICK,
        NoteKind.CRIT_HEAD_TRACE_FLICK,
        NoteKind.NORM_TAIL_TRACE_FLICK,
        NoteKind.CRIT_TAIL_TRACE_FLICK,
    ):
        return -NOTE_ORDER_STRIDE
    return 0


def get_note_body_layer(kind: NoteKind) -> Layer:
    result = +layers.note_body
    if is_preview() and (kind == NoteKind.DAMAGE or note_family_order(kind) != 0):
        result @= layers.note_slim_body
    return result


def draw_note_body(
    sprites: BodySpriteSet,
    kind: NoteKind,
    lane: float,
    size: float,
    travel: float,
    target_time: float,
    transform: StageScreenTransform,
    note_alpha: float,
    etc: int = 0,
    *,
    held: bool = False,
    order_lane: float | None = None,
):
    if sprites.middle.id < 0 and sprites.render_type in (BodyRenderType.SLIM_FALLBACK, BodyRenderType.NORMAL_FALLBACK):
        return
    a = min(get_alpha(target_time) * note_alpha, 1.0)
    lane_start = (lane - size if order_lane is None else order_lane) + NOTE_REFERENCE_LANES / 2
    z = get_note_z(
        get_note_body_layer(kind),
        target_time,
        lane_start,
        etc,
        elevation=transform.elevation,
        held=held,
    )

    def place(q):
        return transform.transform_quad(q)

    match sprites.render_type:
        case BodyRenderType.NORMAL:
            left_layout, middle_layout, right_layout = layout_regular_note_body(lane, size, travel)
            sprites.left.draw(place(left_layout), z=z.tuple, a=a)
            sprites.middle.draw(place(middle_layout), z=z.tuple, a=a)
            sprites.right.draw(place(right_layout), z=z.tuple, a=a)
        case BodyRenderType.SLIM:
            left_layout, middle_layout, right_layout = layout_slim_note_body(lane, size, travel)
            sprites.left.draw(place(left_layout), z=z.tuple, a=a)
            sprites.middle.draw(place(middle_layout), z=z.tuple, a=a)
            sprites.right.draw(place(right_layout), z=z.tuple, a=a)
        case BodyRenderType.NORMAL_FALLBACK:
            layout = layout_regular_note_body_fallback(lane, size, travel)
            sprites.middle.draw(place(layout), z=z.tuple, a=a)
        case BodyRenderType.SLIM_FALLBACK:
            layout = layout_slim_note_body_fallback(lane, size, travel)
            sprites.middle.draw(place(layout), z=z.tuple, a=a)


def draw_note_tick(
    sprite: Sprite,
    lane: float,
    travel: float,
    target_time: float,
    transform: StageScreenTransform,
    note_alpha: float,
    etc: int = 0,
    *,
    held: bool = False,
    order_lane: float | None = None,
):
    if sprite.id < 0:
        return
    a = min(get_alpha(target_time) * note_alpha, 1.0)
    lane_start = (lane if order_lane is None else order_lane) + NOTE_REFERENCE_LANES / 2
    z = get_note_z(
        layers.note_tick,
        target_time,
        lane_start,
        etc,
        elevation=transform.elevation,
        held=held,
        icon=True,
    )
    layout = transform.transform_billboard(layout_tick(lane, travel), transformed_vec_at(lane, travel))
    sprite.draw(layout, z=z.tuple, a=a)


def draw_note_arrow(
    sprites: ArrowSpriteSet,
    kind: NoteKind,
    lane: float,
    size: float,
    travel: float,
    target_time: float,
    direction: FlickDirection,
    transform: StageScreenTransform,
    note_alpha: float,
    *,
    family_order: int = 0,
    order_lane: float | None = None,
):
    arrow_sprite = sprites.get_sprite(size, direction)
    if not arrow_sprite.is_available:
        return
    match direction:
        case _ if Options.marker_animation:
            period = 0.5
            animation_progress = (time() / period) % 1
        case FlickDirection.UP_LEFT | FlickDirection.UP_OMNI | FlickDirection.UP_RIGHT:
            animation_progress = 0.2
        case FlickDirection.DOWN_LEFT | FlickDirection.DOWN_OMNI | FlickDirection.DOWN_RIGHT:
            animation_progress = 0.8
        case _:
            assert_never(direction)
    animation_alpha = (1 - ease_in_cubic(animation_progress)) if Options.marker_animation else 1
    a = min(get_alpha(target_time) * animation_alpha * note_alpha, 1.0)
    lane_start = (lane - size if order_lane is None else order_lane) + NOTE_REFERENCE_LANES / 2
    z = get_note_z(
        get_flick_layer(kind),
        target_time,
        lane_start,
        etc=family_order + direction + 6 * (not is_critical(kind)),
        elevation=transform.elevation,
    )
    anchor = transformed_vec_at(lane, travel)
    match sprites.render_type:
        case ArrowRenderType.NORMAL:
            layout = transform.transform_billboard(
                layout_flick_arrow(lane, size, direction, travel, animation_progress), anchor
            )
            arrow_sprite.draw(layout, z=z.tuple, a=a)
        case ArrowRenderType.FALLBACK:
            layout = transform.transform_billboard(
                layout_flick_arrow_fallback(lane, size, direction, travel, animation_progress), anchor
            )
            arrow_sprite.draw(layout, z=z.tuple, a=a)


def get_flick_layer(kind: NoteKind) -> float:
    match kind:
        case (
            NoteKind.CRIT_FLICK
            | NoteKind.CRIT_HEAD_FLICK
            | NoteKind.CRIT_TAIL_FLICK
            | NoteKind.CRIT_TRACE_FLICK
            | NoteKind.CRIT_HEAD_TRACE_FLICK
            | NoteKind.CRIT_TAIL_TRACE_FLICK
        ):
            return LAYER_NOTE_ARROW_CRITICAL
        case _:
            return LAYER_NOTE_ARROW


def has_note_particles(kind: NoteKind) -> TypeIs[VisibleNoteKind]:
    return kind not in {NoteKind.HIDE_TICK, NoteKind.HIDE_DAMAGE_TICK, NoteKind.ANCHOR}


def get_note_particles(
    kind: NoteKind, direction: FlickDirection, style: NoteStyle = NoteStyle.DEFAULT
) -> NoteParticleSet:
    result = +NoteParticleSet
    if not has_note_particles(kind):
        result @= EMPTY_NOTE_PARTICLE_SET
    else:
        result @= styled_note_particles(get_note_visual_family(kind, direction), style)
    return result


class NoteEffectKind(IntEnum):
    DEFAULT = 0
    NONE = 1
    NORM_BASIC = 2
    NORM_FLICK = 3
    NORM_TRACE = 4
    NORM_TICK = 5
    CRIT_BASIC = 6
    CRIT_FLICK = 7
    CRIT_TRACE = 8
    CRIT_TICK = 9
    DAMAGE = 10


def get_note_effect_kind(kind: NoteKind, override: NoteEffectKind = NoteEffectKind.DEFAULT) -> NoteEffectKind:
    match override:
        case NoteEffectKind.DEFAULT:
            match kind:
                case (
                    NoteKind.NORM_TAP
                    | NoteKind.NORM_RELEASE
                    | NoteKind.NORM_HEAD_TAP
                    | NoteKind.NORM_HEAD_RELEASE
                    | NoteKind.NORM_TAIL_TAP
                    | NoteKind.NORM_TAIL_RELEASE
                    | NoteKind.CRIT_RELEASE
                    | NoteKind.CRIT_HEAD_TAP
                    | NoteKind.CRIT_HEAD_RELEASE
                    | NoteKind.CRIT_TAIL_TAP
                    | NoteKind.CRIT_TAIL_RELEASE
                ):
                    return NoteEffectKind.NORM_BASIC
                case (
                    NoteKind.NORM_FLICK
                    | NoteKind.NORM_TRACE_FLICK
                    | NoteKind.NORM_HEAD_FLICK
                    | NoteKind.NORM_HEAD_TRACE_FLICK
                    | NoteKind.NORM_TAIL_FLICK
                    | NoteKind.NORM_TAIL_TRACE_FLICK
                ):
                    return NoteEffectKind.NORM_FLICK
                case NoteKind.NORM_TRACE | NoteKind.NORM_HEAD_TRACE | NoteKind.NORM_TAIL_TRACE:
                    return NoteEffectKind.NORM_TRACE
                case NoteKind.NORM_TICK:
                    return NoteEffectKind.NORM_TICK
                case NoteKind.CRIT_TAP:
                    return NoteEffectKind.CRIT_BASIC
                case (
                    NoteKind.CRIT_FLICK
                    | NoteKind.CRIT_TRACE_FLICK
                    | NoteKind.CRIT_HEAD_FLICK
                    | NoteKind.CRIT_HEAD_TRACE_FLICK
                    | NoteKind.CRIT_TAIL_FLICK
                    | NoteKind.CRIT_TAIL_TRACE_FLICK
                ):
                    return NoteEffectKind.CRIT_FLICK
                case NoteKind.CRIT_TRACE | NoteKind.CRIT_HEAD_TRACE | NoteKind.CRIT_TAIL_TRACE:
                    return NoteEffectKind.CRIT_TRACE
                case NoteKind.CRIT_TICK:
                    return NoteEffectKind.CRIT_TICK
                case NoteKind.HIDE_TICK | NoteKind.HIDE_DAMAGE_TICK | NoteKind.ANCHOR:
                    return NoteEffectKind.NONE
                case NoteKind.DAMAGE:
                    return NoteEffectKind.DAMAGE
                case _:
                    assert_never(kind)
        case _:
            return override


def get_note_effect(kind: NoteEffectKind, judgment: Judgment):
    result = Effect(-1)
    assert kind != NoteEffectKind.DEFAULT, "Unexpected NoteEffectKind.DEFAULT argument to get_note_effect"
    match kind:
        case NoteEffectKind.NORM_BASIC:
            match judgment:
                case Judgment.PERFECT:
                    result @= Effects.normal_perfect
                case Judgment.GREAT:
                    result @= Effects.normal_great
                case Judgment.GOOD:
                    result @= Effects.normal_good
                case Judgment.MISS:
                    result @= Effects.normal_good
                case _:
                    assert_never(judgment)
        case NoteEffectKind.NORM_FLICK:
            match judgment:
                case Judgment.PERFECT:
                    result @= Effects.flick_perfect
                case Judgment.GREAT:
                    result @= Effects.flick_perfect
                case Judgment.GOOD:
                    result @= Effects.flick_perfect
                case Judgment.MISS:
                    result @= Effects.flick_perfect
                case _:
                    assert_never(judgment)
        case NoteEffectKind.NORM_TRACE:
            if judgment != Judgment.MISS:
                result @= first_available_effect(Effects.normal_trace, Effects.normal_perfect)
            else:
                result @= EMPTY_EFFECT
        case NoteEffectKind.NORM_TICK:
            if judgment != Judgment.MISS:
                result @= first_available_effect(Effects.normal_tick, Effects.normal_perfect)
            else:
                result @= EMPTY_EFFECT
        case NoteEffectKind.CRIT_BASIC:
            if judgment != Judgment.MISS:
                result @= first_available_effect(Effects.critical_tap, Effects.normal_perfect)
            else:
                result @= first_available_effect(Effects.critical_tap, Effects.normal_perfect)
        case NoteEffectKind.CRIT_FLICK:
            if judgment != Judgment.MISS:
                result @= first_available_effect(Effects.critical_flick, Effects.flick_perfect)
            else:
                result @= first_available_effect(Effects.critical_flick, Effects.flick_perfect)
        case NoteEffectKind.CRIT_TRACE:
            if judgment != Judgment.MISS:
                result @= first_available_effect(Effects.critical_trace, Effects.normal_perfect)
            else:
                result @= EMPTY_EFFECT
        case NoteEffectKind.CRIT_TICK:
            if judgment != Judgment.MISS:
                result @= first_available_effect(Effects.critical_tick, Effects.normal_perfect)
            else:
                result @= EMPTY_EFFECT
        case NoteEffectKind.NONE:
            result @= EMPTY_EFFECT
        case NoteEffectKind.DAMAGE:
            if judgment == Judgment.MISS:
                result @= Effects.normal_good
            else:
                result @= EMPTY_EFFECT
        case _:
            assert_never(kind)
    return result


def is_avoided_damage(kind: NoteKind, judgment: Judgment) -> bool:
    return kind == NoteKind.DAMAGE and judgment == Judgment.PERFECT


def play_note_hit_effects(
    kind: NoteKind,
    effect_kind: NoteEffectKind,
    lane: float,
    size: float,
    direction: FlickDirection,
    judgment: Judgment,
    y_offset: float = 0.0,
    pivot_lane: float = 0.0,
    half_offset: bool = False,
    slot_effect_group_id: float = 0.0,
    single_line: bool = False,
    lane_particles: bool = True,
    *,
    stage: NoteStageParams,
    style: NoteStyle = NoteStyle.DEFAULT,
    aura_limit: int = 12,
):
    # Damage with overridden sfx can play, so this goes before the damage check
    sfx = get_note_effect(effect_kind, judgment)
    if Options.sfx_enabled and not Options.auto_sfx and not is_watch() and sfx.is_available:
        sfx.play(SFX_DISTANCE)
    if is_avoided_damage(kind, judgment):
        return
    transform = stage.screen_transform(current_layout_transform())
    if Options.note_effect_enabled or Options.lane_effect_enabled:
        if is_tutorial():
            handle_note_particles(
                kind,
                effect_kind,
                lane,
                size,
                direction,
                judgment,
                y_offset=y_offset,
                pivot_lane=pivot_lane,
                half_offset=half_offset,
                managed=False,
                lane_particles=lane_particles,
                transform=transform,
                style=style,
                aura_limit=aura_limit,
            )
        elif not is_watch():
            schedule_note_particles(
                kind,
                effect_kind,
                lane,
                size,
                time(),
                direction,
                judgment,
                y_offset=y_offset,
                pivot_lane=pivot_lane,
                half_offset=half_offset,
                group_id=slot_effect_group_id,
                lane_particles=lane_particles,
                transform=transform,
                style=style,
                aura_limit=aura_limit,
            )
    if Options.slot_effect_enabled and not is_watch():
        schedule_note_slot_effects(
            kind,
            lane,
            size,
            time(),
            direction,
            judgment,
            y_offset=y_offset,
            pivot_lane=pivot_lane,
            half_offset=half_offset,
            group_id=slot_effect_group_id,
            single_line=single_line,
            stage=stage,
            style=style,
            aura_limit=aura_limit,
        )


def iter_note_particle_pages(
    kind: NoteKind,
    direction: FlickDirection,
    judgment: Judgment,
    size: float,
    lane_particles: bool,
    style: NoteStyle,
):
    particles = get_note_particles(kind, direction, style)
    # Bounds include fractional/pivot alignment; each page jumps to its own lanes.
    slot_count = min(256, ceil(2 * size) + 1)
    for component in range(6):
        count = 0
        if Options.note_effect_enabled:
            if component == 0:
                particle = particles.get_linear(judgment)
                if particle.is_available:
                    count = 1
            elif component == 1:
                particle = particles.get_circular(judgment)
                if particle.is_available:
                    count = 1
            elif (component == 2 and particles.directional.is_available) or (
                component == 3 and particles.tick.is_available
            ):
                count = 1
            elif component == 4 and particles.get_slot_linear(judgment).is_available:
                count = slot_count
        if (
            component == 5
            and Options.lane_effect_enabled
            and lane_particles
            and (particles.lane.is_available or particles.lane_basic.is_available)
        ):
            count = min(256, ceil(2 * size) + 2)
        for page_index in range((count + PARTICLE_PAGE_SIZE - 1) // PARTICLE_PAGE_SIZE):
            yield component, page_index


def schedule_note_particles(
    kind: NoteKind,
    effect_kind: NoteEffectKind,
    lane: float,
    size: float,
    target_time: float,
    direction: FlickDirection,
    judgment: Judgment,
    y_offset: float = 0.0,
    pivot_lane: float = 0.0,
    half_offset: bool = False,
    group_id: float = 0.0,
    lane_particles: bool = True,
    *,
    transform: StageScreenTransform,
    style: NoteStyle = NoteStyle.DEFAULT,
    aura_limit: int = 12,
):
    if is_tutorial():
        return
    if kind == NoteKind.DAMAGE and judgment == Judgment.PERFECT:
        return
    if size <= 0:
        return
    for component, page_index in iter_note_particle_pages(kind, direction, judgment, size, lane_particles, style):
        get_archetype_by_name(archetype_names.PARTICLE_MANAGER).spawn(
            kind=kind,
            effect_kind=effect_kind,
            lane=lane,
            size=size,
            direction=direction,
            judgment=judgment,
            y_offset=y_offset,
            pivot_lane=pivot_lane,
            half_offset=half_offset,
            target_time=target_time,
            aura_limit=aura_limit,
            lane_particles=lane_particles,
            transform=transform,
            style=style,
            component=component,
            page_index=page_index,
        )


def flick_particle_angle(kind: NoteKind, direction: FlickDirection, version: Version) -> float:
    if direction in (FlickDirection.UP_OMNI, FlickDirection.DOWN_OMNI):
        return 0.0
    # Only V1 critical flicks use the wider rotation.
    degree = 15.0
    if version == Version.v1 and kind in (
        NoteKind.CRIT_FLICK,
        NoteKind.CRIT_HEAD_FLICK,
        NoteKind.CRIT_TAIL_FLICK,
        NoteKind.CRIT_TRACE_FLICK,
        NoteKind.CRIT_HEAD_TRACE_FLICK,
        NoteKind.CRIT_TAIL_TRACE_FLICK,
    ):
        degree = 40.0
    return degree if direction in (FlickDirection.UP_LEFT, FlickDirection.DOWN_RIGHT) else -degree


def handle_note_particles(
    kind: NoteKind,
    effect_kind: NoteEffectKind,
    lane: float,
    size: float,
    direction: FlickDirection,
    judgment: Judgment,
    y_offset: float = 0.0,
    pivot_lane: float = 0.0,
    half_offset: bool = False,
    managed: bool = True,
    group_id: float = 0.0,
    lane_particles: bool = True,
    transform: StageScreenTransform = IDENTITY_STAGE_SCREEN_TRANSFORM,
    style: NoteStyle = NoteStyle.DEFAULT,
    component: int = -1,
    page_index: int = 0,
    page: ParticlePage | None = None,
    aura_limit: int = 12,
):
    if size <= 0 or not has_note_particles(kind):
        return

    def place(q):
        return transform.transform_quad(q)

    if kind == NoteKind.DAMAGE and judgment == Judgment.PERFECT:
        # An avoided damage note (perfect) plays no particles.
        return

    def billboard(q, anchor_lane: float = lane, anchor_offset: float = y_offset):
        return transform.transform_billboard(q, transformed_vec_at(anchor_lane, approach(1 - anchor_offset)))

    particles = get_note_particles(kind, direction, style)
    speed = Options.effect_animation_speed
    first_slot = page_index * PARTICLE_PAGE_SIZE
    slot_count = PARTICLE_PAGE_SIZE if component >= 0 else 256
    pool_family = note_effect_pool_family(get_note_visual_family(kind, direction), judgment)
    if Options.note_effect_enabled:
        linear_particle = particles.get_linear(judgment)
        if component in (-1, 0) and linear_particle.is_available:
            pool_id = note_particle_pool(pool_family, 0)
            emit_particle(
                linear_particle,
                billboard(layout_linear_effect(lane, shear=0, y_offset=y_offset)),
                0.5 / speed,
                pool_id,
                lane,
                managed,
                page,
                aura_limit=aura_limit,
            )
        circular_particle = particles.get_circular(judgment)
        if component in (-1, 1) and circular_particle.is_available:
            emit_particle(
                circular_particle,
                place(layout_circular_effect(lane, w=1.75, h=1.05, y_offset=y_offset)),
                0.6 / speed,
                note_particle_pool(pool_family, 1),
                lane,
                managed,
                page,
                aura_limit=aura_limit,
            )
        if component in (-1, 2) and particles.directional.is_available:
            shear = flick_particle_angle(kind, direction, LevelConfig.particle_version)
            emit_particle(
                particles.directional,
                billboard(layout_rotated2_linear_effect(lane, degree=shear, y_offset=y_offset)),
                0.32 / speed,
                note_particle_pool(pool_family, 2),
                0.0,
                managed,
                page,
                aura_limit=aura_limit,
            )
        if component in (-1, 3) and particles.tick.is_available:
            emit_particle(
                particles.tick,
                billboard(layout_tick_effect(lane, y_offset=y_offset)),
                0.6 / speed,
                note_particle_pool(pool_family, 3),
                0.0,
                managed,
                page,
                aura_limit=aura_limit,
            )
        slot_linear_particle = particles.get_slot_linear(judgment)
        if component in (-1, 4) and slot_linear_particle.is_available:
            for slot_lane in _iter_bundled_slot_lanes(
                lane, size, pivot_lane=pivot_lane, half_offset=half_offset, first=first_slot, count=slot_count
            ):
                layout = billboard(layout_linear_effect(slot_lane, shear=0, y_offset=y_offset), slot_lane)
                emit_particle(
                    slot_linear_particle,
                    layout,
                    0.5 / speed,
                    note_particle_pool(pool_family, 4),
                    slot_lane,
                    managed,
                    page,
                    aura_limit=aura_limit,
                )
    if component in (-1, 5) and Options.lane_effect_enabled and lane_particles:
        lane_y_offset = (
            y_offset if kind in {NoteKind.CRIT_FLICK, NoteKind.CRIT_HEAD_FLICK, NoteKind.CRIT_TAIL_FLICK} else 0.0
        )
        extend_down = kind not in {
            NoteKind.CRIT_FLICK,
            NoteKind.CRIT_HEAD_FLICK,
            NoteKind.CRIT_TAIL_FLICK,
            NoteKind.CRIT_TRACE_FLICK,
            NoteKind.CRIT_HEAD_TRACE_FLICK,
            NoteKind.CRIT_TAIL_TRACE_FLICK,
        }
        if particles.lane.is_available:
            _emit_lane_particles(
                particles.lane,
                lane,
                size,
                lane_y_offset,
                1 / speed,
                note_particle_pool(pool_family, 5),
                managed,
                transform,
                extend_down=extend_down,
                compensate_overshoot=True,
                first=first_slot,
                count=slot_count,
                page=page,
            )
        elif particles.lane_basic.is_available:
            _emit_lane_particles(
                particles.lane_basic,
                lane,
                size,
                lane_y_offset,
                0.3 / speed,
                note_particle_pool(pool_family, 5),
                managed,
                transform,
                extend_down=extend_down,
                compensate_overshoot=False,
                first=first_slot,
                count=slot_count,
                page=page,
            )


def _iter_bundled_slot_lanes(
    lane: float,
    size: float,
    pivot_lane: float = 0.0,
    half_offset: bool = False,
    first: int = 0,
    count: int = 256,
):
    shift = pivot_lane + (0 if half_offset else 0.5) - 0.5
    start = max(floor(lane - shift - size + 1e-6), ceil(-127 - 0.5 - shift))
    end = min(ceil(lane - shift + size - 1e-6), floor(127 - 0.5 - shift) + 1)
    for i in range(start + first, min(end, start + first + count)):
        yield i + 0.5 + shift


def _emit_lane_particles(
    particle,
    center_lane: float,
    size: float,
    y_offset: float,
    duration: float,
    pool_id: int,
    managed: bool,
    transform: StageScreenTransform,
    *,
    extend_down: bool,
    compensate_overshoot: bool,
    first: int = 0,
    count: int = 256,
    page: ParticlePage | None = None,
):
    if size <= 0:
        return
    start = max(floor(center_lane - size), -127)
    end = min(ceil(center_lane + size), 127)
    for i in range(start + first, min(end, start + first + count)):
        left = max(i, center_lane - size)
        right = min(i + 1, center_lane + size)
        layout = transform.transform_quad(
            layout_particle_lane(
                (left + right) / 2,
                (right - left) / 2,
                y_offset=y_offset,
                extend_down=extend_down,
                compensate_overshoot=compensate_overshoot,
            )
        )
        emit_particle(particle, layout, duration, pool_id, i + 0.5, managed, page)


def get_note_haptic_feedback(kind: NoteKind, judgment: Judgment) -> HapticType:
    if judgment == Judgment.MISS and Options.vibrate_mode in {VibrateMode.MISS, VibrateMode.MISS_AND_GOOD}:
        return HapticType.LONG
    if judgment == Judgment.GOOD and Options.vibrate_mode in {VibrateMode.MISS_AND_GOOD}:
        return HapticType.LONG
    if not Options.tap_haptics_enabled or judgment not in {Judgment.PERFECT, Judgment.GREAT}:
        return HapticType.NONE
    match kind:
        case (
            NoteKind.NORM_FLICK
            | NoteKind.CRIT_FLICK
            | NoteKind.NORM_HEAD_FLICK
            | NoteKind.CRIT_HEAD_FLICK
            | NoteKind.NORM_TAIL_FLICK
            | NoteKind.CRIT_TAIL_FLICK
        ):
            return HapticType.HEAVY
        case (
            NoteKind.NORM_TAP
            | NoteKind.NORM_HEAD_TAP
            | NoteKind.NORM_TAIL_TAP
            | NoteKind.CRIT_TAP
            | NoteKind.CRIT_HEAD_TAP
            | NoteKind.CRIT_TAIL_TAP
            | NoteKind.NORM_RELEASE
            | NoteKind.CRIT_RELEASE
            | NoteKind.NORM_HEAD_RELEASE
            | NoteKind.CRIT_HEAD_RELEASE
            | NoteKind.NORM_TAIL_RELEASE
            | NoteKind.CRIT_TAIL_RELEASE
        ):
            return HapticType.MEDIUM
        case (
            NoteKind.NORM_TRACE
            | NoteKind.CRIT_TRACE
            | NoteKind.NORM_TRACE_FLICK
            | NoteKind.CRIT_TRACE_FLICK
            | NoteKind.NORM_HEAD_TRACE
            | NoteKind.CRIT_HEAD_TRACE
            | NoteKind.NORM_TAIL_TRACE
            | NoteKind.CRIT_TAIL_TRACE
            | NoteKind.NORM_HEAD_TRACE_FLICK
            | NoteKind.CRIT_HEAD_TRACE_FLICK
            | NoteKind.NORM_TAIL_TRACE_FLICK
            | NoteKind.CRIT_TAIL_TRACE_FLICK
            | NoteKind.NORM_TICK
            | NoteKind.CRIT_TICK
        ):
            return HapticType.LIGHT
        case _:
            return HapticType.NONE


def schedule_note_auto_sfx(kind: NoteEffectKind, target_time: float, accuracy: float = 0):
    if not Options.sfx_enabled:
        return
    if not Options.auto_sfx:
        return
    sfx = get_note_effect(kind, Judgment.PERFECT)
    if sfx.is_available:
        sfx.schedule(target_time, SFX_DISTANCE)


def schedule_note_sfx(kind: NoteEffectKind, judgment: Judgment, target_time: float):
    if not Options.sfx_enabled:
        return
    sfx = get_note_effect(kind, judgment)
    if sfx.is_available:
        sfx.schedule(target_time, SFX_DISTANCE)


def schedule_note_slot_effects(
    kind: NoteKind,
    lane: float,
    size: float,
    target_time: float,
    direction: FlickDirection,
    judgment: Judgment = Judgment.PERFECT,
    y_offset: float = 0.0,
    pivot_lane: float = 0.0,
    half_offset: bool = False,
    group_id: float = 0.0,
    single_line: bool = False,
    *,
    stage: NoteStageParams,
    style: NoteStyle = NoteStyle.DEFAULT,
    aura_limit: int = 12,
):
    if is_tutorial():
        return
    if not Options.slot_effect_enabled:
        return
    if not has_note_particles(kind):
        return
    pool_id = note_effect_pool_family(get_note_visual_family(kind, direction), judgment)
    sprite_set = get_note_sprite_set(kind, direction, style)
    e = 1e-6
    slot_sprite = sprite_set.slot
    if slot_sprite.is_available and not single_line and size > 0:
        # Same lane assignment as iter_slot_lanes: slots at i + 0.5 + shift for i in [left, right).
        shift = pivot_lane + (0.0 if half_offset else 0.5) - 0.5
        left = floor(lane - shift - size + e)
        right = ceil(lane - shift + size - e)
        if right > left:
            get_archetype_by_name(archetype_names.SLOT_EFFECT).spawn(
                sprite=slot_sprite,
                start_time=target_time,
                left=left,
                right=right,
                shift=shift,
                bounds=Interval(lane - size, lane + size),
                y_offset=y_offset,
                group_id=group_id,
                pool_id=pool_id + 13 * aura_limit,
                stage=stage,
            )
    slot_glow_sprite = sprite_set.slot_glow.get_sprite(judgment)
    if slot_glow_sprite.is_available and size > 0:
        shift = pivot_lane + (0.0 if half_offset else 0.5) - 0.5
        left = floor(lane - shift - size + e)
        right = ceil(lane - shift + size - e)
        if right > left:
            get_archetype_by_name(archetype_names.SLOT_GLOW_EFFECT).spawn(
                sprite=slot_glow_sprite,
                start_time=target_time,
                left=left,
                right=right,
                shift=shift,
                bounds=Interval(lane - size, lane + size),
                y_offset=y_offset,
                group_id=group_id,
                pool_id=pool_id + 13 * aura_limit,
                stage=stage,
            )


def draw_tutorial_note_slot_effects(
    kind: NoteKind,
    lane: float,
    size: float,
    start_time: float,
    direction: FlickDirection,
    pivot_lane: float = 0.0,
    half_offset: bool = False,
    single_line: bool = False,
    style: NoteStyle = NoteStyle.DEFAULT,
):
    sprite_set = get_note_sprite_set(kind, direction, style)
    slot_sprite = sprite_set.slot
    if (
        slot_sprite.is_available
        and not single_line
        and time() < start_time + SLOT_EFFECT_DURATION / Options.effect_animation_speed
    ):
        for slot_lane in iter_slot_lanes(lane, size, pivot_lane=pivot_lane, half_offset=half_offset):
            draw_slot_effect(
                sprite=slot_sprite,
                start_time=start_time,
                end_time=start_time + SLOT_EFFECT_DURATION / Options.effect_animation_speed,
                lane=slot_lane,
                transform=IDENTITY_STAGE_SCREEN_TRANSFORM,
            )
    slot_glow_sprite = sprite_set.slot_glow.perfect
    if (
        slot_glow_sprite.is_available
        and time() < start_time + SLOT_GLOW_EFFECT_DURATION / Options.effect_animation_speed
    ):
        draw_slot_glow_effect(
            sprite=slot_glow_sprite,
            start_time=start_time,
            end_time=start_time + SLOT_GLOW_EFFECT_DURATION / Options.effect_animation_speed,
            lane=lane,
            size=size,
            transform=IDENTITY_STAGE_SCREEN_TRANSFORM,
        )


def damage_tick_input_start_beat(beat: float) -> float:
    """The last 0.5-beat grid point strictly before the given beat (e.g. 15 -> 14.5, 14.1 -> 14.0)."""
    return (ceil(beat * 2 - 1e-6) - 1) / 2


INSTANT_HITBOX_DRAW_WINDOW = 0.050
DAMAGE_HITBOX_ACTIVE_WINDOW = 1 / 60


def hitbox_draw_start(kind: NoteKind, input_start_time: float, target_time: float) -> float:
    if kind == NoteKind.DAMAGE:
        return target_time - INSTANT_HITBOX_DRAW_WINDOW
    return input_start_time


def hitbox_draw_alpha(kind: NoteKind, draw_start: float, target_time: float, current_time: float) -> float:
    if kind == NoteKind.HIDE_DAMAGE_TICK:
        return 1.0
    return unlerp_clamped(draw_start, target_time, current_time)


def get_note_window(kind: NoteKind, is_connector_tick: bool) -> SekaiWindow:
    result = +SekaiWindow
    match kind:
        case NoteKind.NORM_TAP | NoteKind.NORM_HEAD_TAP | NoteKind.NORM_TAIL_TAP:
            result @= TAP_NORMAL_WINDOW
        case NoteKind.CRIT_TAP | NoteKind.CRIT_HEAD_TAP | NoteKind.CRIT_TAIL_TAP:
            result @= TAP_CRITICAL_WINDOW
        case NoteKind.NORM_FLICK | NoteKind.NORM_HEAD_FLICK:
            result @= FLICK_NORMAL_WINDOW
        case NoteKind.CRIT_FLICK | NoteKind.CRIT_HEAD_FLICK:
            result @= FLICK_CRITICAL_WINDOW
        case NoteKind.NORM_TAIL_FLICK:
            result @= SLIDE_END_FLICK_NORMAL_WINDOW
        case NoteKind.CRIT_TAIL_FLICK:
            result @= SLIDE_END_FLICK_CRITICAL_WINDOW
        case NoteKind.NORM_TRACE | NoteKind.NORM_HEAD_TRACE:
            result @= TRACE_NORMAL_WINDOW
        case NoteKind.CRIT_TRACE | NoteKind.CRIT_HEAD_TRACE:
            result @= TRACE_CRITICAL_WINDOW
        case NoteKind.NORM_TRACE_FLICK | NoteKind.NORM_HEAD_TRACE_FLICK | NoteKind.NORM_TAIL_TRACE_FLICK:
            result @= TRACE_FLICK_NORMAL_WINDOW
        case NoteKind.CRIT_TRACE_FLICK | NoteKind.CRIT_HEAD_TRACE_FLICK | NoteKind.CRIT_TAIL_TRACE_FLICK:
            result @= TRACE_FLICK_CRITICAL_WINDOW
        case NoteKind.NORM_RELEASE | NoteKind.NORM_HEAD_RELEASE | NoteKind.NORM_TAIL_RELEASE:
            result @= SLIDE_END_NORMAL_WINDOW
        case NoteKind.CRIT_RELEASE | NoteKind.CRIT_HEAD_RELEASE | NoteKind.CRIT_TAIL_RELEASE:
            result @= SLIDE_END_CRITICAL_WINDOW
        case NoteKind.NORM_TAIL_TRACE:
            result @= SLIDE_END_TRACE_NORMAL_WINDOW
        case NoteKind.CRIT_TAIL_TRACE:
            result @= SLIDE_END_TRACE_CRITICAL_WINDOW
        case NoteKind.NORM_TAIL_TRACE_FLICK:
            result @= TRACE_FLICK_NORMAL_WINDOW
        case NoteKind.CRIT_TAIL_TRACE_FLICK:
            result @= TRACE_FLICK_CRITICAL_WINDOW
        case NoteKind.NORM_TICK | NoteKind.CRIT_TICK | NoteKind.HIDE_TICK:
            if is_connector_tick:
                result @= EMPTY_JUDGMENT_WINDOW
            else:
                result @= SLIDE_TICK_JUDGMENT_WINDOW
        case NoteKind.ANCHOR | NoteKind.DAMAGE | NoteKind.HIDE_DAMAGE_TICK:
            result @= EMPTY_JUDGMENT_WINDOW
        case _:
            assert_never(kind)
    return result


def get_note_input_window(kind: NoteKind, is_connector_tick: bool) -> SekaiWindow:
    result = +SekaiWindow
    if kind == NoteKind.NORM_TAIL_TRACE_FLICK:
        result @= SLIDE_END_FLICK_NORMAL_WINDOW
    elif kind == NoteKind.CRIT_TAIL_TRACE_FLICK:
        result @= SLIDE_END_FLICK_CRITICAL_WINDOW
    else:
        result @= get_note_window(kind, is_connector_tick)
    return result


def get_note_bucket(kind: NoteKind) -> Bucket:
    result = Bucket(-1)
    match kind:
        case NoteKind.NORM_TAP:
            result @= Buckets.normal_tap
        case NoteKind.CRIT_TAP:
            result @= Buckets.critical_tap
        case NoteKind.NORM_FLICK:
            result @= Buckets.normal_flick
        case NoteKind.CRIT_FLICK:
            result @= Buckets.critical_flick
        case NoteKind.NORM_TRACE:
            result @= Buckets.normal_trace
        case NoteKind.CRIT_TRACE:
            result @= Buckets.critical_trace
        case NoteKind.NORM_TRACE_FLICK:
            result @= Buckets.normal_trace_flick
        case NoteKind.CRIT_TRACE_FLICK:
            result @= Buckets.critical_trace_flick
        case NoteKind.NORM_HEAD_TAP:
            result @= Buckets.normal_head_tap
        case NoteKind.CRIT_HEAD_TAP:
            result @= Buckets.critical_head_tap
        case NoteKind.NORM_HEAD_FLICK:
            result @= Buckets.normal_head_flick
        case NoteKind.CRIT_HEAD_FLICK:
            result @= Buckets.critical_head_flick
        case NoteKind.NORM_HEAD_TRACE:
            result @= Buckets.normal_head_trace
        case NoteKind.CRIT_HEAD_TRACE:
            result @= Buckets.critical_head_trace
        case NoteKind.NORM_HEAD_TRACE_FLICK:
            result @= Buckets.normal_head_trace_flick
        case NoteKind.CRIT_HEAD_TRACE_FLICK:
            result @= Buckets.critical_head_trace_flick
        case NoteKind.NORM_TAIL_FLICK:
            result @= Buckets.normal_tail_flick
        case NoteKind.CRIT_TAIL_FLICK:
            result @= Buckets.critical_tail_flick
        case NoteKind.NORM_TAIL_TRACE:
            result @= Buckets.normal_tail_trace
        case NoteKind.CRIT_TAIL_TRACE:
            result @= Buckets.critical_tail_trace
        case NoteKind.NORM_TAIL_TRACE_FLICK:
            result @= Buckets.normal_tail_trace_flick
        case NoteKind.CRIT_TAIL_TRACE_FLICK:
            result @= Buckets.critical_tail_trace_flick
        case NoteKind.NORM_TAIL_RELEASE:
            result @= Buckets.normal_tail_release
        case NoteKind.CRIT_TAIL_RELEASE:
            result @= Buckets.critical_tail_release
        case (
            NoteKind.NORM_RELEASE
            | NoteKind.CRIT_RELEASE
            | NoteKind.NORM_HEAD_RELEASE
            | NoteKind.CRIT_HEAD_RELEASE
            | NoteKind.NORM_TAIL_TAP
            | NoteKind.CRIT_TAIL_TAP
            | NoteKind.NORM_TICK
            | NoteKind.CRIT_TICK
            | NoteKind.HIDE_TICK
            | NoteKind.ANCHOR
            | NoteKind.DAMAGE
            | NoteKind.HIDE_DAMAGE_TICK
        ):
            result @= Bucket(-1)
        case _:
            assert_never(kind)
    return result


def get_leniency(kind: NoteKind) -> float:
    if kind in {NoteKind.DAMAGE, NoteKind.HIDE_DAMAGE_TICK}:
        return 0.0
    if kind in {
        NoteKind.NORM_TAP,
        NoteKind.CRIT_TAP,
        NoteKind.NORM_TAIL_TAP,
        NoteKind.CRIT_TAIL_TAP,
        NoteKind.NORM_RELEASE,
        NoteKind.CRIT_RELEASE,
        NoteKind.NORM_TAIL_RELEASE,
        NoteKind.CRIT_TAIL_RELEASE,
        NoteKind.NORM_TRACE,
        NoteKind.CRIT_TRACE,
        NoteKind.NORM_TAIL_TRACE,
        NoteKind.CRIT_TAIL_TRACE,
    }:
        return 0.75
    # For notes without input, this value doesn't matter
    return 1.0


def hitbox_height_limit(kind: NoteKind, direction: FlickDirection) -> float:
    return 3.5 / 1.19


def has_tap_input(kind: NoteKind) -> bool:
    return kind in {
        NoteKind.NORM_TAP,
        NoteKind.CRIT_TAP,
        NoteKind.NORM_FLICK,
        NoteKind.CRIT_FLICK,
        NoteKind.NORM_HEAD_TAP,
        NoteKind.CRIT_HEAD_TAP,
        NoteKind.NORM_HEAD_FLICK,
        NoteKind.CRIT_HEAD_FLICK,
        NoteKind.NORM_TAIL_TAP,
        NoteKind.CRIT_TAIL_TAP,
        NoteKind.NORM_TAIL_FLICK,
        NoteKind.CRIT_TAIL_FLICK,
    }


def has_release_input(kind: NoteKind) -> bool:
    return kind in {
        NoteKind.NORM_RELEASE,
        NoteKind.CRIT_RELEASE,
        NoteKind.NORM_HEAD_RELEASE,
        NoteKind.CRIT_HEAD_RELEASE,
        NoteKind.NORM_TAIL_RELEASE,
        NoteKind.CRIT_TAIL_RELEASE,
    }


def is_head(kind: NoteKind) -> bool:
    return kind in {
        NoteKind.NORM_HEAD_TAP,
        NoteKind.CRIT_HEAD_TAP,
        NoteKind.NORM_HEAD_FLICK,
        NoteKind.CRIT_HEAD_FLICK,
        NoteKind.NORM_HEAD_TRACE,
        NoteKind.CRIT_HEAD_TRACE,
        NoteKind.NORM_HEAD_TRACE_FLICK,
        NoteKind.CRIT_HEAD_TRACE_FLICK,
        NoteKind.NORM_HEAD_RELEASE,
        NoteKind.CRIT_HEAD_RELEASE,
    }


def is_critical(kind: NoteKind) -> bool:
    return kind in {
        NoteKind.CRIT_TAP,
        NoteKind.CRIT_FLICK,
        NoteKind.CRIT_TRACE,
        NoteKind.CRIT_TRACE_FLICK,
        NoteKind.CRIT_RELEASE,
        NoteKind.CRIT_HEAD_TAP,
        NoteKind.CRIT_HEAD_FLICK,
        NoteKind.CRIT_HEAD_TRACE,
        NoteKind.CRIT_HEAD_TRACE_FLICK,
        NoteKind.CRIT_HEAD_RELEASE,
        NoteKind.CRIT_TAIL_TAP,
        NoteKind.CRIT_TAIL_FLICK,
        NoteKind.CRIT_TAIL_TRACE,
        NoteKind.CRIT_TAIL_TRACE_FLICK,
        NoteKind.CRIT_TAIL_RELEASE,
        NoteKind.CRIT_TICK,
    }


HITBOX_DEBUG_BORDER_THICKNESS = 0.01
HITBOX_DEBUG_END_HALF_HEIGHT = 0.05
HITBOX_DEBUG_END_WIDTH = 0.04
HITBOX_DEBUG_DOT_HALF = 0.012
HITBOX_DEBUG_TRIANGLE_HEIGHT = 0.2
HITBOX_DEBUG_APEX_HALF = 0.012


def draw_hitbox_line(sprite: Sprite, p1: Vec2, p2: Vec2, thickness: float, z: ZIndexes, a: float):
    ortho = (p2 - p1).orthogonal().normalize_or_zero() * (thickness / 2)
    sprite.draw(
        Quad(
            bl=p1 - ortho,
            br=p2 - ortho,
            tr=p2 + ortho,
            tl=p1 + ortho,
        ),
        z=z.tuple,
        a=a,
    )


def draw_hitbox_marker(
    l: Vec2,
    r: Vec2,
    main_sprite: Sprite,
    dot_sprite: Sprite,
    z: ZIndexes,
    z_dot: ZIndexes,
    a: float,
):
    t = HITBOX_DEBUG_BORDER_THICKNESS
    end_h = HITBOX_DEBUG_END_HALF_HEIGHT
    end_w = HITBOX_DEBUG_END_WIDTH
    dot = HITBOX_DEBUG_DOT_HALF
    axis = (r - l).normalize_or_zero()
    ortho = axis.orthogonal()
    li = l + axis * end_w
    ri = r - axis * end_w
    main_sprite.draw(
        Quad(
            bl=li - ortho * t,
            tl=li + ortho * t,
            tr=ri + ortho * t,
            br=ri - ortho * t,
        ),
        z=z.tuple,
        a=a,
    )
    main_sprite.draw(
        Quad(
            bl=l - ortho * end_h,
            tl=l + ortho * end_h,
            tr=li + ortho * t,
            br=li - ortho * t,
        ),
        z=z.tuple,
        a=a,
    )
    main_sprite.draw(
        Quad(
            bl=ri - ortho * t,
            tl=ri + ortho * t,
            tr=r + ortho * end_h,
            br=r - ortho * end_h,
        ),
        z=z.tuple,
        a=a,
    )
    dot_sprite.draw(
        Quad(
            bl=l - ortho * dot,
            tl=l + ortho * dot,
            tr=l + axis * (2 * dot) + ortho * dot,
            br=l + axis * (2 * dot) - ortho * dot,
        ),
        z=z_dot.tuple,
        a=a,
    )
    dot_sprite.draw(
        Quad(
            bl=r - axis * (2 * dot) - ortho * dot,
            tl=r - axis * (2 * dot) + ortho * dot,
            tr=r + ortho * dot,
            br=r - ortho * dot,
        ),
        z=z_dot.tuple,
        a=a,
    )


def get_hitbox_bounds_sprite(kind: NoteKind, time_to_target: float) -> Sprite:
    result = +Sprite
    if kind == NoteKind.DAMAGE:
        if time_to_target > DAMAGE_HITBOX_ACTIVE_WINDOW:
            result @= ActiveSkin.guide_neutral
        else:
            result @= ActiveSkin.guide_green
    elif kind == NoteKind.HIDE_DAMAGE_TICK:
        result @= ActiveSkin.guide_green
    else:
        result @= ActiveSkin.guide_blue
    return result


def get_hitbox_target_sprite(kind: NoteKind) -> Sprite:
    result = +Sprite
    if kind in {NoteKind.DAMAGE, NoteKind.HIDE_DAMAGE_TICK}:
        result @= ActiveSkin.guide_yellow
    else:
        result @= ActiveSkin.guide_red
    return result


def draw_hitbox_bounds_overlay(bounds: Quad, sprite: Sprite, alpha: float):
    t = HITBOX_DEBUG_BORDER_THICKNESS
    a = alpha
    z_bounds = get_z_alt(layers.overlay, 0)
    draw_hitbox_line(sprite, bounds.tl, bounds.tr, t, z_bounds, a)
    draw_hitbox_line(sprite, bounds.bl, bounds.br, t, z_bounds, a)
    draw_hitbox_line(sprite, bounds.tl, bounds.bl, t, z_bounds, a)
    draw_hitbox_line(sprite, bounds.tr, bounds.br, t, z_bounds, a)
    draw_hitbox_line(sprite, bounds.tl, bounds.br, t, z_bounds, a)
    draw_hitbox_line(sprite, bounds.tr, bounds.bl, t, z_bounds, a)


def draw_connector_hitbox_overlay(bounds: Quad, alpha: float):
    draw_hitbox_bounds_overlay(bounds, ActiveSkin.guide_blue, alpha)


def draw_hitbox_overlay(hitbox: Hitbox, kind: NoteKind, alpha: float, *, time_to_target: float):
    t = HITBOX_DEBUG_BORDER_THICKNESS
    a = alpha
    z_triangle = get_z_alt(layers.overlay, 1)
    z_apex = get_z_alt(layers.overlay, 2)
    z_target = get_z_alt(layers.overlay, 3)
    z_target_dot = get_z_alt(layers.overlay, 4)

    draw_hitbox_bounds_overlay(hitbox.bounds, get_hitbox_bounds_sprite(kind, time_to_target), alpha)

    if has_tap_input(kind) or has_release_input(kind):
        target_sprite = get_hitbox_target_sprite(kind)
        l = hitbox.target.l
        r = hitbox.target.r
        axis = (r - l).normalize_or_zero()
        ortho = axis.orthogonal()
        apex_half = HITBOX_DEBUG_APEX_HALF
        target_apex = (l + r) / 2 + ortho * HITBOX_DEBUG_TRIANGLE_HEIGHT
        draw_hitbox_line(
            target_sprite,
            l,
            target_apex,
            t,
            z_triangle,
            a,
        )
        draw_hitbox_line(
            target_sprite,
            r,
            target_apex,
            t,
            z_triangle,
            a,
        )
        target_sprite.draw(
            Quad(
                bl=target_apex - axis * apex_half - ortho * apex_half,
                tl=target_apex - axis * apex_half + ortho * apex_half,
                tr=target_apex + axis * apex_half + ortho * apex_half,
                br=target_apex + axis * apex_half - ortho * apex_half,
            ),
            z=z_apex.tuple,
            a=a,
        )
        draw_hitbox_marker(
            l=l,
            r=r,
            main_sprite=target_sprite,
            dot_sprite=ActiveSkin.guide_black,
            z=z_target,
            z_dot=z_target_dot,
            a=a,
        )
