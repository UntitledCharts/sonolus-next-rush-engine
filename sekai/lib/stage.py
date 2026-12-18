from __future__ import annotations

from collections.abc import Callable
from enum import IntEnum
from math import ceil, floor, inf
from typing import Protocol, Self, assert_never, cast

from sonolus.script import runtime
from sonolus.script.archetype import EntityRef, get_archetype_by_name
from sonolus.script.array import Dim
from sonolus.script.containers import VarArray
from sonolus.script.interval import Interval, clamp, lerp
from sonolus.script.quad import Quad, QuadLike, Rect
from sonolus.script.record import Record
from sonolus.script.sprite import Sprite
from sonolus.script.values import alloc
from sonolus.script.vec import Vec2

from sekai.lib import archetype_names
from sekai.lib.baseevent import get_event_as, next_event_time_in_list, query_event_list
from sekai.lib.ease import EaseType, eased_range, event_progress, is_in_step_ease
from sekai.lib.effect import SFX_DISTANCE, Effects
from sekai.lib.layer import ZIndexes, get_z, get_z_alt, layers
from sekai.lib.layout import (
    IDENTITY_STAGE_SCREEN_TRANSFORM,
    TEST_ASPECT_SCALE,
    DynamicLayout,
    Hitbox,
    Layout,
    LayoutTransform,
    StageRotationCenter,
    StageScreenTransform,
    StageTransform,
    StageTransformAnchor,
    StageTransformParams,
    camera_layout_transform_at_time,
    compute_hitbox,
    compute_stage_transform_at_elevation,
    current_layout_transform,
    current_stage_tilt,
    hidden_amount,
    identity_stage_transform,
    judge_line_travel,
    layout_full_width_stage_cover,
    layout_hidden_cover,
    layout_particle_lane,
    layout_sekai_stage,
    layout_stage_cover,
    layout_stage_cover_and_line,
    layout_stage_lane,
    perspective_rect,
    rotate_with_camera,
    stage_aspect_ratio_locked,
    stage_cover_amount,
    stage_offset,
    test_aspect_active,
    tilt_depth,
    tilt_widened_edge,
    tilt_width_factor,
    transformed_vec_at,
)
from sekai.lib.level_config import LevelConfig
from sekai.lib.note_style import NoteStyle
from sekai.lib.options import Options, StageCoverMode
from sekai.lib.particle import ActiveParticles
from sekai.lib.skin import ActiveSkin, JudgmentSpriteSet, get_lane_background_sprite


class JudgeLineColor(IntEnum):
    NEUTRAL = 0
    RED = 1
    GREEN = 2
    BLUE = 3
    YELLOW = 4
    PURPLE = 5
    CYAN = 6
    BLACK = 7


class DivisionParity(IntEnum):
    EVEN = 0
    ODD = 1


class DivisionProps(Record):
    size: int
    parity: DivisionParity


class StageBorderStyle(IntEnum):
    DEFAULT = 0
    LIGHT = 1
    DISABLED = 2
    MEDIUM = 3


class JudgeLineStyle(IntEnum):
    DEFAULT = 0
    SINGLE_LINE = 1


FULL_WIDTH_HALF_EXTENT = 48.0
JUDGE_LINE_BORDER_FACTOR = 5.0
LANE_BACKGROUND_ALPHA = 0.4


def full_width_factor(full_width: bool) -> float:
    return 1.0 if full_width else 0.0


class Transition[T](Record):
    start: T
    end: T
    progress: float


def border_style_width(style: StageBorderStyle, default: float, medium: float, light: float) -> float:
    match style:
        case StageBorderStyle.DEFAULT:
            return default
        case StageBorderStyle.MEDIUM:
            return medium
        case StageBorderStyle.LIGHT:
            return light
        case StageBorderStyle.DISABLED:
            return 0.0
        case _:
            assert_never(style)


def border_width(style: Transition[StageBorderStyle], default: float, medium: float, light: float) -> float:
    return max(
        0.0,
        lerp(
            border_style_width(style.start, default, medium, light),
            border_style_width(style.end, default, medium, light),
            style.progress,
        ),
    )


def border_sprite_transition(style: Transition[StageBorderStyle]) -> Transition[StageBorderStyle]:
    result = +style
    if result.start == StageBorderStyle.MEDIUM:
        result.start = StageBorderStyle.DEFAULT
    if result.end == StageBorderStyle.MEDIUM:
        result.end = StageBorderStyle.DEFAULT
    if result.start == StageBorderStyle.DISABLED:
        result.start = result.end
    if result.end == StageBorderStyle.DISABLED:
        result.end = result.start
    if result.start == result.end:
        result.progress = 0.0
    return result


def blend_border_layout(start: QuadLike, end: QuadLike, progress: float) -> Quad:
    result = Quad(
        bl=start.bl + (end.bl - start.bl) * progress,
        br=start.br + (end.br - start.br) * progress,
        tl=start.tl + (end.tl - start.tl) * progress,
        tr=start.tr + (end.tr - start.tr) * progress,
    )
    if (result.br - result.bl).dot((start.br - start.bl) + (end.br - end.bl)) < 0:
        bottom_midpoint = (result.bl + result.br) / 2
        result.bl @= bottom_midpoint
        result.br @= bottom_midpoint
    if (result.tr - result.tl).dot((start.tr - start.tl) + (end.tr - end.tl)) < 0:
        top_midpoint = (result.tl + result.tr) / 2
        result.tl @= top_midpoint
        result.tr @= top_midpoint
    return result


def crossfade_alphas(alpha: float, progress: float, body: float = 1.0) -> tuple[float, float]:
    """Return alphas for B over A, preserving opacity for sprites with the given body alpha."""
    a = clamp(alpha, 0.0, 1.0)
    t = clamp(progress, 0.0, 1.0)
    b_alpha = a * t
    remaining = 1 - body * b_alpha
    a_alpha = a * (1 - t) / remaining if remaining > 0 else 0.0
    return a_alpha, b_alpha


def draw_crossfade(
    sprite_a: Sprite,
    sprite_b: Sprite,
    quad: QuadLike,
    z_a: ZIndexes,
    z_b: ZIndexes,
    alpha: float,
    progress: float,
    body: float = 1.0,
):
    if sprite_a.id == sprite_b.id:
        sprite_a.draw(quad, z=z_a.tuple, a=clamp(alpha, 0.0, 1.0))
        return
    a_alpha, b_alpha = crossfade_alphas(alpha, progress, body)
    if a_alpha > 0:
        sprite_a.draw(quad, z=z_a.tuple, a=a_alpha)
    if b_alpha > 0:
        sprite_b.draw(quad, z=z_b.tuple, a=b_alpha)


def judge_line_style_weight(style: Transition[JudgeLineStyle], target: JudgeLineStyle) -> float:
    weight = 0.0
    if style.start == target:
        weight += 1 - style.progress
    if style.end == target:
        weight += style.progress
    return max(0.0, weight)


def resolve_judge_line_style(style: Transition[JudgeLineStyle]) -> JudgeLineStyle:
    """Choose the more visible judge line style for effects that cannot blend styles."""
    if style.progress < 0.5:
        return style.start
    return style.end


def stage_transform_params(props: StageProps | StageSharedProps, elevation_offset: float) -> StageTransformParams:
    return StageTransformParams(
        stage_rotate=props.rotate,
        x_lane_translate=props.x_lane_translate,
        y_lane_translate=props.y_lane_translate,
        mask_lane=props.lane,
        center_weight=props.center_weight,
        elevation=props.elevation + elevation_offset,
        rotation_center=props.rotation_center.start,
        next_rotation_center=props.rotation_center.end,
        rotation_center_progress=props.rotation_center.progress,
        rotation_center_x_offset=props.rotation_center_x_offset,
        rotation_center_y_offset=props.rotation_center_y_offset,
    )


def _stage_transform(props: StageProps | StageSharedProps, elevation_offset: float) -> StageTransform:
    params = stage_transform_params(props, elevation_offset)
    return compute_stage_transform_at_elevation(current_layout_transform(), params, params.elevation)


def _has_transform(props: StageProps | StageSharedProps) -> bool:
    return (
        props.rotate != 0.0
        or props.x_lane_translate != 0.0
        or props.y_lane_translate != 0.0
        or props.center_weight != 0.0
        or props.elevation != 0.0
    )


class StageProps(Record):
    lane: float
    width: float
    pivot_lane: float
    division: Transition[DivisionProps]
    lane_color: Transition[NoteStyle]
    judge_line_color: Transition[JudgeLineColor]
    left_border_style: Transition[StageBorderStyle]
    right_border_style: Transition[StageBorderStyle]
    lane_alpha: float
    judge_line_alpha: float
    y_offset: float
    judge_line_style: Transition[JudgeLineStyle]
    full_width: float
    division_line_alpha: float
    note_alpha: float
    mask_notes: bool
    rotate: float
    x_lane_translate: float
    y_lane_translate: float
    center_weight: float
    elevation: float
    rotation_center: Transition[StageRotationCenter]
    rotation_center_x_offset: float
    rotation_center_y_offset: float

    def stage_transform(self, elevation_offset: float = 0.0) -> StageTransform:
        return _stage_transform(self, elevation_offset)

    def has_transform(self) -> bool:
        return _has_transform(self)

    def shared(self) -> StageSharedProps:
        return StageSharedProps(
            lane=self.lane,
            width=self.width,
            pivot_lane=self.pivot_lane,
            division_start=self.division.start,
            y_offset=self.y_offset,
            resolved_judge_line_style=resolve_judge_line_style(self.judge_line_style),
            full_width=self.full_width,
            note_alpha=self.note_alpha,
            mask_notes=self.mask_notes,
            rotate=self.rotate,
            x_lane_translate=self.x_lane_translate,
            y_lane_translate=self.y_lane_translate,
            center_weight=self.center_weight,
            elevation=self.elevation,
            rotation_center=self.rotation_center,
            rotation_center_x_offset=self.rotation_center_x_offset,
            rotation_center_y_offset=self.rotation_center_y_offset,
        )

    def draw(self, order: int):
        if self.lane_alpha <= 0 and self.judge_line_alpha <= 0:
            return
        transform = +StageTransform
        if self.has_transform():
            transform @= self.stage_transform()
        else:
            transform @= identity_stage_transform()
        draw_dynamic_stage(
            lane=self.lane,
            width=self.width,
            pivot_lane=self.pivot_lane,
            division=self.division,
            judge_line_color=self.judge_line_color,
            judge_line_style=self.judge_line_style,
            left_border_style=self.left_border_style,
            right_border_style=self.right_border_style,
            order=order,
            lane_alpha=self.lane_alpha,
            judge_line_alpha=self.judge_line_alpha,
            y_offset=self.y_offset,
            full_width=self.full_width,
            division_line_alpha=self.division_line_alpha,
            lane_color=self.lane_color,
            transform=transform.to_screen_transform(),
        )


class StageSharedProps(Record):
    lane: float
    width: float
    pivot_lane: float
    division_start: DivisionProps
    y_offset: float
    resolved_judge_line_style: JudgeLineStyle
    full_width: float
    note_alpha: float
    mask_notes: bool
    rotate: float
    x_lane_translate: float
    y_lane_translate: float
    center_weight: float
    elevation: float
    rotation_center: Transition[StageRotationCenter]
    rotation_center_x_offset: float
    rotation_center_y_offset: float

    def uses_camera_pivot(self, elevation_offset: float, *, tilt: float | None = None) -> bool:
        if self.elevation + elevation_offset != 0:
            return False
        # With no tilt the default rotation center on lane zero is the camera pivot.
        return self.rotate == 0 or (
            (current_stage_tilt() if tilt is None else tilt) == 0
            and self.lane == 0
            and self.rotation_center.start == StageRotationCenter.MASK_CENTER
            and self.rotation_center.end == StageRotationCenter.MASK_CENTER
            and self.rotation_center_x_offset == 0
            and self.rotation_center_y_offset == 0
        )

    def camera_transform(self) -> StageTransform:
        # Unrotated stages still need the pivot for blends with rotating stages.
        pivot = DynamicLayout.rotation_pivot
        offset = +Vec2
        if self.x_lane_translate != 0 or self.y_lane_translate != 0 or self.center_weight != 0:
            offset @= rotate_with_camera(
                stage_offset(
                    DynamicLayout.w_scale,
                    self.x_lane_translate,
                    self.y_lane_translate,
                    self.center_weight,
                    DynamicLayout.center_lift,
                )
            )
        return StageTransform(
            sr=self.rotate,
            px=pivot.x,
            py=pivot.y,
            tx=offset.x,
            ty=offset.y,
            projection=+IDENTITY_STAGE_SCREEN_TRANSFORM,
        )

    def stage_transform(self, elevation_offset: float = 0.0) -> StageTransform:
        result = +StageTransform
        if self.uses_camera_pivot(elevation_offset):
            result @= self.camera_transform()
        else:
            result @= _stage_transform(self, elevation_offset)
        return result

    def has_transform(self) -> bool:
        return _has_transform(self)


class VisualMask(Record):
    left: float
    right: float
    enabled: bool
    stage_index: int


def stage_visual_mask(props: StageProps | StageSharedProps, stage_index: int) -> VisualMask:
    result = +VisualMask
    if props.mask_notes:
        result.enabled = True
        result.left = props.lane - props.width
        result.right = props.lane + props.width
        result.stage_index = stage_index
    return result


class InputGeometry(Record):
    lane: float
    mask: VisualMask
    y_offset: float
    transform: StageTransform

    def hitbox(self, layout: LayoutTransform, size: float, leniency: float) -> Hitbox:
        lane, size = masked_note_extents_by_limits(self.lane, size, self.mask.left, self.mask.right, self.mask.enabled)
        return compute_hitbox(
            layout, lane, size, leniency, self.y_offset, stage_transform=self.transform.to_screen_transform()
        )


class StageInputGeometry(Record):
    stage_index: int
    note_elevation: float
    geometry: InputGeometry
    params: StageTransformParams


class InputGeometryContext(Record):
    time: float
    layout: LayoutTransform
    # An endpoint note attached to a segment uses that segment's head and tail stages.
    # The connector's two endpoints therefore need at most four cache entries.
    stages: VarArray[StageInputGeometry, Dim[4]]

    @staticmethod
    def at(t: float) -> InputGeometryContext:
        result = alloc(InputGeometryContext)
        result.time = t
        result.layout @= camera_layout_transform_at_time(t)
        result.stages.clear()
        return result

    def _find_stage(self, index: int, note_elevation: float) -> int:
        for i in range(len(self.stages)):
            cached = self.stages[i]
            if cached.stage_index == index and cached.note_elevation == note_elevation:
                return i
        return -1

    def prepared_params(self, stage_index: int, note_elevation: float) -> StageTransformParams:
        """Call stage_geometry for this stage and note elevation first."""
        index = self._find_stage(stage_index, note_elevation)
        assert index >= 0, "Sample endpoint geometry before reprojecting it"
        return self.stages[index].params

    def stage_geometry(self, stage: DynamicStageLike, note_elevation: float) -> InputGeometry:
        result = +InputGeometry
        index = self._find_stage(stage.index, note_elevation)
        if index >= 0:
            result @= self.stages[index].geometry
            return result

        props = get_stage_input_props(stage, self.time)
        result.lane = props.pivot_lane
        result.mask @= stage_visual_mask(props, stage.index)
        result.y_offset = props.y_offset
        params = stage_transform_params(props, note_elevation)
        result.transform @= compute_stage_transform_at_elevation(self.layout, params, params.elevation)
        self.stages.append(
            StageInputGeometry(stage_index=stage.index, note_elevation=note_elevation, geometry=result, params=params)
        )
        return result


def interpolate_visual_masks(head: VisualMask, tail: VisualMask, frac: float) -> VisualMask:
    """Return the connector mask at an interpolated point between two notes."""
    result = +VisualMask
    if not head.enabled or not tail.enabled:
        return result
    result.left = lerp(head.left, tail.left, frac)
    result.right = lerp(head.right, tail.right, frac)
    if result.right < result.left:
        mid = (result.left + result.right) / 2
        result.left = mid
        result.right = mid
    result.enabled = True
    if head.stage_index > 0 and head.stage_index == tail.stage_index:
        result.stage_index = head.stage_index
    return result


class StageMaskChangeLike(Protocol):
    time: float
    lane: float
    size: float
    mask_notes: bool
    ease: EaseType
    next_ref: EntityRef
    prev_ref: EntityRef

    @classmethod
    def at(cls, index: int) -> Self: ...

    @property
    def index(self) -> int: ...


class StagePivotChangeLike(Protocol):
    time: float
    lane: float
    division_size: float
    division_parity: DivisionParity
    y_offset: float
    ease: EaseType
    next_ref: EntityRef
    prev_ref: EntityRef

    @classmethod
    def at(cls, index: int) -> Self: ...

    @property
    def index(self) -> int: ...


class StageStyleChangeLike(Protocol):
    time: float
    lane_color: NoteStyle
    judge_line_color: JudgeLineColor
    judge_line_style: JudgeLineStyle
    left_border_style: StageBorderStyle
    right_border_style: StageBorderStyle
    full_width: bool
    lane_alpha: float
    judge_line_alpha: float
    division_line_alpha: float
    note_alpha: float
    ease: EaseType
    next_ref: EntityRef
    prev_ref: EntityRef
    note_visibility_start: float
    previous_note_visibility_end: float

    @classmethod
    def at(cls, index: int) -> Self: ...

    @property
    def index(self) -> int: ...


class StageTransformChangeLike(Protocol):
    time: float
    rotate: float
    x_lane_translate: float
    y_lane_translate: float
    anchor: StageTransformAnchor
    elevation: float
    rotation_center: StageRotationCenter
    rotation_center_x_offset: float
    rotation_center_y_offset: float
    ease: EaseType
    next_ref: EntityRef
    prev_ref: EntityRef

    @classmethod
    def at(cls, index: int) -> Self: ...

    @property
    def index(self) -> int: ...


class DynamicStageLike(Protocol):
    from_start: bool
    until_end: bool
    first_mask_change_ref: EntityRef
    first_pivot_change_ref: EntityRef
    first_style_change_ref: EntityRef
    first_transform_change_ref: EntityRef

    @property
    def index(self) -> int: ...


def _stage_mask_change_archetype() -> type[StageMaskChangeLike]:
    return cast(type[StageMaskChangeLike], get_archetype_by_name(archetype_names.STAGE_MASK_CHANGE))


def _stage_pivot_change_archetype() -> type[StagePivotChangeLike]:
    return cast(type[StagePivotChangeLike], get_archetype_by_name(archetype_names.STAGE_PIVOT_CHANGE))


def _stage_style_change_archetype() -> type[StageStyleChangeLike]:
    return cast(type[StageStyleChangeLike], get_archetype_by_name(archetype_names.STAGE_STYLE_CHANGE))


def _stage_transform_change_archetype() -> type[StageTransformChangeLike]:
    return cast(type[StageTransformChangeLike], get_archetype_by_name(archetype_names.STAGE_TRANSFORM_CHANGE))


class StageSamplingPlan(Record):
    """Property tracks that need resampling after the initial sample."""

    mask_dynamic: bool
    pivot_dynamic: bool
    style_dynamic: bool
    transform_dynamic: bool
    is_static: bool

    @staticmethod
    def prepare(stage: DynamicStageLike) -> StageSamplingPlan:
        """Identify tracks with more than one event."""
        result = +StageSamplingPlan
        result.mask_dynamic = (
            stage.first_mask_change_ref.index > 0
            and get_event_as(stage.first_mask_change_ref, _stage_mask_change_archetype()).next_ref.index > 0
        )
        result.pivot_dynamic = (
            stage.first_pivot_change_ref.index > 0
            and get_event_as(stage.first_pivot_change_ref, _stage_pivot_change_archetype()).next_ref.index > 0
        )
        result.style_dynamic = (
            stage.first_style_change_ref.index > 0
            and get_event_as(stage.first_style_change_ref, _stage_style_change_archetype()).next_ref.index > 0
        )
        result.transform_dynamic = (
            stage.first_transform_change_ref.index > 0
            and get_event_as(stage.first_transform_change_ref, _stage_transform_change_archetype()).next_ref.index > 0
        )
        result.is_static = not (
            result.mask_dynamic or result.pivot_dynamic or result.style_dynamic or result.transform_dynamic
        )
        return result


def stage_y_offset_bounds(stage: DynamicStageLike) -> Interval:
    """Return stage y offset bounds, including easing overshoot.

    Call after pivot offsets and event links are initialized.
    """
    ref = +stage.first_pivot_change_ref
    result = Interval(0.0, 0.0)
    if ref.index > 0:
        first = get_event_as(ref, _stage_pivot_change_archetype())
        result.start = first.y_offset
        result.end = first.y_offset
    while ref.index > 0:
        pivot = get_event_as(ref, _stage_pivot_change_archetype())
        result.start = min(result.start, pivot.y_offset)
        result.end = max(result.end, pivot.y_offset)
        if pivot.next_ref.index > 0:
            lower, upper = eased_range(
                pivot.y_offset, get_event_as(pivot.next_ref, _stage_pivot_change_archetype()).y_offset, pivot.ease
            )
            result.start = min(result.start, lower)
            result.end = max(result.end, upper)
        ref.index = pivot.next_ref.index
    return result


def _stage_style_interval_visible(style: StageStyleChangeLike) -> bool:
    if style.next_ref.index <= 0:
        return style.note_alpha > 0
    following = get_event_as(style.next_ref, _stage_style_change_archetype())
    _, upper = eased_range(style.note_alpha, following.note_alpha, style.ease)
    return following.time > style.time and (style.note_alpha > 0 or (not is_in_step_ease(style.ease) and upper > 0))


def initialize_stage_note_visibility(stage: DynamicStageLike) -> float:
    """Cache neighboring visibility boundaries and return the permanent cutoff.

    The first style also applies before its event time. Events at the same time
    can still set the ending alpha of the previous fade.

    Call after style times and the event list's previous links are initialized.
    """
    ref = +stage.first_style_change_ref
    if ref.index <= 0:
        return inf
    first = get_event_as(ref, _stage_style_change_archetype())
    result = first.time if first.note_alpha > 0 else -inf
    last_ref = +ref
    while ref.index > 0:
        style = get_event_as(ref, _stage_style_change_archetype())
        style.previous_note_visibility_end = result
        if _stage_style_interval_visible(style):
            if style.next_ref.index <= 0:
                result = inf
            else:
                result = get_event_as(style.next_ref, _stage_style_change_archetype()).time
        last_ref.index = ref.index
        ref.index = style.next_ref.index
    visibility_start = inf
    while last_ref.index > 0:
        style = get_event_as(last_ref, _stage_style_change_archetype())
        if _stage_style_interval_visible(style):
            visibility_start = style.time
        style.note_visibility_start = visibility_start
        last_ref.index = style.prev_ref.index
    return result


def stage_note_visibility_end_before(stage: DynamicStageLike, end: float, earliest: float = -inf) -> float:
    """Return the last potentially visible interval's end within [earliest, end), or earliest."""
    if end <= earliest:
        return earliest
    if stage.first_style_change_ref.index <= 0:
        return end
    ref, following_ref = query_event_list(stage.first_style_change_ref, end, lambda event: event.time)
    if ref.index > 0:
        style = get_event_as(ref, _stage_style_change_archetype())
        if end > style.time and style.note_visibility_start == style.time:
            return end
        return max(earliest, style.previous_note_visibility_end)
    first = get_event_as(following_ref, _stage_style_change_archetype())
    return end if first.note_alpha > 0 else earliest


def stage_note_visibility_start(stage: DynamicStageLike, start: float, latest: float = inf) -> float:
    """Return the next time at or after start when stage notes could be visible.

    Return latest if no potentially visible interval begins before it. Treat the
    whole fade as potentially visible if its alpha can be positive.
    """
    if start >= latest:
        return latest
    if stage.first_style_change_ref.index <= 0:
        return start
    ref, following_ref = query_event_list(stage.first_style_change_ref, start, lambda event: event.time)
    if ref.index <= 0:
        first = get_event_as(following_ref, _stage_style_change_archetype())
        if first.note_alpha > 0:
            return start
        ref.index = following_ref.index
    style = get_event_as(ref, _stage_style_change_archetype())
    return min(latest, max(start, style.note_visibility_start))


def center_anchor_weight(anchor: StageTransformAnchor) -> float:
    return 1.0 if anchor == StageTransformAnchor.CENTER else 0.0


def get_start_time(stage: DynamicStageLike) -> float:
    if stage.from_start:
        return -1e8
    result = 1e8
    if stage.first_mask_change_ref.index > 0:
        result = min(result, get_event_as(stage.first_mask_change_ref, _stage_mask_change_archetype()).time)
    if stage.first_pivot_change_ref.index > 0:
        result = min(result, get_event_as(stage.first_pivot_change_ref, _stage_pivot_change_archetype()).time)
    if stage.first_style_change_ref.index > 0:
        result = min(result, get_event_as(stage.first_style_change_ref, _stage_style_change_archetype()).time)
    if stage.first_transform_change_ref.index > 0:
        result = min(result, get_event_as(stage.first_transform_change_ref, _stage_transform_change_archetype()).time)
    return result


def get_end_time(stage: DynamicStageLike) -> float:
    if stage.until_end:
        return 1e8
    result = -1e8
    if stage.first_mask_change_ref.index > 0:
        last_ref, _ = query_event_list(stage.first_mask_change_ref, 1e8, lambda e: e.time)
        result = max(result, get_event_as(last_ref, _stage_mask_change_archetype()).time)
    if stage.first_pivot_change_ref.index > 0:
        last_ref, _ = query_event_list(stage.first_pivot_change_ref, 1e8, lambda e: e.time)
        result = max(result, get_event_as(last_ref, _stage_pivot_change_archetype()).time)
    if stage.first_style_change_ref.index > 0:
        last_ref, _ = query_event_list(stage.first_style_change_ref, 1e8, lambda e: e.time)
        result = max(result, get_event_as(last_ref, _stage_style_change_archetype()).time)
    if stage.first_transform_change_ref.index > 0:
        last_ref, _ = query_event_list(stage.first_transform_change_ref, 1e8, lambda e: e.time)
        result = max(result, get_event_as(last_ref, _stage_transform_change_archetype()).time)
    return result


def get_draw_start_time(stage: DynamicStageLike) -> float:
    if stage.from_start:
        return -1e8
    if stage.first_mask_change_ref.index > 0:
        return get_event_as(stage.first_mask_change_ref, _stage_mask_change_archetype()).time
    return 1e8


def get_draw_end_time(stage: DynamicStageLike) -> float:
    if stage.until_end:
        return 1e8
    if stage.first_mask_change_ref.index > 0:
        last_ref, _ = query_event_list(stage.first_mask_change_ref, 1e8, lambda e: e.time)
        return get_event_as(last_ref, _stage_mask_change_archetype()).time
    return -1e8


def get_next_event_time(stage: DynamicStageLike, t: float) -> float:
    result = 1e8
    if stage.first_mask_change_ref.index > 0:
        a_ref, b_ref = query_event_list(stage.first_mask_change_ref, t, lambda e: e.time)
        result = min(result, next_event_time_in_list(a_ref, b_ref, _stage_mask_change_archetype(), t))
    if stage.first_pivot_change_ref.index > 0:
        a_ref, b_ref = query_event_list(stage.first_pivot_change_ref, t, lambda e: e.time)
        result = min(result, next_event_time_in_list(a_ref, b_ref, _stage_pivot_change_archetype(), t))
    if stage.first_style_change_ref.index > 0:
        a_ref, b_ref = query_event_list(stage.first_style_change_ref, t, lambda e: e.time)
        result = min(result, next_event_time_in_list(a_ref, b_ref, _stage_style_change_archetype(), t))
    if stage.first_transform_change_ref.index > 0:
        a_ref, b_ref = query_event_list(stage.first_transform_change_ref, t, lambda e: e.time)
        result = min(result, next_event_time_in_list(a_ref, b_ref, _stage_transform_change_archetype(), t))
    return result


def get_stage_props(
    stage: DynamicStageLike, target_time: float | None = None, right_limit: bool = False, exact: bool = False
) -> StageProps:
    t = target_time if target_time is not None else runtime.time()
    result = +StageProps
    result.note_alpha = 1.0
    result.mask_notes = False

    first_mask_change_ref = stage.first_mask_change_ref
    first_pivot_change_ref = stage.first_pivot_change_ref
    first_style_change_ref = stage.first_style_change_ref
    first_transform_change_ref = stage.first_transform_change_ref

    update_stage_mask_props(result, first_mask_change_ref, t, right_limit, exact)

    update_stage_pivot_props(result, first_pivot_change_ref, t, right_limit, exact)

    update_stage_style_props(result, first_style_change_ref, t, right_limit, exact)

    update_stage_transform_props(result, first_transform_change_ref, t, right_limit, exact)

    return result


def update_prepared_stage_props(
    result: StageProps, stage: DynamicStageLike, plan: StageSamplingPlan, t: float, transform_cursor: EntityRef
):
    """Resample animated tracks in an initialized stage-owned record.

    Absent and singleton tracks retain their initial intrinsic values.
    """
    if plan.mask_dynamic:
        update_stage_mask_props(result, stage.first_mask_change_ref, t, right_limit=True)
    if plan.pivot_dynamic:
        update_stage_pivot_props(result, stage.first_pivot_change_ref, t, right_limit=True)
    if plan.style_dynamic:
        update_stage_style_props(result, stage.first_style_change_ref, t, right_limit=True)
    if plan.transform_dynamic:
        update_stage_transform_props(
            result, stage.first_transform_change_ref, t, right_limit=True, cursor=transform_cursor
        )


def update_stage_mask_props(
    result: StageProps, first_mask_change_ref: EntityRef, t: float, right_limit: bool = False, exact: bool = False
):
    mask_a_ref, mask_b_ref = query_event_list(first_mask_change_ref, t, lambda e: e.time, strict=not right_limit)
    if mask_a_ref.index > 0:
        mask_a = get_event_as(mask_a_ref, _stage_mask_change_archetype())
        result.lane = mask_a.lane
        result.width = mask_a.size
        result.mask_notes = mask_a.mask_notes
        if mask_b_ref.index > 0:
            mask_b = get_event_as(mask_b_ref, _stage_mask_change_archetype())
            t_a = mask_a.time
            t_b = mask_b.time
            p = event_progress(mask_a.ease, t, t_a, t_b, right_limit, exact)
            result.lane = lerp(mask_a.lane, mask_b.lane, p)
            result.width = max(0.0, lerp(mask_a.size, mask_b.size, p))
    elif mask_b_ref.index > 0:
        mask_b = get_event_as(mask_b_ref, _stage_mask_change_archetype())
        result.lane = mask_b.lane
        result.width = mask_b.size
        result.mask_notes = mask_b.mask_notes


def update_stage_style_props(
    result: StageProps, first_style_change_ref: EntityRef, t: float, right_limit: bool = False, exact: bool = False
):
    result.lane_color.progress = 0.0
    result.judge_line_color.progress = 0.0
    result.judge_line_style.progress = 0.0
    result.left_border_style.progress = 0.0
    result.right_border_style.progress = 0.0
    style_a_ref, style_b_ref = query_event_list(first_style_change_ref, t, lambda e: e.time, strict=not right_limit)
    if style_a_ref.index > 0:
        style_a = get_event_as(style_a_ref, _stage_style_change_archetype())
        result.lane_color.start = style_a.lane_color
        result.lane_color.end = style_a.lane_color
        result.judge_line_color.start = style_a.judge_line_color
        result.judge_line_color.end = style_a.judge_line_color
        result.judge_line_style.start = style_a.judge_line_style
        result.judge_line_style.end = style_a.judge_line_style
        result.left_border_style.start = style_a.left_border_style
        result.left_border_style.end = style_a.left_border_style
        result.right_border_style.start = style_a.right_border_style
        result.right_border_style.end = style_a.right_border_style
        result.lane_alpha = style_a.lane_alpha
        result.judge_line_alpha = style_a.judge_line_alpha
        result.full_width = full_width_factor(style_a.full_width)
        result.division_line_alpha = style_a.division_line_alpha
        result.note_alpha = style_a.note_alpha
        if style_b_ref.index > 0:
            style_b = get_event_as(style_b_ref, _stage_style_change_archetype())
            t_a = style_a.time
            t_b = style_b.time
            p = event_progress(style_a.ease, t, t_a, t_b, right_limit, exact)
            result.lane_color.end = style_b.lane_color
            result.lane_color.progress = p
            result.judge_line_color.end = style_b.judge_line_color
            result.judge_line_color.progress = p
            result.judge_line_style.end = style_b.judge_line_style
            result.judge_line_style.progress = p
            result.left_border_style.end = style_b.left_border_style
            result.left_border_style.progress = p
            result.right_border_style.end = style_b.right_border_style
            result.right_border_style.progress = p
            result.lane_alpha = clamp(lerp(style_a.lane_alpha, style_b.lane_alpha, p), 0.0, 1.0)
            result.judge_line_alpha = clamp(lerp(style_a.judge_line_alpha, style_b.judge_line_alpha, p), 0.0, 1.0)
            result.full_width = clamp(
                lerp(full_width_factor(style_a.full_width), full_width_factor(style_b.full_width), p), 0.0, 1.0
            )
            result.division_line_alpha = clamp(
                lerp(style_a.division_line_alpha, style_b.division_line_alpha, p), 0.0, 1.0
            )
            result.note_alpha = clamp(lerp(style_a.note_alpha, style_b.note_alpha, p), 0.0, 1.0)
    elif style_b_ref.index > 0:
        style_b = get_event_as(style_b_ref, _stage_style_change_archetype())
        result.lane_color.start = style_b.lane_color
        result.lane_color.end = style_b.lane_color
        result.judge_line_color.start = style_b.judge_line_color
        result.judge_line_color.end = style_b.judge_line_color
        result.judge_line_style.start = style_b.judge_line_style
        result.judge_line_style.end = style_b.judge_line_style
        result.left_border_style.start = style_b.left_border_style
        result.left_border_style.end = style_b.left_border_style
        result.right_border_style.start = style_b.right_border_style
        result.right_border_style.end = style_b.right_border_style
        result.lane_alpha = style_b.lane_alpha
        result.judge_line_alpha = style_b.judge_line_alpha
        result.full_width = full_width_factor(style_b.full_width)
        result.division_line_alpha = style_b.division_line_alpha
        result.note_alpha = style_b.note_alpha


def update_stage_transform_props(
    result: StageProps,
    first_transform_change_ref: EntityRef,
    t: float,
    right_limit: bool = False,
    exact: bool = False,
    *,
    cursor: EntityRef | None = None,
):
    transform_a_ref, transform_b_ref = query_event_list(
        first_transform_change_ref, t, lambda e: e.time, strict=not right_limit, cursor=cursor
    )
    if transform_a_ref.index > 0:
        transform_a = get_event_as(transform_a_ref, _stage_transform_change_archetype())
        result.rotate = transform_a.rotate
        result.x_lane_translate = transform_a.x_lane_translate
        result.y_lane_translate = transform_a.y_lane_translate
        result.elevation = transform_a.elevation
        result.center_weight = center_anchor_weight(transform_a.anchor)
        result.rotation_center.start = transform_a.rotation_center
        result.rotation_center.end = transform_a.rotation_center
        result.rotation_center.progress = 0.0
        result.rotation_center_x_offset = transform_a.rotation_center_x_offset
        result.rotation_center_y_offset = transform_a.rotation_center_y_offset
        if transform_b_ref.index > 0:
            transform_b = get_event_as(transform_b_ref, _stage_transform_change_archetype())
            t_a = transform_a.time
            t_b = transform_b.time
            p = event_progress(transform_a.ease, t, t_a, t_b, right_limit, exact)
            result.rotate = lerp(transform_a.rotate, transform_b.rotate, p)
            result.x_lane_translate = lerp(transform_a.x_lane_translate, transform_b.x_lane_translate, p)
            result.y_lane_translate = lerp(transform_a.y_lane_translate, transform_b.y_lane_translate, p)
            result.elevation = lerp(transform_a.elevation, transform_b.elevation, p)
            result.center_weight = lerp(
                center_anchor_weight(transform_a.anchor), center_anchor_weight(transform_b.anchor), p
            )
            result.rotation_center.end = transform_b.rotation_center
            result.rotation_center.progress = p
            result.rotation_center_x_offset = lerp(
                transform_a.rotation_center_x_offset, transform_b.rotation_center_x_offset, p
            )
            result.rotation_center_y_offset = lerp(
                transform_a.rotation_center_y_offset, transform_b.rotation_center_y_offset, p
            )
    elif transform_b_ref.index > 0:
        transform_b = get_event_as(transform_b_ref, _stage_transform_change_archetype())
        result.rotate = transform_b.rotate
        result.x_lane_translate = transform_b.x_lane_translate
        result.y_lane_translate = transform_b.y_lane_translate
        result.elevation = transform_b.elevation
        result.center_weight = center_anchor_weight(transform_b.anchor)
        result.rotation_center.start = transform_b.rotation_center
        result.rotation_center.end = transform_b.rotation_center
        result.rotation_center.progress = 0.0
        result.rotation_center_x_offset = transform_b.rotation_center_x_offset
        result.rotation_center_y_offset = transform_b.rotation_center_y_offset


def get_stage_input_props(stage: DynamicStageLike, t: float) -> StageProps:
    result = +StageProps
    update_stage_mask_props(result, stage.first_mask_change_ref, t)
    update_stage_pivot_props(result, stage.first_pivot_change_ref, t)
    update_stage_transform_props(result, stage.first_transform_change_ref, t)
    return result


def update_stage_pivot_props(
    result: StageProps, first_pivot_change_ref: EntityRef, t: float, right_limit: bool = False, exact: bool = False
):
    result.division.progress = 0.0
    pivot_a_ref, pivot_b_ref = query_event_list(first_pivot_change_ref, t, lambda e: e.time, strict=not right_limit)
    if pivot_a_ref.index > 0:
        pivot_a = get_event_as(pivot_a_ref, _stage_pivot_change_archetype())
        result.pivot_lane = pivot_a.lane
        result.division.start.size = int(pivot_a.division_size)
        result.division.start.parity = pivot_a.division_parity
        result.division.end @= result.division.start
        result.y_offset = pivot_a.y_offset
        if pivot_b_ref.index > 0:
            pivot_b = get_event_as(pivot_b_ref, _stage_pivot_change_archetype())
            t_a = pivot_a.time
            t_b = pivot_b.time
            p = event_progress(pivot_a.ease, t, t_a, t_b, right_limit, exact)
            result.pivot_lane = lerp(pivot_a.lane, pivot_b.lane, p)
            result.division.end.size = int(pivot_b.division_size)
            result.division.end.parity = pivot_b.division_parity
            result.division.progress = p
            result.y_offset = lerp(pivot_a.y_offset, pivot_b.y_offset, p)
    elif pivot_b_ref.index > 0:
        pivot_b = get_event_as(pivot_b_ref, _stage_pivot_change_archetype())
        result.pivot_lane = pivot_b.lane
        result.division.start.size = int(pivot_b.division_size)
        result.division.start.parity = pivot_b.division_parity
        result.division.end @= result.division.start
        result.y_offset = pivot_b.y_offset


def get_stage_pivot_lane(stage: DynamicStageLike, t: float, right_limit: bool = False) -> float:
    props = +StageProps
    update_stage_pivot_props(props, stage.first_pivot_change_ref, t, right_limit)
    return props.pivot_lane


def masked_note_extents(lane: float, size: float, props: StageProps, x_translate: float = 0.0) -> tuple[float, float]:
    """Return the masked visual lane and half-width."""
    return masked_note_extents_by_limits(
        lane,
        size,
        props.lane - props.width + x_translate,
        props.lane + props.width + x_translate,
        props.mask_notes,
    )


def masked_note_extents_by_limits(
    lane: float, size: float, mask_left: float, mask_right: float, mask_notes: bool
) -> tuple[float, float]:
    size = max(0.0, size)
    result_lane = lane
    result_size = size
    if mask_notes:
        if mask_right < mask_left:
            mask_left = (mask_left + mask_right) / 2
            mask_right = mask_left
        left = clamp(lane - size, mask_left, mask_right)
        right = clamp(lane + size, mask_left, mask_right)
        result_lane = (left + right) / 2
        result_size = (right - left) / 2
    return result_lane, result_size


TEST_ASPECT_BOX_EDGE = 0.004


def draw_aspect_box(sprite: Sprite, ratio: float, sub: int):
    if not stage_aspect_ratio_locked():
        return
    hf = TEST_ASPECT_SCALE * Layout.field_h / 2
    wf = TEST_ASPECT_SCALE * Layout.field_w / 2
    if ratio < wf / hf:
        hw = wf
        hh = wf / ratio
    else:
        hw = ratio * hf
        hh = hf
    e = TEST_ASPECT_BOX_EDGE
    top = Rect(l=-hw - e, r=hw + e, t=hh + e, b=hh - e)
    bottom = Rect(l=-hw - e, r=hw + e, t=-hh + e, b=-hh - e)
    left = Rect(l=-hw - e, r=-hw + e, t=hh, b=-hh)
    right = Rect(l=hw - e, r=hw + e, t=hh, b=-hh)
    sprite.draw(top.as_quad(), z=get_z_alt(layers.overlay, 1000 + 4 * sub).tuple, a=1.0)
    sprite.draw(bottom.as_quad(), z=get_z_alt(layers.overlay, 1000 + 4 * sub + 1).tuple, a=1.0)
    sprite.draw(left.as_quad(), z=get_z_alt(layers.overlay, 1000 + 4 * sub + 2).tuple, a=1.0)
    sprite.draw(right.as_quad(), z=get_z_alt(layers.overlay, 1000 + 4 * sub + 3).tuple, a=1.0)


def draw_test_aspect_overlay():
    if not test_aspect_active():
        return
    draw_aspect_box(ActiveSkin.guide_red, 21 / 9, 0)
    draw_aspect_box(ActiveSkin.guide_blue, 4 / 3, 1)
    draw_aspect_box(ActiveSkin.guide_green, 16 / 9, 2)


def draw_stage_and_accessories():
    if not LevelConfig.skip_default_stage:
        draw_basic_stage()
    draw_stage_cover()
    draw_test_aspect_overlay()


def normalize_transition[T](value: Transition[T] | T) -> Transition[T]:
    if isinstance(value, Transition):
        return value
    return Transition(start=value, end=value, progress=0)


def draw_basic_stage():
    if not Options.show_lane:
        return
    if ActiveSkin.sekai_stage.is_available and not LevelConfig.dynamic_stages:
        draw_sekai_stage()
    else:
        draw_dynamic_stage(
            lane=0,
            width=6,
            pivot_lane=0,
            division=DivisionProps(size=2, parity=DivisionParity.EVEN),
            judge_line_color=JudgeLineColor.PURPLE,
            left_border_style=StageBorderStyle.DEFAULT,
            right_border_style=StageBorderStyle.DEFAULT,
            order=0,
            transform=IDENTITY_STAGE_SCREEN_TRANSFORM,
        )


def draw_sekai_stage():
    layout = layout_sekai_stage()
    ActiveSkin.sekai_stage.draw(layout, z=get_z(layers.stage).tuple)


def get_judgment_sprites(judge_line_color: JudgeLineColor) -> JudgmentSpriteSet:
    result = +JudgmentSpriteSet
    match judge_line_color:
        case JudgeLineColor.NEUTRAL:
            result @= ActiveSkin.judgment_neutral
        case JudgeLineColor.RED:
            result @= ActiveSkin.judgment_red
        case JudgeLineColor.GREEN:
            result @= ActiveSkin.judgment_green
        case JudgeLineColor.BLUE:
            result @= ActiveSkin.judgment_blue
        case JudgeLineColor.YELLOW:
            result @= ActiveSkin.judgment_yellow
        case JudgeLineColor.PURPLE:
            result @= ActiveSkin.judgment_purple
        case JudgeLineColor.CYAN:
            result @= ActiveSkin.judgment_cyan
        case JudgeLineColor.BLACK:
            result @= ActiveSkin.judgment_black
        case _:
            assert_never(judge_line_color)
    return result


def stage_placement(transform: StageScreenTransform) -> Callable[[Quad], Quad]:
    """Apply the same stage mapping to every sprite, skipping identity transforms."""
    transformed = transform != IDENTITY_STAGE_SCREEN_TRANSFORM

    def place(q: Quad) -> Quad:
        result = +Quad
        if transformed:
            result @= transform.transform_quad(q)
        else:
            result @= q
        return result

    return place


def draw_dynamic_stage(
    lane: float,
    width: float,
    pivot_lane: float,
    division: Transition[DivisionProps] | DivisionProps,
    judge_line_color: Transition[JudgeLineColor] | JudgeLineColor,
    left_border_style: Transition[StageBorderStyle] | StageBorderStyle,
    right_border_style: Transition[StageBorderStyle] | StageBorderStyle,
    order: int,
    lane_alpha: float = 1,
    judge_line_alpha: float = 1,
    y_offset: float = 0,
    judge_line_style: Transition[JudgeLineStyle] | JudgeLineStyle = JudgeLineStyle.DEFAULT,
    full_width: float = 0,
    division_line_alpha: float = 1,
    lane_color: Transition[NoteStyle] | NoteStyle = NoteStyle.DEFAULT,
    *,
    transform: StageScreenTransform,
):
    division = normalize_transition(division)
    lane_color = normalize_transition(lane_color)
    judge_line_color = normalize_transition(judge_line_color)
    judge_line_style = normalize_transition(judge_line_style)
    left_layout_style = normalize_transition(left_border_style)
    right_layout_style = normalize_transition(right_border_style)
    fw = clamp(full_width, 0, 1)

    if not ActiveSkin.lane_background.is_available:
        draw_fallback_stage(
            lane,
            width,
            division.end.size,
            division.end.parity,
            pivot_lane,
            order,
            lane_alpha,
            judge_line_alpha,
            y_offset,
            judge_line_style,
            fw,
            left_border_style=left_layout_style,
            right_border_style=right_layout_style,
            transform=transform,
        )
        return

    place = stage_placement(transform)

    sprites_a = get_judgment_sprites(judge_line_color.start)
    sprites_b = get_judgment_sprites(judge_line_color.end)
    c = judge_line_color.progress
    w_div_start = max(0.0, 1 - division.progress)
    w_div_end = max(0.0, division.progress)

    w_default = judge_line_style_weight(judge_line_style, JudgeLineStyle.DEFAULT)
    w_single_line = judge_line_style_weight(judge_line_style, JudgeLineStyle.SINGLE_LINE)

    travel = judge_line_travel(y_offset)
    nh = DynamicLayout.note_h
    l = lane - width
    r = lane + width
    half_jl = lerp(width, FULL_WIDTH_HALF_EXTENT, fw)
    l_jl = lane - half_jl
    r_jl = lane + half_jl
    z_bg0_a = get_z_alt(layers.stage, order * 17, elevation=transform.elevation)
    z_bg0_b = get_z_alt(layers.stage, order * 17 + 0.5, elevation=transform.elevation)
    z_bg1_a = get_z_alt(layers.stage, order * 17 + 1, elevation=transform.elevation)
    z_bg1_b = get_z_alt(layers.stage, order * 17 + 2, elevation=transform.elevation)
    z_lane0 = get_z_alt(layers.stage, order * 17 + 3, elevation=transform.elevation)
    z_lane1 = get_z_alt(layers.stage, order * 17 + 4, elevation=transform.elevation)
    z_a0 = get_z_alt(layers.stage, order * 17 + 5, elevation=transform.elevation)
    z_a1 = get_z_alt(layers.stage, order * 17 + 6, elevation=transform.elevation)
    z_a2 = get_z_alt(layers.stage, order * 17 + 7, elevation=transform.elevation)
    z_a3 = get_z_alt(layers.stage, order * 17 + 8, elevation=transform.elevation)
    z_b0 = get_z_alt(layers.stage, order * 17 + 9, elevation=transform.elevation)
    z_b1 = get_z_alt(layers.stage, order * 17 + 10, elevation=transform.elevation)
    z_b2 = get_z_alt(layers.stage, order * 17 + 11, elevation=transform.elevation)
    z_b3 = get_z_alt(layers.stage, order * 17 + 12, elevation=transform.elevation)
    z_a4 = get_z_alt(layers.stage, order * 17 + 13, elevation=transform.elevation)
    z_a4_edge = get_z_alt(layers.stage, order * 17 + 13.5, elevation=transform.elevation)
    z_b4 = get_z_alt(layers.stage, order * 17 + 14, elevation=transform.elevation)
    z_b4_edge = get_z_alt(layers.stage, order * 17 + 14.5, elevation=transform.elevation)
    z_single_a = get_z_alt(layers.stage, order * 17 + 15, elevation=transform.elevation)
    z_single_b = get_z_alt(layers.stage, order * 17 + 16, elevation=transform.elevation)

    f = JUDGE_LINE_BORDER_FACTOR

    def layout_lane_border(style: StageBorderStyle, edge: float, is_left: bool) -> Quad:
        border_w = border_style_width(style, 0.08, 0.04, 0.025)
        if style == StageBorderStyle.LIGHT:
            left = edge - border_w / 2
            right = edge + border_w / 2
        elif is_left:
            left = edge - border_w
            right = edge
        else:
            left = edge
            right = edge + border_w
        return layout_stage_lane(
            left,
            right,
            tilt_widened_edge(left, edge + 8 * (left - edge)),
            tilt_widened_edge(right, edge + 8 * (right - edge)),
        )

    def layout_border(
        style: Transition[StageBorderStyle],
        edge: float,
        is_left: bool,
        layout: Callable[[StageBorderStyle, float, bool], Quad],
    ) -> Quad:
        result = layout(style.start, edge, is_left)
        if style.start != style.end:
            result @= blend_border_layout(result, layout(style.end, edge, is_left), style.progress)
        return result

    def draw_border(style: StageBorderStyle, is_left: bool, q: Quad, z: ZIndexes, a: float):
        if a <= 0 or (q.bl == q.br and q.tl == q.tr):
            return
        match style:
            case StageBorderStyle.DEFAULT | StageBorderStyle.MEDIUM:
                if not is_left:
                    q = Quad(bl=q.br, br=q.bl, tl=q.tr, tr=q.tl)
                ActiveSkin.stage_border.draw(place(q), z=z.tuple, a=clamp(a, 0.0, 1.0))
            case StageBorderStyle.LIGHT:
                ActiveSkin.lane_divider.draw(place(q), z=z.tuple, a=clamp(a, 0.0, 1.0))
            case StageBorderStyle.DISABLED:
                pass
            case _:
                assert_never(style)

    def draw_dividers(division_size: int, parity: DivisionParity, pivot: float, z: ZIndexes, a: float):
        eps = 0.001
        parity_offset = division_size / 2 if parity == DivisionParity.ODD else 0
        shifted_pivot = pivot + parity_offset

        if division_size <= 0:
            return

        k_start = floor((l - shifted_pivot + eps) / division_size) + 1
        k_end = ceil((r - shifted_pivot - eps) / division_size) - 1

        for k in range(k_start, k_end + 1):
            pos = shifted_pivot + k * division_size
            layout = layout_stage_lane(
                pos - 0.0125,
                pos + 0.0125,
                tilt_widened_edge(pos - 0.0125, pos - 0.1),
                tilt_widened_edge(pos + 0.0125, pos + 0.1),
            )
            ActiveSkin.lane_divider.draw(place(layout), z=z.tuple, a=clamp(a, 0.0, 1.0))

    thickness_scale = lerp(1.0, clamp(1 / travel, 1, 4) if travel > 0 else 4, current_stage_tilt())
    judgment_divider_size = 0.014 * thickness_scale * tilt_width_factor(travel) * DynamicLayout.w_scale
    divider_depth_b = tilt_depth(1 + nh - nh / f + 0.001, travel)
    divider_depth_t = tilt_depth(1 - nh + nh / f - 0.001, travel)

    divider_offset = rotate_with_camera(Vec2(judgment_divider_size, 0))

    def layout_judgment_divider(lane: float):
        b = transformed_vec_at(lane, divider_depth_b)
        t = transformed_vec_at(lane, divider_depth_t)
        return Quad(
            bl=b - divider_offset,
            tl=t - divider_offset,
            tr=t + divider_offset,
            br=b + divider_offset,
        )

    def draw_judgment_dividers(
        sprites: JudgmentSpriteSet, half_offset: bool, pivot: float, z_lo: ZIndexes, z_hi: ZIndexes, a: float
    ):
        eps = 0.001
        shifted_pivot = pivot + (0.5 if half_offset else 0)

        k_start = floor(l - shifted_pivot + eps) + 1
        k_end = ceil(r - shifted_pivot - eps) - 1

        for k in range(k_start, k_end + 1):
            pos = shifted_pivot + k
            div_layout = place(layout_judgment_divider(pos))
            edge_weight = abs(pos - lane) / width if width > 0 else 0
            center_a, edge_a = crossfade_alphas(a, edge_weight)
            sprites.judgment_center.draw(div_layout, z=z_lo.tuple, a=center_a)
            sprites.judgment_edge.draw(div_layout, z=z_hi.tuple, a=edge_a)

    def layout_judgment_border(style: StageBorderStyle, edge: float, is_left: bool) -> Quad:
        result = +Quad
        if style == StageBorderStyle.LIGHT:
            result @= layout_judgment_divider(edge)
        else:
            border_w = max(0.0, min(1 / f / 2, width)) if style != StageBorderStyle.DISABLED else 0.0
            result @= perspective_rect(
                edge if is_left else edge - border_w,
                edge + border_w if is_left else edge,
                1 - nh + nh / f,
                1 + nh - nh / f,
                travel,
            )
        return result

    left_border_style = border_sprite_transition(left_layout_style)
    right_border_style = border_sprite_transition(right_layout_style)

    def draw_judgment_border(
        sprites: JudgmentSpriteSet, style: StageBorderStyle, is_left: bool, q: Quad, z: ZIndexes, a: float
    ):
        if a <= 0 or (q.bl == q.br and q.tl == q.tr):
            return
        match style:
            case StageBorderStyle.DEFAULT | StageBorderStyle.MEDIUM:
                if not is_left:
                    q = Quad(bl=q.br, br=q.bl, tl=q.tr, tr=q.tl)
                sprites.judgment_edge_left.draw(place(q), z=z.tuple, a=clamp(a, 0.0, 1.0))
            case StageBorderStyle.LIGHT:
                sprites.judgment_edge.draw(place(q), z=z.tuple, a=clamp(a, 0.0, 1.0))
            case StageBorderStyle.DISABLED:
                pass
            case _:
                assert_never(style)

    la = lane_alpha * (1 - fw)
    if la > 0:
        draw_crossfade(
            get_lane_background_sprite(lane_color.start),
            get_lane_background_sprite(lane_color.end),
            place(layout_stage_lane(l, r)),
            z_bg0_a,
            z_bg0_b,
            la,
            lane_color.progress,
            LANE_BACKGROUND_ALPHA,
        )

        left_border_layout = layout_border(left_layout_style, l, True, layout_lane_border)
        right_border_layout = layout_border(right_layout_style, r, False, layout_lane_border)
        p_left = left_border_style.progress
        if left_border_style.start == left_border_style.end:
            draw_border(left_border_style.start, True, left_border_layout, z_lane0, la)
        else:
            alpha_start, alpha_end = crossfade_alphas(la, p_left)
            draw_border(left_border_style.start, True, left_border_layout, z_lane0, alpha_start)
            draw_border(left_border_style.end, True, left_border_layout, z_lane1, alpha_end)

        p_right = right_border_style.progress
        if right_border_style.start == right_border_style.end:
            draw_border(right_border_style.start, False, right_border_layout, z_lane0, la)
        else:
            alpha_start, alpha_end = crossfade_alphas(la, p_right)
            draw_border(right_border_style.start, False, right_border_layout, z_lane0, alpha_start)
            draw_border(right_border_style.end, False, right_border_layout, z_lane1, alpha_end)

        la_div = la * division_line_alpha
        if la_div > 0:
            if division.start == division.end:
                draw_dividers(division.start.size, division.start.parity, pivot_lane, z_lane0, la_div)
            else:
                if w_div_start > 0:
                    draw_dividers(division.start.size, division.start.parity, pivot_lane, z_lane0, la_div * w_div_start)
                if w_div_end > 0:
                    draw_dividers(division.end.size, division.end.parity, pivot_lane, z_lane1, la_div * w_div_end)

    ja = judge_line_alpha
    ja_bar = ja * w_default
    ja_dec = ja_bar * (1 - fw)
    ja_single = ja * w_single_line

    if ja_bar > 0:
        bg_layout = place(perspective_rect(l_jl, r_jl, 1 - nh, 1 + nh, travel))
        draw_crossfade(
            sprites_a.judgment_background, sprites_b.judgment_background, bg_layout, z_bg1_a, z_bg1_b, ja_bar, c
        )

    p_left = left_border_style.progress
    p_right = right_border_style.progress

    start_has_half_offset = division.start.parity == DivisionParity.ODD and division.start.size % 2 == 1
    end_has_half_offset = division.end.parity == DivisionParity.ODD and division.end.size % 2 == 1
    judgment_dividers_same = start_has_half_offset == end_has_half_offset
    divider_sprites_same = (
        sprites_a.judgment_center.id == sprites_b.judgment_center.id
        and sprites_a.judgment_edge.id == sprites_b.judgment_edge.id
    )
    gradient_sprites_same = (
        sprites_a.judgment_gradient.id == sprites_b.judgment_gradient.id
        and sprites_a.judgment_edge.id == sprites_b.judgment_edge.id
    )
    border_sprites_same = (
        sprites_a.judgment_edge_left.id == sprites_b.judgment_edge_left.id
        and sprites_a.judgment_edge.id == sprites_b.judgment_edge.id
    )

    if ja_dec > 0:
        if judgment_dividers_same and divider_sprites_same:
            draw_judgment_dividers(sprites_a, start_has_half_offset, pivot_lane, z_a0, z_a1, ja_dec)
        elif judgment_dividers_same:
            alpha_a, alpha_b = crossfade_alphas(ja_dec, c)
            draw_judgment_dividers(sprites_a, start_has_half_offset, pivot_lane, z_a0, z_a1, alpha_a)
            draw_judgment_dividers(sprites_b, start_has_half_offset, pivot_lane, z_b0, z_b1, alpha_b)
        elif divider_sprites_same:
            draw_judgment_dividers(sprites_a, start_has_half_offset, pivot_lane, z_a0, z_a1, ja_dec * w_div_start)
            draw_judgment_dividers(sprites_a, end_has_half_offset, pivot_lane, z_a2, z_a3, ja_dec * w_div_end)
        else:
            alpha_aa, alpha_ba = crossfade_alphas(ja_dec * w_div_start, c)
            alpha_ab, alpha_bb = crossfade_alphas(ja_dec * w_div_end, c)
            if alpha_aa > 0:
                draw_judgment_dividers(sprites_a, start_has_half_offset, pivot_lane, z_a0, z_a1, alpha_aa)
            if alpha_ab > 0:
                draw_judgment_dividers(sprites_a, end_has_half_offset, pivot_lane, z_a2, z_a3, alpha_ab)
            if alpha_ba > 0:
                draw_judgment_dividers(sprites_b, start_has_half_offset, pivot_lane, z_b0, z_b1, alpha_ba)
            if alpha_bb > 0:
                draw_judgment_dividers(sprites_b, end_has_half_offset, pivot_lane, z_b2, z_b3, alpha_bb)

    if ja_bar > 0:
        bottom_l = place(perspective_rect(l_jl, lane, 1 + nh, 1 + nh - nh / f, travel))
        bottom_r = place(perspective_rect(r_jl, lane, 1 + nh, 1 + nh - nh / f, travel))
        top_l = place(perspective_rect(l_jl, lane, 1 - nh, 1 - nh + nh / f, travel))
        top_r = place(perspective_rect(r_jl, lane, 1 - nh, 1 - nh + nh / f, travel))

        def draw_gradient(sprites: JudgmentSpriteSet, z_grad: ZIndexes, z_edge: ZIndexes, a: float):
            grad_a, edge_a = crossfade_alphas(a, fw)
            if grad_a > 0:
                sprites.judgment_gradient.draw(bottom_l, z=z_grad.tuple, a=grad_a)
                sprites.judgment_gradient.draw(bottom_r, z=z_grad.tuple, a=grad_a)
                sprites.judgment_gradient.draw(top_l, z=z_grad.tuple, a=grad_a)
                sprites.judgment_gradient.draw(top_r, z=z_grad.tuple, a=grad_a)
            if edge_a > 0:
                sprites.judgment_edge.draw(bottom_l, z=z_edge.tuple, a=edge_a)
                sprites.judgment_edge.draw(bottom_r, z=z_edge.tuple, a=edge_a)
                sprites.judgment_edge.draw(top_l, z=z_edge.tuple, a=edge_a)
                sprites.judgment_edge.draw(top_r, z=z_edge.tuple, a=edge_a)

        alpha_a, alpha_b = ja_bar, 0.0
        if not gradient_sprites_same:
            alpha_a, alpha_b = crossfade_alphas(ja_bar, c)
        draw_gradient(sprites_a, z_a4, z_a4_edge, alpha_a)
        if alpha_b > 0:
            draw_gradient(sprites_b, z_b4, z_b4_edge, alpha_b)

    if ja_dec > 0:
        left_judgment_layout = layout_border(left_layout_style, l, True, layout_judgment_border)
        right_judgment_layout = layout_border(right_layout_style, r, False, layout_judgment_border)
        if border_sprites_same:
            border_alpha_a = ja_dec
            border_alpha_b = 0.0
        else:
            border_alpha_a, border_alpha_b = crossfade_alphas(ja_dec, c)

        if border_sprites_same and left_border_style.start == left_border_style.end:
            draw_judgment_border(sprites_a, left_border_style.start, True, left_judgment_layout, z_a0, ja_dec)
        else:
            alpha_aa, alpha_ab = crossfade_alphas(border_alpha_a, p_left)
            alpha_ba, alpha_bb = crossfade_alphas(border_alpha_b, p_left)
            if alpha_aa > 0:
                draw_judgment_border(sprites_a, left_border_style.start, True, left_judgment_layout, z_a0, alpha_aa)
            if alpha_ab > 0:
                draw_judgment_border(sprites_a, left_border_style.end, True, left_judgment_layout, z_a2, alpha_ab)
            if alpha_ba > 0:
                draw_judgment_border(sprites_b, left_border_style.start, True, left_judgment_layout, z_b0, alpha_ba)
            if alpha_bb > 0:
                draw_judgment_border(sprites_b, left_border_style.end, True, left_judgment_layout, z_b2, alpha_bb)

        if border_sprites_same and right_border_style.start == right_border_style.end:
            draw_judgment_border(sprites_a, right_border_style.start, False, right_judgment_layout, z_a0, ja_dec)
        else:
            alpha_aa, alpha_ab = crossfade_alphas(border_alpha_a, p_right)
            alpha_ba, alpha_bb = crossfade_alphas(border_alpha_b, p_right)
            if alpha_aa > 0:
                draw_judgment_border(sprites_a, right_border_style.start, False, right_judgment_layout, z_a0, alpha_aa)
            if alpha_ab > 0:
                draw_judgment_border(sprites_a, right_border_style.end, False, right_judgment_layout, z_a2, alpha_ab)
            if alpha_ba > 0:
                draw_judgment_border(sprites_b, right_border_style.start, False, right_judgment_layout, z_b0, alpha_ba)
            if alpha_bb > 0:
                draw_judgment_border(sprites_b, right_border_style.end, False, right_judgment_layout, z_b2, alpha_bb)

    if ja_single > 0:
        half_thick = nh / f / 2
        single_layout = place(perspective_rect(l_jl, r_jl, 1 - half_thick, 1 + half_thick, travel))
        draw_crossfade(
            sprites_a.judgment_single_line,
            sprites_b.judgment_single_line,
            single_layout,
            z_single_a,
            z_single_b,
            ja_single,
            c,
        )

    draw_per_stage_cover(l, r, lane_alpha, order, transform)


def draw_fallback_stage(
    lane: float,
    width: float,
    division_size: int,
    parity: DivisionParity,
    pivot: float,
    z: int,
    lane_alpha: float = 1,
    judge_line_alpha: float = 1,
    y_offset: float = 0,
    judge_line_style: Transition[JudgeLineStyle] | JudgeLineStyle = JudgeLineStyle.DEFAULT,
    full_width: float = 0,
    *,
    left_border_style: Transition[StageBorderStyle] | StageBorderStyle = StageBorderStyle.DEFAULT,
    right_border_style: Transition[StageBorderStyle] | StageBorderStyle = StageBorderStyle.DEFAULT,
    transform: StageScreenTransform,
):
    place = stage_placement(transform)

    judge_line_style = normalize_transition(judge_line_style)
    w_default = judge_line_style_weight(judge_line_style, JudgeLineStyle.DEFAULT)
    w_single_line = judge_line_style_weight(judge_line_style, JudgeLineStyle.SINGLE_LINE)
    travel = judge_line_travel(y_offset)
    nh = DynamicLayout.note_h
    l = lane - width
    r = lane + width
    fw = clamp(full_width, 0, 1)
    half_jl = lerp(width, FULL_WIDTH_HALF_EXTENT, fw)
    l_jl = lane - half_jl
    r_jl = lane + half_jl
    z_lo = get_z_alt(layers.stage, z * 4, elevation=transform.elevation)
    z_mid = get_z_alt(layers.stage, z * 4 + 1, elevation=transform.elevation)
    z_hi = get_z_alt(layers.stage, z * 4 + 2, elevation=transform.elevation)
    z_single = get_z_alt(layers.stage, z * 4 + 3, elevation=transform.elevation)
    la = lane_alpha * (1 - fw)
    ja = judge_line_alpha
    left_width = border_width(normalize_transition(left_border_style), 0.25, 0.125, 0.025)
    right_width = border_width(normalize_transition(right_border_style), 0.25, 0.125, 0.025)
    if la > 0:
        if left_width > 0:
            left = l - left_width
            top_left = tilt_widened_edge(left, l - 4 * left_width)
            ActiveSkin.stage_left_border.draw(
                place(layout_stage_lane(left, l, top_left=top_left)),
                z=z_mid.tuple,
                a=clamp(la, 0.0, 1.0),
            )
        if right_width > 0:
            right = r + right_width
            top_right = tilt_widened_edge(right, r + 4 * right_width)
            ActiveSkin.stage_right_border.draw(
                place(layout_stage_lane(r, right, top_right=top_right)),
                z=z_mid.tuple,
                a=clamp(la, 0.0, 1.0),
            )

        eps = 0.001
        parity_offset = division_size / 2 if parity == DivisionParity.ODD else 0
        shifted_pivot = pivot + parity_offset
        prev = l
        if division_size > 0:
            k_start = floor((l - shifted_pivot + eps) / division_size) + 1
            k_end = ceil((r - shifted_pivot - eps) / division_size) - 1
            for k in range(k_start, k_end + 1):
                pos = shifted_pivot + k * division_size
                ActiveSkin.lane.draw(place(layout_stage_lane(prev, pos)), a=clamp(la, 0.0, 1.0), z=z_lo.tuple)
                prev = pos
        ActiveSkin.lane.draw(place(layout_stage_lane(prev, r)), a=clamp(la, 0.0, 1.0), z=z_lo.tuple)

    if ja * w_default > 0:
        layout = place(perspective_rect(l_jl, r_jl, t=1 - nh, b=1 + nh, travel=travel))
        ActiveSkin.judgment_line.draw(layout, z=z_hi.tuple, a=clamp(ja * w_default, 0.0, 1.0))
    if ja * w_single_line > 0:
        half_thick = nh / JUDGE_LINE_BORDER_FACTOR / 2
        layout = place(perspective_rect(l_jl, r_jl, t=1 - half_thick, b=1 + half_thick, travel=travel))
        ActiveSkin.judgment_line.draw(layout, z=z_single.tuple, a=clamp(ja * w_single_line, 0.0, 1.0))

    draw_per_stage_cover(l, r, lane_alpha, z, transform)


def draw_per_stage_cover(l: float, r: float, lane_alpha: float, order: int, transform: StageScreenTransform):
    if not LevelConfig.dynamic_stages or lane_alpha <= 0:
        return
    if stage_cover_amount() <= 0 and hidden_amount() <= 0:
        return

    ca = lane_alpha
    place = stage_placement(transform)

    z_cover = get_z_alt(layers.cover, order * 4, elevation=transform.elevation)
    z_line = get_z_alt(layers.cover, order * 4 + 1, elevation=transform.elevation)
    z_hidden = get_z_alt(layers.cover, order * 4 + 2, elevation=transform.elevation)
    if stage_cover_amount() > 0:
        match Options.stage_cover_mode:
            case StageCoverMode.STAGE:
                layout = layout_stage_cover(l, r)
                ActiveSkin.cover.draw(place(layout), z=z_cover.tuple, a=clamp(Options.stage_cover_alpha * ca, 0.0, 1.0))
            case StageCoverMode.STAGE_AND_LINE:
                cover_layout, line_layout = layout_stage_cover_and_line(l, r)
                ActiveSkin.cover.draw(
                    place(cover_layout), z=z_cover.tuple, a=clamp(Options.stage_cover_alpha * ca, 0.0, 1.0)
                )
                ActiveSkin.guide_neutral.draw(place(line_layout), z=z_line.tuple, a=clamp(0.75 * ca, 0.0, 1.0))
            case StageCoverMode.FULL_WIDTH:
                pass
            case _:
                assert_never(Options.stage_cover_mode)
    if hidden_amount() > 0:
        layout = layout_hidden_cover(l, r)
        ActiveSkin.cover.draw(place(layout), z=z_hidden.tuple, a=clamp(ca, 0.0, 1.0))


def draw_stage_cover():
    if stage_cover_amount() > 0:
        match Options.stage_cover_mode:
            case StageCoverMode.STAGE:
                if not LevelConfig.dynamic_stages:
                    layout = layout_stage_cover()
                    ActiveSkin.cover.draw(layout, z=get_z(layers.cover).tuple, a=Options.stage_cover_alpha)
            case StageCoverMode.STAGE_AND_LINE:
                if not LevelConfig.dynamic_stages:
                    cover_layout, line_layout = layout_stage_cover_and_line()
                    ActiveSkin.cover.draw(cover_layout, z=get_z(layers.cover).tuple, a=Options.stage_cover_alpha)
                    ActiveSkin.guide_neutral.draw(line_layout, z=get_z(layers.cover, etc=1).tuple, a=0.75)
            case StageCoverMode.FULL_WIDTH:
                layout = layout_full_width_stage_cover()
                ActiveSkin.cover.draw(layout, z=get_z(layers.cover).tuple, a=Options.stage_cover_alpha)
            case _:
                assert_never(Options.stage_cover_mode)
    if hidden_amount() > 0 and not LevelConfig.dynamic_stages:
        layout = layout_hidden_cover()
        ActiveSkin.cover.draw(layout, z=get_z(layers.cover).tuple, a=1)


def play_lane_hit_effects(lane: float, sfx: bool = True, *, transform: StageScreenTransform):
    if sfx:
        play_lane_sfx(lane)
    play_lane_particle(lane, transform)


def play_lane_sfx(lane: float):
    if Options.sfx_enabled:
        Effects.stage.play(SFX_DISTANCE)


def schedule_lane_sfx(lane: float, target_time: float):
    if Options.sfx_enabled:
        Effects.stage.schedule(target_time, SFX_DISTANCE)


def play_lane_particle(lane: float, transform: StageScreenTransform):
    if Options.lane_effect_enabled:
        layout = transform.transform_quad(layout_particle_lane(lane, 0.5, compensate_overshoot=False))
        ActiveParticles.lane.spawn(layout, duration=0.3 / Options.effect_animation_speed)
