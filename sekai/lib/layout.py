from __future__ import annotations

from enum import IntEnum
from math import atan, ceil, cos, floor, inf, log, pi, sin
from typing import Any, Protocol, Self, assert_never, cast

from sonolus.script.archetype import EntityRef, get_archetype_by_name
from sonolus.script.debug import is_static_false, is_static_true
from sonolus.script.globals import level_data, level_memory
from sonolus.script.interval import Interval, clamp, lerp, remap, unlerp
from sonolus.script.quad import Quad, QuadLike, Rect
from sonolus.script.record import Record
from sonolus.script.runtime import aspect_ratio, background, is_play, is_watch, screen, set_background, time
from sonolus.script.values import swap
from sonolus.script.vec import Vec2

from sekai.lib import archetype_names
from sekai.lib.baseevent import get_event_as, next_event_time_in_list, query_event_list
from sekai.lib.ease import EaseType, eased_range, event_progress, is_in_step_ease
from sekai.lib.level_config import EngineRevision, LevelConfig
from sekai.lib.options import Options, StageCoverNoteSpeedCompensation

LANE_T = 47 / 850
LANE_B = 1176 / 850

NOTE_H = 75 / 850 / 2
# The project skins stretch the body to 2.325 times its height.
NOTE_BODY_HEIGHT_BOUND = 2.5
NOTE_EDGE_W = 0.25
NOTE_SLIM_EDGE_W = 0.125

TARGET_ASPECT_RATIO = 16 / 9

TEST_ASPECT_SCALE = 0.5

FIELD_T_FACTOR = 0.5 + 1.15875 * (47 / 1176)
FIELD_B_FACTOR = 0.5 - 1.15875 * (803 / 1176)
FIELD_W_FACTOR = (1.15875 * (1420 / 1176)) / TARGET_ASPECT_RATIO / 12

# Value between 0 and 1 where smaller values mean a 'harsher' approach with more acceleration.
APPROACH_SCALE = 1.06**-45

# Value above 1 where we cut off drawing sprites. Doesn't really matter as long as it's high enough,
# such that something like a flick arrow below the judge line isn't obviously suddenly cut off.
DEFAULT_APPROACH_CUTOFF = 5

# Avoid numerical instability at low tilt in the approach curve
APPROACH_TILT_LERP_MIN = 0.05

# Stage width at 0 tilt
STAGE_WIDTH_MID = (APPROACH_SCALE + 1) / 2
CAMERA_MIN_SIZE = 0.01
CAMERA_MIN_ZOOM = 0.01

# As tilt decreases, the vanishing point moves upward and we extend the stage toward it.
# This is a minimum tilt for this extension so the stage height stays finite at zero tilt.
STAGE_TILT_VANISH_MIN = 0.2


class FlickDirection(IntEnum):
    UP_OMNI = 0
    UP_LEFT = 1
    UP_RIGHT = 2
    DOWN_OMNI = 3
    DOWN_LEFT = 4
    DOWN_RIGHT = 5


class ZoomVerticalAlign(IntEnum):
    DEFAULT = 0
    CENTER = 1


class StageTransformAnchor(IntEnum):
    DEFAULT = 0
    CENTER = 1


class StageRotationCenter(IntEnum):
    MASK_CENTER = 0
    STAGE_CENTER = 1
    SCREEN_CENTER = 2
    VANISHING_POINT = 3


@level_data
class Layout:
    field_w: float
    field_h: float
    approach_start: float
    spawn_depth: float
    default_preempt: float
    cover_depth: float
    cutoff_depth: float
    changing_tilt: bool
    spawn_progress_start: float
    spawn_progress_cutoff: float
    flick_speed_threshold: float
    initial_background: Quad


class CameraInfo(Record):
    lane: float
    size: float
    zoom: float
    zoom_target_lane: float  # lane-space, for the preview timeline marker only
    zoom_target: Vec2  # screen-space zoom target
    zoom_anchor: Vec2  # screen-space anchor (encodes the vertical align)
    rotate: float
    stage_tilt: float


@level_memory
class DynamicLayout:
    camera: CameraInfo
    camera_version: int
    camera_cursor: EntityRef[Any]
    t: float
    w_scale: float
    h_scale: float
    x_translate: float
    rotate: float
    # Current-frame projection rotates by the negative of the camera angle.
    camera_cos: float
    camera_sin: float
    screen_y_extent: float
    flat_view_radius: float
    flat_progress_scale: float
    rotation_pivot: Vec2
    center_lift: float
    stage_tilt: float
    slice_start: float
    slice_spawn: float
    size_zoom: float
    note_h: float
    scaled_note_h: float
    progress_start: float
    progress_cutoff: float
    connector_start: float
    connector_cutoff: float
    width_offset: float
    lane_t: float
    safe_lane_t: float
    lane_b: float
    stage_lane_t: float
    stage_lane_b: float
    layout_ready: bool


class StageScreenTransform(Record):
    """Stage mapping after camera projection, with elevation for drawing order.

    We blend StageTransform components before composing this mapping.
    """

    a00: float
    a01: float
    a02: float
    a10: float
    a11: float
    a12: float
    elevation: float

    def apply(self, p: Vec2) -> Vec2:
        return Vec2(
            self.a00 * p.x + self.a01 * p.y + self.a02,
            self.a10 * p.x + self.a11 * p.y + self.a12,
        )

    def apply_vector(self, v: Vec2) -> Vec2:
        return Vec2(self.a00 * v.x + self.a01 * v.y, self.a10 * v.x + self.a11 * v.y)

    def apply_inverse(self, p: Vec2) -> Vec2:
        """Undo the stage mapping with a pseudoinverse if the stage has nearly or fully collapsed to a line."""
        result = +Vec2
        det = self.a00 * self.a11 - self.a01 * self.a10
        dx = p.x - self.a02
        dy = p.y - self.a12
        if abs(det) < 1e-8:
            # Rank-one pseudoinverse.
            norm = self.a00**2 + self.a01**2 + self.a10**2 + self.a11**2
            if norm >= 1e-8:
                result @= Vec2(
                    (self.a00 * dx + self.a10 * dy) / norm,
                    (self.a01 * dx + self.a11 * dy) / norm,
                )
        else:
            result @= Vec2(
                (self.a11 * dx - self.a01 * dy) / det,
                (self.a00 * dy - self.a10 * dx) / det,
            )
        return result

    def transform_quad(self, q: QuadLike) -> Quad:
        return Quad(
            bl=self.apply(q.bl),
            br=self.apply(q.br),
            tl=self.apply(q.tl),
            tr=self.apply(q.tr),
        )

    def billboard_rotation(self) -> Vec2:
        rotation = Vec2(self.a00 + self.a11, self.a10 - self.a01).normalize_or_zero()
        if rotation.x == 0 and rotation.y == 0:
            rotation @= Vec2(1, 0)
        return rotation

    def is_static_identity(self) -> bool:
        return (
            is_static_true(self.a00 == 1)
            and is_static_false(self.a01)
            and is_static_false(self.a02)
            and is_static_false(self.a10)
            and is_static_true(self.a11 == 1)
            and is_static_false(self.a12)
        )

    def transform_billboard(self, q: QuadLike, anchor: Vec2, *, rotation: Vec2 | None = None) -> Quad:
        """Transform a decoration's anchor and rotate the decoration without changing its size."""
        if self.is_static_identity():
            return Quad(bl=+q.bl, br=+q.br, tl=+q.tl, tr=+q.tr)
        if rotation is None:
            rotation = self.billboard_rotation()
        origin = self.apply(anchor)

        def place(p: Vec2) -> Vec2:
            offset = p - anchor
            return origin + Vec2(
                rotation.x * offset.x - rotation.y * offset.y,
                rotation.y * offset.x + rotation.x * offset.y,
            )

        return Quad(bl=place(q.bl), br=place(q.br), tl=place(q.tl), tr=place(q.tr))


IDENTITY_STAGE_SCREEN_TRANSFORM = StageScreenTransform(
    a00=1.0, a01=0.0, a02=0.0, a10=0.0, a11=1.0, a12=0.0, elevation=0.0
)


class StageTransform(Record):
    """Blendable components of a stage's screen transform for one camera state.

    The mapping applies elevation projection, rotation by `sr` about pivot
    `(px, py)`, then translation by `(tx, ty)`.
    """

    sr: float
    px: float
    py: float
    tx: float
    ty: float
    projection: StageScreenTransform

    def to_screen_transform(self) -> StageScreenTransform:
        """Compose the components for drawing and input geometry."""
        result = +StageScreenTransform
        if self.sr == 0.0:
            result @= self.projection
            result.a02 += self.tx
            result.a12 += self.ty
        else:
            cs = cos(self.sr)
            sn = sin(self.sr)
            p = self.projection
            result @= StageScreenTransform(
                a00=cs * p.a00 + sn * p.a10,
                a01=cs * p.a01 + sn * p.a11,
                a02=cs * p.a02 + sn * p.a12 + self.px * (1 - cs) - sn * self.py + self.tx,
                a10=-sn * p.a00 + cs * p.a10,
                a11=-sn * p.a01 + cs * p.a11,
                a12=-sn * p.a02 + cs * p.a12 + self.py * (1 - cs) + sn * self.px + self.ty,
                elevation=p.elevation,
            )
        return result


def identity_stage_transform() -> StageTransform:
    return StageTransform(sr=0.0, px=0.0, py=0.0, tx=0.0, ty=0.0, projection=+IDENTITY_STAGE_SCREEN_TRANSFORM)


def stage_transform_is_identity(st: StageTransform) -> bool:
    return st.sr == 0.0 and st.tx == 0.0 and st.ty == 0.0 and st.projection.elevation == 0.0


def elevation_projection(camera: LayoutTransform, elevation: float) -> StageScreenTransform:
    """Project stage elevation while keeping the perspective vanishing line fixed.

    One elevation unit raises the stage by one lane width. Before revision 2, the rise also scales with tilt.
    Limit elevation so the stage cannot flip.
    """
    result = +StageScreenTransform
    if elevation == 0.0:
        result @= IDENTITY_STAGE_SCREEN_TRANSFORM
    else:
        tilt = camera.stage_tilt
        tilt_factor = 1.0 if LevelConfig.revision >= EngineRevision.APPARENT_ELEVATION else tilt
        amount = elevation * camera.w_scale * tilt_factor
        if tilt > 0:
            amount = min(amount, -camera.h_scale / tilt)
        scale_delta = amount * tilt / camera.h_scale
        shift = amount * ((1 - tilt) * STAGE_WIDTH_MID - tilt * camera.t / camera.h_scale)
        cs = cos(camera.rotate)
        sn = sin(camera.rotate)
        result @= StageScreenTransform(
            a00=1 + scale_delta * sn * sn,
            a01=scale_delta * sn * cs,
            a02=shift * sn,
            a10=scale_delta * sn * cs,
            a11=1 + scale_delta * cs * cs,
            a12=shift * cs,
            elevation=amount / camera.w_scale / tilt_factor if tilt_factor > 0 else 0.0,
        )
    return result


def stage_rotation_pivot(camera: LayoutTransform) -> Vec2:
    # Both approach curves place the judgment line at depth 1 for every tilt.
    basis_depth = 1.0 - camera.stage_tilt
    return Vec2(
        camera.x_translate,
        basis_depth * camera.h_scale + camera.t,
    ).rotate(-camera.rotate)


def known_rotation_center(center: StageRotationCenter) -> StageRotationCenter:
    """Read an unknown rotation center as the mask center."""
    result = StageRotationCenter.MASK_CENTER
    if StageRotationCenter.STAGE_CENTER <= center <= StageRotationCenter.VANISHING_POINT and center == floor(center):
        result = center
    return result


def centered_judge_line_lift(camera: LayoutTransform) -> float:
    base_t = Layout.field_h * FIELD_T_FACTOR
    base_h = Layout.field_h * FIELD_B_FACTOR - base_t
    return camera.h_scale * (1.0 + base_t / base_h)


def rotation_center_fixed_point(
    camera: LayoutTransform, center_lift: float, anchor_weight: float, center: StageRotationCenter
) -> Vec2:
    """Return a rotation center on lane 0's axis that ignores elevation."""
    y = camera.h_scale + camera.t
    if center == StageRotationCenter.SCREEN_CENTER:
        # Where the CENTER anchor puts the judge line, with the anchor's own shift undone.
        y -= (1 - anchor_weight) * center_lift
    elif center == StageRotationCenter.VANISHING_POINT:
        # Where the lanes converge, held below the minimum tilt for extending the stage.
        y = -stage_extension(camera.stage_tilt) * camera.h_scale + camera.t
    return Vec2(camera.x_translate, y).rotate(-camera.rotate)


class RotationCenterTerms(Record):
    """A rotation center as `mask_weight * projection(mask) + fixed`."""

    mask_weight: float
    mask: Vec2
    fixed: Vec2

    def at(self, projection: StageScreenTransform) -> Vec2:
        result = +Vec2
        if self.mask_weight == 1.0:
            result @= projection.apply(self.mask) + self.fixed
        elif self.mask_weight == 0.0:
            result @= self.fixed
        else:
            result @= projection.apply(self.mask) * self.mask_weight + self.fixed
        return result


def rotation_center_terms(
    camera: LayoutTransform,
    width: float,
    mask_lane: float,
    start: StageRotationCenter,
    end: StageRotationCenter,
    progress: float,
    x_offset: float,
    y_offset: float,
    center_lift: float,
    anchor_weight: float,
) -> RotationCenterTerms:
    """Blend the rotation centers of two transform events by the transform progress."""
    start = known_rotation_center(start)
    end = known_rotation_center(end)
    start_mask = start == StageRotationCenter.MASK_CENTER
    end_mask = end == StageRotationCenter.MASK_CENTER
    mask_weight = 0.0
    fixed = +Vec2
    if start == end:
        if start_mask:
            mask_weight = 1.0
        else:
            fixed @= rotation_center_fixed_point(camera, center_lift, anchor_weight, start)
    elif start_mask:
        mask_weight = 1.0 - progress
        fixed @= rotation_center_fixed_point(camera, center_lift, anchor_weight, end) * progress
    elif end_mask:
        mask_weight = progress
        fixed @= rotation_center_fixed_point(camera, center_lift, anchor_weight, start) * (1.0 - progress)
    else:
        fixed @= lerp(
            rotation_center_fixed_point(camera, center_lift, anchor_weight, start),
            rotation_center_fixed_point(camera, center_lift, anchor_weight, end),
            progress,
        )
    if x_offset != 0.0 or y_offset != 0.0:
        fixed @= fixed + Vec2(x_offset * camera.w_scale, y_offset * camera.w_scale).rotate(-camera.rotate)
    return RotationCenterTerms(
        mask_weight=mask_weight,
        mask=Vec2(
            mask_lane * width * camera.w_scale + camera.x_translate,
            camera.h_scale + camera.t,
        ).rotate(-camera.rotate),
        fixed=fixed,
    )


def stage_offset(
    w_scale: float,
    x_lane_translate: float,
    y_lane_translate: float,
    center_weight: float,
    center_judge_y: float,
) -> Vec2:
    return Vec2(
        x_lane_translate * w_scale,
        y_lane_translate * w_scale - center_weight * center_judge_y,
    )


def compute_stage_transform(
    camera: LayoutTransform,
    stage_rotate: float,
    x_lane_translate: float,
    y_lane_translate: float,
    mask_lane: float,
    center_weight: float = 0.0,
    elevation: float = 0.0,
    rotation_center: StageRotationCenter = StageRotationCenter.MASK_CENTER,
    next_rotation_center: StageRotationCenter = StageRotationCenter.MASK_CENTER,
    rotation_center_progress: float = 0.0,
    rotation_center_x_offset: float = 0.0,
    rotation_center_y_offset: float = 0.0,
) -> StageTransform:
    projection = elevation_projection(camera, elevation)
    center_judge_y = centered_judge_line_lift(camera)
    offset = stage_offset(camera.w_scale, x_lane_translate, y_lane_translate, center_weight, center_judge_y).rotate(
        -camera.rotate
    )
    pivot = projection.apply(stage_rotation_pivot(camera))
    tx = offset.x
    ty = offset.y
    if stage_rotate != 0.0:
        width = width_factor_at_tilt(1.0, camera.stage_tilt)
        center = rotation_center_terms(
            camera,
            width,
            mask_lane,
            rotation_center,
            next_rotation_center,
            rotation_center_progress,
            rotation_center_x_offset,
            rotation_center_y_offset,
            center_judge_y,
            center_weight,
        ).at(projection)
        cs = cos(stage_rotate)
        sn = sin(stage_rotate)
        dx = center.x - pivot.x
        dy = center.y - pivot.y
        tx = offset.x + (1 - cs) * dx - sn * dy
        ty = offset.y + (1 - cs) * dy + sn * dx
    return StageTransform(sr=stage_rotate, px=pivot.x, py=pivot.y, tx=tx, ty=ty, projection=projection)


def stage_projection_blend_frac(a: StageScreenTransform, b: StageScreenTransform, frac: float) -> float:
    if 0.0 <= frac <= 1.0:
        return frac
    # Both projections use the same camera axis. Stop at zero height to avoid a flip.
    trace_a = a.a00 + a.a11
    trace_b = b.a00 + b.a11
    if trace_a != trace_b and lerp(trace_a, trace_b, frac) < 1.0:
        return (1.0 - trace_a) / (trace_b - trace_a)
    return frac


def blend_stage_transform(a: StageTransform, b: StageTransform, frac: float) -> StageTransform:
    projection_frac = stage_projection_blend_frac(a.projection, b.projection, frac)
    return StageTransform(
        sr=lerp(a.sr, b.sr, frac),
        px=lerp(a.px, b.px, frac),
        py=lerp(a.py, b.py, frac),
        tx=lerp(a.tx, b.tx, frac),
        ty=lerp(a.ty, b.ty, frac),
        projection=StageScreenTransform(
            a00=lerp(a.projection.a00, b.projection.a00, projection_frac),
            a01=lerp(a.projection.a01, b.projection.a01, projection_frac),
            a02=lerp(a.projection.a02, b.projection.a02, projection_frac),
            a10=lerp(a.projection.a10, b.projection.a10, projection_frac),
            a11=lerp(a.projection.a11, b.projection.a11, projection_frac),
            a12=lerp(a.projection.a12, b.projection.a12, projection_frac),
            elevation=lerp(a.projection.elevation, b.projection.elevation, projection_frac),
        ),
    )


class StageTransformParams(Record):
    """Stage parameters with combined note and stage elevation."""

    stage_rotate: float
    x_lane_translate: float
    y_lane_translate: float
    mask_lane: float
    center_weight: float
    elevation: float
    rotation_center: StageRotationCenter
    next_rotation_center: StageRotationCenter
    rotation_center_progress: float
    rotation_center_x_offset: float
    rotation_center_y_offset: float

    def has_transform(self) -> bool:
        return (
            self.stage_rotate != 0.0
            or self.x_lane_translate != 0.0
            or self.y_lane_translate != 0.0
            or self.center_weight != 0.0
            or self.elevation != 0.0
        )


def compute_stage_transform_at_elevation(
    camera: LayoutTransform, params: StageTransformParams, elevation: float
) -> StageTransform:
    return compute_stage_transform(
        camera,
        params.stage_rotate,
        params.x_lane_translate,
        params.y_lane_translate,
        params.mask_lane,
        params.center_weight,
        elevation,
        params.rotation_center,
        params.next_rotation_center,
        params.rotation_center_progress,
        params.rotation_center_x_offset,
        params.rotation_center_y_offset,
    )


def blend_stage_transform_at_elevation(
    camera: LayoutTransform,
    head: StageTransformParams,
    tail: StageTransformParams,
    frac: float,
    elevation: float,
) -> StageTransform:
    """Rebuild pivots and translations at a common elevation before blending."""
    return blend_stage_transform(
        compute_stage_transform_at_elevation(camera, head, elevation),
        compute_stage_transform_at_elevation(camera, tail, elevation),
        frac,
    )


def blend_stage_transform_over_elevation(
    camera: LayoutTransform,
    head: StageTransformParams,
    tail: StageTransformParams,
    frac: float,
    elevation_frac: float,
) -> StageTransform:
    """Interpolate elevation before projection clamps it, independently of lateral easing."""
    return blend_stage_transform_at_elevation(
        camera, head, tail, frac, lerp(head.elevation, tail.elevation, elevation_frac)
    )


class ElevationProjectionPreparation(Record):
    """Camera terms shared by stage and height projections within one draw."""

    w_scale: float
    h_scale: float
    tilt: float
    tilt_factor: float
    cs: float
    sn: float
    amount_limit: float
    shift_factor: float
    width: float
    center_judge_y: float
    pivot: Vec2

    def prepare(self, camera: LayoutTransform):
        self.w_scale = camera.w_scale
        self.h_scale = camera.h_scale
        self.tilt = camera.stage_tilt
        self.tilt_factor = 1.0 if LevelConfig.revision >= EngineRevision.APPARENT_ELEVATION else self.tilt
        self.cs = cos(camera.rotate)
        self.sn = sin(camera.rotate)
        if self.tilt > 0:
            self.amount_limit = -camera.h_scale / self.tilt
        self.shift_factor = (1 - self.tilt) * STAGE_WIDTH_MID - self.tilt * camera.t / camera.h_scale
        self.width = width_factor_at_tilt(1.0, camera.stage_tilt)
        self.center_judge_y = centered_judge_line_lift(camera)
        self.pivot @= stage_rotation_pivot(camera)

    def at(self, elevation: float) -> StageScreenTransform:
        amount = elevation * self.w_scale * self.tilt_factor
        if self.tilt > 0:
            amount = min(amount, self.amount_limit)
        scale_delta = amount * self.tilt / self.h_scale
        shift = amount * self.shift_factor
        return StageScreenTransform(
            a00=1 + scale_delta * self.sn * self.sn,
            a01=scale_delta * self.sn * self.cs,
            a02=shift * self.sn,
            a10=scale_delta * self.sn * self.cs,
            a11=1 + scale_delta * self.cs * self.cs,
            a12=shift * self.cs,
            elevation=amount / self.w_scale / self.tilt_factor if self.tilt_factor > 0 else 0.0,
        )


class StageTransformPreparation(Record):
    """Stage terms before height-dependent projection."""

    sr: float
    cs: float
    sn: float
    rotation_center: RotationCenterTerms
    offset: Vec2

    def prepare(self, camera: LayoutTransform, params: StageTransformParams, shared: ElevationProjectionPreparation):
        self.sr = params.stage_rotate
        self.cs = cos(params.stage_rotate)
        self.sn = sin(params.stage_rotate)
        self.rotation_center @= rotation_center_terms(
            camera,
            shared.width,
            params.mask_lane,
            params.rotation_center,
            params.next_rotation_center,
            params.rotation_center_progress,
            params.rotation_center_x_offset,
            params.rotation_center_y_offset,
            shared.center_judge_y,
            params.center_weight,
        )
        self.offset @= stage_offset(
            camera.w_scale,
            params.x_lane_translate,
            params.y_lane_translate,
            params.center_weight,
            shared.center_judge_y,
        ).rotate(-camera.rotate)

    def at(self, projection: StageScreenTransform, unprojected_pivot: Vec2) -> StageTransform:
        center = self.rotation_center.at(projection)
        pivot = projection.apply(unprojected_pivot)
        dx = center.x - pivot.x
        dy = center.y - pivot.y
        tx = self.offset.x + (1 - self.cs) * dx - self.sn * dy
        ty = self.offset.y + (1 - self.cs) * dy + self.sn * dx
        return StageTransform(sr=self.sr, px=pivot.x, py=pivot.y, tx=tx, ty=ty, projection=projection)


class NoteElevationPreparation(Record):
    """Endpoint stages and attachment height rules for one draw."""

    head: StageTransformPreparation
    tail: StageTransformPreparation
    attached: bool
    time_parent: bool
    frac: float
    effective_elevation: float
    head_elevation: float
    tail_elevation: float

    def at(self, projection: ElevationProjectionPreparation, elevation: float) -> StageTransform:
        head_elevation = elevation
        tail_elevation = elevation
        if self.attached and self.time_parent:
            delta = elevation - self.effective_elevation
            head_elevation = self.head_elevation + delta
            tail_elevation = self.tail_elevation + delta
        result = self.head.at(projection.at(head_elevation), projection.pivot)
        if self.attached:
            result @= blend_stage_transform(
                result,
                self.tail.at(projection.at(tail_elevation), projection.pivot),
                self.frac,
            )
        return result


class ElevationTransformPreparation(Record):
    """Lazily prepared state shared by connector sampling and emission."""

    ready: bool
    projection: ElevationProjectionPreparation
    head: NoteElevationPreparation
    tail: NoteElevationPreparation

    def at(self, interp_frac: float, elevation_frac: float) -> StageTransform:
        elevation = lerp(self.head.effective_elevation, self.tail.effective_elevation, elevation_frac)
        return blend_stage_transform(
            self.head.at(self.projection, elevation),
            self.tail.at(self.projection, elevation),
            interp_frac,
        )


class NoteStageParams(Record):
    head: StageTransformParams
    tail: StageTransformParams
    frac: float

    def has_transform(self) -> bool:
        return self.head.has_transform() or (self.frac != 0.0 and self.tail.has_transform())

    def screen_transform(self, camera: LayoutTransform) -> StageScreenTransform:
        result = +StageScreenTransform
        if self.has_transform():
            transform = +StageTransform
            transform @= compute_stage_transform_at_elevation(camera, self.head, self.head.elevation)
            if self.frac != 0.0:
                transform @= blend_stage_transform(
                    transform,
                    compute_stage_transform_at_elevation(camera, self.tail, self.tail.elevation),
                    self.frac,
                )
            result @= transform.to_screen_transform()
        else:
            result @= IDENTITY_STAGE_SCREEN_TRANSFORM
        return result


def stage_aspect_ratio_locked() -> bool:
    return Options.lock_stage_aspect_ratio or LevelConfig.has_stage_transforms


def stage_cover_amount() -> float:
    if LevelConfig.has_stage_transforms:
        return 0.0
    return Options.stage_cover


def hidden_amount() -> float:
    if LevelConfig.has_stage_transforms:
        return 0.0
    return Options.hidden


def init_layout():
    if stage_aspect_ratio_locked():
        if aspect_ratio() > TARGET_ASPECT_RATIO:
            field_w = screen().h * TARGET_ASPECT_RATIO
            field_h = screen().h
        else:
            field_w = screen().w
            field_h = screen().w / TARGET_ASPECT_RATIO
    else:
        field_w = screen().w
        field_h = screen().h

    Layout.field_w = field_w
    Layout.field_h = field_h

    Layout.approach_start = 0.0

    # Store the cover and drawing cutoff depths. These depths stay fixed as tilt changes.
    # Each frame, refresh_layout() uses them to calculate progress bounds for the current tilt.
    cover = stage_cover_amount()
    hidden = hidden_amount()
    if cover:
        Layout.cover_depth = lerp(APPROACH_SCALE, 1.0, cover)
    else:
        Layout.cover_depth = APPROACH_SCALE
    if hidden:
        Layout.cutoff_depth = lerp(1.0, APPROACH_SCALE, hidden)
    else:
        Layout.cutoff_depth = DEFAULT_APPROACH_CUTOFF

    if cover and Options.stage_cover_scroll_speed_compensation != StageCoverNoteSpeedCompensation.OFF:
        target_travel = lerp(APPROACH_SCALE, 1.0, cover)
        candidate = inverse_approach_full_tilt(target_travel)
        Layout.approach_start = clamp(candidate, 0, 0.99)

    # Camera tilt can change each frame, but the depth at spawn stays fixed.
    Layout.spawn_depth = approach_curve_base(Layout.approach_start)
    Layout.default_preempt = preempt_time()

    Layout.changing_tilt = False
    bg = background()
    if is_play() or is_watch():
        max_rotation = prepare_camera_track()
        background_zoom = background_camera_zoom(bg, max_rotation)
    else:
        background_zoom = 1.0
    Layout.initial_background = bg.scale_centered(Vec2(background_zoom, background_zoom))

    refresh_layout()

    visibility = _compute_conservative_progress_bounds()
    Layout.spawn_progress_start = visibility.start
    Layout.spawn_progress_cutoff = visibility.end

    Layout.flick_speed_threshold = 2 * DynamicLayout.w_scale


class CameraChangeLike(Protocol):
    time: float
    lane: float
    size: float
    zoom: float
    zoom_target_lane: float
    zoom_target_y: float
    zoom_vertical_align: ZoomVerticalAlign
    zoom_target: Vec2
    rotate: float
    stage_tilt: float
    tilt_until: float
    approach_start: float
    ease: EaseType
    next_ref: EntityRef
    prev_ref: EntityRef

    @classmethod
    def at(cls, index: int) -> Self: ...

    @property
    def index(self) -> int: ...


class InitializationLike(Protocol):
    first_camera_ref: EntityRef

    @classmethod
    def at(cls, index: int) -> Self: ...


def _camera_change_archetype() -> type[CameraChangeLike]:
    return cast(type[CameraChangeLike], get_archetype_by_name(archetype_names.CAMERA_CHANGE))


def _initialization_archetype() -> type[InitializationLike]:
    return cast(type[InitializationLike], get_archetype_by_name(archetype_names.INITIALIZATION))


def prepare_camera_track() -> float:
    """Project authored zoom targets once after layout setup and bound camera rotation."""
    result = 0.0
    first_camera_ref = _initialization_archetype().at(0).first_camera_ref
    if first_camera_ref.index <= 0:
        return result
    camera_archetype = _camera_change_archetype()
    ref = +first_camera_ref
    while ref.index > 0:
        camera = get_event_as(ref, camera_archetype)
        camera.zoom_target @= camera_zoom_target_at(
            camera.lane,
            max(CAMERA_MIN_SIZE, camera.size),
            camera.zoom_target_lane,
            camera.zoom_target_y,
            camera.stage_tilt,
        )
        result = max(result, abs(camera.rotate))
        if camera.next_ref.index <= 0:
            break
        following = get_event_as(camera.next_ref, camera_archetype)
        lower, upper = eased_range(camera.rotate, following.rotate, camera.ease)
        result = max(result, -lower, upper)
        if camera.stage_tilt != following.stage_tilt:
            Layout.changing_tilt = True
        ref.index = camera.next_ref.index

    if Layout.changing_tilt:
        prepare_tilt_windows(ref)
    return result


def prepare_tilt_windows(last: EntityRef):
    """Keep the same approach bound across camera moves that leave tilt unchanged."""
    ref = +last
    until = inf
    start = 0.0
    while ref.index > 0:
        camera = get_event_as(ref, _camera_change_archetype())
        changed = camera.next_ref.index <= 0
        if camera.next_ref.index > 0:
            following = get_event_as(camera.next_ref, _camera_change_archetype())
            if camera.stage_tilt != following.stage_tilt:
                changed = True
                until = following.time if is_in_step_ease(camera.ease) else camera.time
        if changed:
            start = approach_progress_start(stage_extension(camera.stage_tilt), camera.stage_tilt)
        camera.approach_start = start
        camera.tilt_until = until
        ref.index = camera.prev_ref.index


def background_camera_zoom(bg: QuadLike, max_rotation: float) -> float:
    first_camera_ref = _initialization_archetype().at(0).first_camera_ref
    if first_camera_ref.index <= 0:
        return 1.0
    a = aspect_ratio()
    b = 1.0
    bw = abs(bg.br.x - bg.bl.x) / 2
    bh = abs(bg.tl.y - bg.bl.y) / 2

    theta = min(max_rotation, pi / 2)
    diag = (a * a + b * b) ** 0.5
    cover_x = diag if theta >= atan(b / a) else a * cos(theta) + b * sin(theta)
    cover_y = diag if theta >= atan(a / b) else a * sin(theta) + b * cos(theta)

    raised_target = camera_zoom_target_at(0.0, 6.0, 0.0, 0.5, 0.0)
    raised_anchor = camera_zoom_anchor(ZoomVerticalAlign.CENTER)
    lane_target = camera_zoom_target_at(0.0, 6.0, 1.0, 0.0, 1.0)
    lane_anchor = camera_zoom_anchor(ZoomVerticalAlign.DEFAULT)
    margin_x = max(abs(raised_target.x - raised_anchor.x), abs(lane_target.x - lane_anchor.x))
    margin_y = max(abs(raised_target.y - raised_anchor.y), abs(lane_target.y - lane_anchor.y))

    return max((cover_x + margin_x) / bw, (cover_y + margin_y) / bh, 1.0)


def get_camera_info(
    target_time: float | None = None, right_limit: bool = False, exact: bool = False, *, cursor: EntityRef | None = None
) -> CameraInfo:
    result = +CameraInfo
    first_camera_ref = _initialization_archetype().at(0).first_camera_ref
    if first_camera_ref.index <= 0:
        result @= CameraInfo(
            lane=0.0,
            size=6.0,
            zoom=1.0,
            zoom_target_lane=0.0,
            zoom_target=Vec2(0.0, 0.0),
            zoom_anchor=Vec2(0.0, 0.0),
            rotate=0.0,
            stage_tilt=1.0,
        )
        return result
    t = time() if target_time is None else target_time
    camera_a_ref, camera_b_ref = query_event_list(
        first_camera_ref, t, lambda e: e.time, strict=not right_limit, cursor=cursor
    )
    # Outside the keyframe range, use the nearest endpoint without interpolation.
    if camera_a_ref.index <= 0:
        camera_a_ref.index = camera_b_ref.index
        camera_b_ref.index = 0
    camera_archetype = _camera_change_archetype()
    camera_a = get_event_as(camera_a_ref, camera_archetype)
    size_a = max(CAMERA_MIN_SIZE, camera_a.size)
    # Preview displays lane-space targets and does not initialize a playfield.
    ta = camera_a.zoom_target if is_play() or is_watch() else Vec2(0, 0)
    aa = camera_zoom_anchor(camera_a.zoom_vertical_align)
    if camera_b_ref.index > 0:
        camera_b = get_event_as(camera_b_ref, camera_archetype)
        p = event_progress(camera_a.ease, t, camera_a.time, camera_b.time, right_limit, exact)
        tb = camera_b.zoom_target if is_play() or is_watch() else Vec2(0, 0)
        ab = camera_zoom_anchor(camera_b.zoom_vertical_align)
        result @= CameraInfo(
            lane=lerp(camera_a.lane, camera_b.lane, p),
            size=max(CAMERA_MIN_SIZE, lerp(camera_a.size, camera_b.size, p)),
            zoom=max(CAMERA_MIN_ZOOM, lerp(camera_a.zoom, camera_b.zoom, p)),
            zoom_target_lane=lerp(camera_a.zoom_target_lane, camera_b.zoom_target_lane, p),
            zoom_target=Vec2(lerp(ta.x, tb.x, p), lerp(ta.y, tb.y, p)),
            zoom_anchor=Vec2(lerp(aa.x, ab.x, p), lerp(aa.y, ab.y, p)),
            rotate=lerp(camera_a.rotate, camera_b.rotate, p),
            stage_tilt=lerp(camera_a.stage_tilt, camera_b.stage_tilt, p),
        )
        return result
    result @= CameraInfo(
        lane=camera_a.lane,
        size=size_a,
        zoom=camera_a.zoom,
        zoom_target_lane=camera_a.zoom_target_lane,
        zoom_target=ta,
        zoom_anchor=aa,
        rotate=camera_a.rotate,
        stage_tilt=camera_a.stage_tilt,
    )
    return result


def get_next_camera_event_time(t: float) -> float:
    result = 1e8
    first_camera_ref = _initialization_archetype().at(0).first_camera_ref
    if first_camera_ref.index > 0:
        a_ref, b_ref = query_event_list(first_camera_ref, t, lambda e: e.time)
        result = min(result, next_event_time_in_list(a_ref, b_ref, _camera_change_archetype(), t))
    return result


def test_aspect_active() -> bool:
    return Options.test_aspect_ratio and (is_watch() or (is_play() and Options.allow_debug_options_in_play_mode))


def update_layout():
    if not LevelConfig.dynamic_stages:
        return
    # A Stage may enable dynamic layout after initialization. Refresh once on the first frame.
    if DynamicLayout.layout_ready and _initialization_archetype().at(0).first_camera_ref.index <= 0:
        return
    refresh_layout()
    DynamicLayout.layout_ready = True


def refresh_layout():
    camera = +CameraInfo
    if is_play() or is_watch():
        camera @= get_camera_info(right_limit=True, cursor=DynamicLayout.camera_cursor)
        if DynamicLayout.layout_ready and camera == DynamicLayout.camera:
            return
        DynamicLayout.camera @= camera
        # Version zero belongs to newly spawned effects.
        DynamicLayout.camera_version += 1
    else:
        camera @= CameraInfo(
            lane=0.0,
            size=6.0,
            zoom=1.0,
            zoom_target_lane=0.0,
            zoom_target=Vec2(0.0, 0.0),
            zoom_anchor=Vec2(0.0, 0.0),
            rotate=0.0,
            stage_tilt=1.0,
        )

    base = base_layout_transform(camera)
    DynamicLayout.t = base.t
    DynamicLayout.w_scale = base.w_scale
    DynamicLayout.h_scale = base.h_scale
    DynamicLayout.x_translate = base.x_translate
    DynamicLayout.rotate = base.rotate
    DynamicLayout.stage_tilt = base.stage_tilt
    DynamicLayout.size_zoom = base.size_zoom
    tilt = current_stage_tilt()

    # All current-frame projections use the same approach slice.
    if 0.0 < tilt < 1.0:
        DynamicLayout.slice_start, DynamicLayout.slice_spawn = approach_slice_window(tilt, Layout.spawn_depth)

    DynamicLayout.width_offset = (1 - tilt) * STAGE_WIDTH_MID
    DynamicLayout.safe_lane_t = (1e-4 - DynamicLayout.width_offset) / max(tilt, 1e-6)
    vanish_ext = stage_extension(tilt)
    DynamicLayout.lane_t = LANE_T - vanish_ext
    DynamicLayout.lane_b = LANE_B + vanish_ext
    if LevelConfig.dynamic_stages:
        DynamicLayout.stage_lane_t = LANE_T - vanish_ext * 0.9
        DynamicLayout.stage_lane_b = LANE_B + vanish_ext + 3
    else:
        DynamicLayout.stage_lane_t = LANE_T - vanish_ext
        DynamicLayout.stage_lane_b = LANE_B + vanish_ext

    base_note_h = NOTE_H * (0.6 * base.size_zoom + 0.4)
    flat_note_h = STAGE_WIDTH_MID * DynamicLayout.w_scale / (2 * abs(DynamicLayout.h_scale))
    DynamicLayout.note_h = lerp(flat_note_h, base_note_h, tilt)

    if is_play() or is_watch():
        apply_camera_zoom(base, camera.zoom, camera.zoom_target, camera.zoom_anchor, camera.rotate)

    if test_aspect_active():
        DynamicLayout.t = DynamicLayout.t * TEST_ASPECT_SCALE
        DynamicLayout.w_scale = DynamicLayout.w_scale * TEST_ASPECT_SCALE
        DynamicLayout.h_scale = DynamicLayout.h_scale * TEST_ASPECT_SCALE
        DynamicLayout.x_translate = DynamicLayout.x_translate * TEST_ASPECT_SCALE
        set_background(background().scale(Vec2(TEST_ASPECT_SCALE, TEST_ASPECT_SCALE)))

    DynamicLayout.camera_cos = cos(-DynamicLayout.rotate)
    DynamicLayout.camera_sin = sin(-DynamicLayout.rotate)
    # Project the viewport onto the unrotated camera y axis.
    DynamicLayout.screen_y_extent = abs(DynamicLayout.camera_cos) + aspect_ratio() * abs(DynamicLayout.camera_sin)
    current = current_layout_transform()
    DynamicLayout.rotation_pivot @= stage_rotation_pivot(current)
    DynamicLayout.flat_view_radius = inf
    if tilt == 0:
        # Bound every rotation of a flat lane around the camera pivot.
        pivot = DynamicLayout.rotation_pivot
        radius = ((aspect_ratio() + abs(pivot.x)) ** 2 + (1 + abs(pivot.y)) ** 2) ** 0.5
        lane_width = STAGE_WIDTH_MID * DynamicLayout.w_scale
        DynamicLayout.flat_view_radius = (radius + 0.01) / lane_width
        DynamicLayout.flat_progress_scale = abs((1 - Layout.spawn_depth) * DynamicLayout.h_scale) / lane_width
    DynamicLayout.center_lift = centered_judge_line_lift(current)
    DynamicLayout.scaled_note_h = DynamicLayout.note_h * DynamicLayout.h_scale

    DynamicLayout.progress_start = approach_progress_start(vanish_ext)
    DynamicLayout.progress_cutoff = inverse_approach(Layout.cutoff_depth)
    # Connectors without rotation or vertical translation share these screen bounds.
    start, end = DynamicLayout.progress_start, DynamicLayout.progress_cutoff
    if DynamicLayout.rotate == 0:
        start, end = clip_progress_to_screen(start, end, DynamicLayout.t)
    DynamicLayout.connector_start, DynamicLayout.connector_cutoff = start, end


def clip_progress_to_screen(start: float, end: float, y_offset: float) -> tuple[float, float]:
    """Clip along the approach curve when only progress affects screen y."""
    y_scale = DynamicLayout.h_scale
    if abs(y_scale) >= 1e-8:
        start_travel = approach(start)
        end_travel = approach(end)
        # Leave a small margin for the numerical inverse at low stage tilt.
        screen_start = (screen().b - 1e-4 - y_offset) / y_scale
        screen_end = (screen().t + 1e-4 - y_offset) / y_scale
        travel_min = min(screen_start, screen_end)
        travel_max = max(screen_start, screen_end)
        if max(start_travel, end_travel) <= travel_min or min(start_travel, end_travel) >= travel_max:
            end = start
        else:
            # Only invert travel values within the connector's span. Values outside
            # the approach curve's domain, such as above the vanishing point, have no inverse.
            clipped_start = clamp(start_travel, travel_min, travel_max)
            clipped_end = clamp(end_travel, travel_min, travel_max)
            progress_min = min(start, end)
            progress_max = max(start, end)
            if clipped_start != start_travel:
                start = clamp(inverse_approach(clipped_start), progress_min, progress_max)
            if clipped_end != end_travel:
                end = clamp(inverse_approach(clipped_end), progress_min, progress_max)
    return start, end


def camera_zoom_target_at(lane: float, size: float, target_lane: float, target_y: float, tilt: float) -> Vec2:
    size_zoom = 6.0 / size
    w = Layout.field_w * FIELD_W_FACTOR * size_zoom
    t_top = Layout.field_h * FIELD_T_FACTOR
    b = Layout.field_h * FIELD_B_FACTOR
    travel = approach(1 - target_y, tilt)
    target_total_lane = lane + target_lane
    return Vec2(target_total_lane * width_factor_at_tilt(travel, tilt) * w - lane * w, travel * (b - t_top) + t_top)


def camera_zoom_anchor(align: ZoomVerticalAlign) -> Vec2:
    if align == ZoomVerticalAlign.CENTER:
        anchor_y = 0.0
    else:
        anchor_y = Layout.field_h * FIELD_B_FACTOR
    return Vec2(0.0, anchor_y)


def apply_camera_zoom(transform: LayoutTransform, zoom: float, target: Vec2, anchor: Vec2, rotate: float = 0.0):
    zoomed = zoomed_layout_transform(transform, zoom, target, anchor, rotate)
    DynamicLayout.t = zoomed.t
    DynamicLayout.w_scale = zoomed.w_scale
    DynamicLayout.h_scale = zoomed.h_scale
    DynamicLayout.x_translate = zoomed.x_translate
    DynamicLayout.rotate = zoomed.rotate
    bg = Layout.initial_background
    rot = -rotate
    set_background(
        Quad(
            bl=Vec2(zoom * (bg.bl.x - target.x) + anchor.x, zoom * (bg.bl.y - target.y) + anchor.y).rotate(rot),
            br=Vec2(zoom * (bg.br.x - target.x) + anchor.x, zoom * (bg.br.y - target.y) + anchor.y).rotate(rot),
            tl=Vec2(zoom * (bg.tl.x - target.x) + anchor.x, zoom * (bg.tl.y - target.y) + anchor.y).rotate(rot),
            tr=Vec2(zoom * (bg.tr.x - target.x) + anchor.x, zoom * (bg.tr.y - target.y) + anchor.y).rotate(rot),
        )
    )


def current_stage_tilt() -> float:
    if is_play() or is_watch():
        return DynamicLayout.stage_tilt
    return 1.0


def approach_curve_base(x: float) -> float:
    if Options.alternative_approach_curve:
        d_0 = 1 / APPROACH_SCALE
        d_1 = 2.5
        v_1 = (d_0 - d_1) / d_1**2
        d = 1 / lerp(d_0, d_1, x) if x < 1 else 1 / d_1 + v_1 * (x - 1)
        return remap(1 / d_0, 1 / d_1, APPROACH_SCALE, 1, d)
    return APPROACH_SCALE ** (1 - x)


def inverse_approach_curve_base(approach_value: float) -> float:
    if Options.alternative_approach_curve:
        d_0 = 1 / APPROACH_SCALE
        d_1 = 2.5
        v_1 = (d_0 - d_1) / d_1**2
        d = remap(APPROACH_SCALE, 1, 1 / d_0, 1 / d_1, approach_value)
        if d <= 1 / d_1:
            raw = (1 / d - d_0) / (d_1 - d_0)
        else:
            raw = 1 + (d - 1 / d_1) / v_1
    else:
        raw = 1 - log(approach_value) / log(APPROACH_SCALE)
    return raw


def approach_slice_window(tilt: float | None, spawn_depth: float) -> tuple[float, float]:
    if tilt is None:
        # The current frame uses the window prepared with Layout.spawn_depth.
        return DynamicLayout.slice_start, DynamicLayout.slice_spawn
    tilt = max(tilt, APPROACH_TILT_LERP_MIN)
    w_judge = width_factor_at_tilt(1.0, tilt)
    spawn_fraction = tilt * (1.0 - spawn_depth) / w_judge
    slice_spawn = 1.0 - spawn_fraction
    return inverse_approach_curve_base(slice_spawn), slice_spawn


def inverse_approach_slice(travel: float, tilt: float | None, spawn_depth: float) -> float:
    start, slice_spawn = approach_slice_window(tilt, spawn_depth)
    raw = remap(spawn_depth, 1.0, slice_spawn, 1.0, travel)
    return unlerp(start, 1.0, inverse_approach_curve_base(raw))


def approach(progress: float, tilt: float | None = None) -> float:
    stage_tilt = current_stage_tilt() if tilt is None else tilt
    if stage_tilt >= 1.0:
        return approach_curve_base(lerp(Layout.approach_start, 1.0, progress))
    if stage_tilt <= 0.0:
        return lerp(Layout.spawn_depth, 1.0, progress)

    start, slice_spawn = approach_slice_window(tilt, Layout.spawn_depth)
    return _approach_on_slice(progress, stage_tilt, start, slice_spawn)


def _approach_on_slice(progress: float, stage_tilt: float, start: float, slice_spawn: float) -> float:
    travel = approach_curve_base(lerp(start, 1.0, progress))
    sliced = remap(slice_spawn, 1.0, Layout.spawn_depth, 1.0, travel)
    if stage_tilt < APPROACH_TILT_LERP_MIN:
        linear = lerp(Layout.spawn_depth, 1.0, progress)
        return lerp(linear, sliced, stage_tilt / APPROACH_TILT_LERP_MIN)
    return sliced


def judge_line_travel(y_offset: float, tilt: float | None = None) -> float:
    """Use unit depth for an unshifted judgment line on either approach curve."""
    if y_offset == 0:
        return 1.0
    return approach(1 - y_offset, tilt)


def inverse_approach_full_tilt(approach_value: float) -> float:
    return unlerp(Layout.approach_start, 1.0, inverse_approach_curve_base(approach_value))


def inverse_approach(approach_value: float, tilt: float | None = None) -> float:
    stage_tilt = current_stage_tilt() if tilt is None else tilt
    if stage_tilt >= 1.0:
        return inverse_approach_full_tilt(approach_value)
    if stage_tilt <= 0.0:
        return clamp(unlerp(Layout.spawn_depth, 1.0, approach_value), -8.0, 8.0)
    if stage_tilt < APPROACH_TILT_LERP_MIN:
        # Only the blend between the linear and curved approaches needs a search.
        start, slice_spawn = approach_slice_window(tilt, Layout.spawn_depth)
        lo = -8.0
        hi = 8.0
        for _ in range(20):
            mid = (lo + hi) / 2
            too_low = _approach_on_slice(mid, stage_tilt, start, slice_spawn) < approach_value
            lo = mid if too_low else lo
            hi = hi if too_low else mid
        return (lo + hi) / 2
    return inverse_approach_slice(approach_value, tilt, Layout.spawn_depth)


def stage_extension(tilt: float) -> float:
    tilt = max(tilt, STAGE_TILT_VANISH_MIN)
    return (1 - tilt) * STAGE_WIDTH_MID / tilt


def approach_progress_start(extension: float, tilt: float | None = None) -> float:
    depth = Layout.cover_depth if stage_cover_amount() else Layout.cover_depth - extension
    return inverse_approach(depth, tilt)


def _compute_conservative_progress_bounds() -> Interval:
    """Bound spawn progress for tilt, stage cover, and drawing cutoffs.

    Stage y offsets are handled separately by the spawn search.
    """
    if Layout.changing_tilt:
        # The minimum tilt for extending the stage covers the longest approach.
        if stage_cover_amount():
            lower = 0.0
        else:
            vanish_ext = stage_extension(STAGE_TILT_VANISH_MIN)
            lower = inverse_approach_slice(APPROACH_SCALE - vanish_ext, STAGE_TILT_VANISH_MIN, APPROACH_SCALE)
        # Past the judgment line, the flat stage gives the largest progress at the cutoff.
        upper = max(1.0, (Layout.cutoff_depth - Layout.spawn_depth) / (1 - Layout.spawn_depth))
    else:
        lower = DynamicLayout.progress_start
        upper = DynamicLayout.progress_cutoff
    return Interval(min(lower, -3.0), max(upper, 3.0))


def camera_approach_window(t: float) -> tuple[float, float]:
    """Return the approach start and the next time the tilt can change."""
    start, until = DynamicLayout.progress_start, inf
    if Layout.changing_tilt:
        first = _initialization_archetype().at(0).first_camera_ref
        ref, _ = query_event_list(first, t, lambda e: e.time)
        if ref.index <= 0:
            ref.index = first.index
        camera = get_event_as(ref, _camera_change_archetype())
        start, until = camera.approach_start, camera.tilt_until
    return start, until


def conservative_progress_bounds() -> Interval:
    return Interval(Layout.spawn_progress_start, Layout.spawn_progress_cutoff)


def segment_outside_progress_range(start: float, end: float) -> bool:
    """Check both ends on the same side. Different trajectories can cross the visible range."""
    return (start < DynamicLayout.progress_start and end < DynamicLayout.progress_start) or (
        start > DynamicLayout.progress_cutoff and end > DynamicLayout.progress_cutoff
    )


def progress_to(
    to_time: float,
    now: float,
    force_speed: float = 0,
) -> float:
    return distance_to_progress(to_time - now, force_speed)


def preempt_time(force_speed: float = 0) -> float:
    if force_speed > 0:
        return lerp(0.35, 4, unlerp(12, 1, force_speed) ** 1.31)
    raw = lerp(0.35, 4, unlerp(12, 1, Options.note_speed) ** 1.31)
    if Options.stage_cover_scroll_speed_compensation == StageCoverNoteSpeedCompensation.FIXED_ONLY:
        return raw * (1 - Layout.approach_start)
    return raw


def distance_to_progress(distance: float, force_speed: float = 0) -> float:
    return 1.0 - distance / preempt_time(force_speed)


def get_alpha(target_time: float, now: float | None = None) -> float:
    return 1.0


def width_factor_at_tilt(depth: float, tilt: float) -> float:
    return tilt * depth + (1 - tilt) * STAGE_WIDTH_MID


def tilt_width_factor(depth: float) -> float:
    return current_stage_tilt() * depth + DynamicLayout.width_offset


def tilt_depth(line_y: float, travel: float) -> float:
    return travel + (line_y - 1.0) * lerp(1.0, travel, current_stage_tilt())


def tilt_widened_edge(bottom_edge: float, top_edge: float) -> float:
    return lerp(bottom_edge, top_edge, current_stage_tilt())


def rotate_with_camera(v: Vec2) -> Vec2:
    return Vec2(
        v.x * DynamicLayout.camera_cos - v.y * DynamicLayout.camera_sin,
        v.x * DynamicLayout.camera_sin + v.y * DynamicLayout.camera_cos,
    )


def lerp_point(start: Vec2, end: Vec2, frac: float) -> Vec2:
    # Scalar lerps compile to native Lerp instructions.
    return Vec2(lerp(start.x, end.x, frac), lerp(start.y, end.y, frac))


def transform_vec(v: Vec2) -> Vec2:
    return rotate_with_camera(
        Vec2(
            v.x * DynamicLayout.w_scale + DynamicLayout.x_translate,
            v.y * DynamicLayout.h_scale + DynamicLayout.t,
        )
    )


def transform_quad(q: QuadLike) -> Quad:
    return Quad(
        bl=transform_vec(q.bl),
        br=transform_vec(q.br),
        tl=transform_vec(q.tl),
        tr=transform_vec(q.tr),
    )


def transformed_vec_at(lane: float, travel: float = 1.0) -> Vec2:
    return transform_vec(Vec2(lane * tilt_width_factor(travel), travel))


def pre_rotation_vec_at(lane: float, travel: float = 1.0) -> Vec2:
    return Vec2(
        lane * tilt_width_factor(travel) * DynamicLayout.w_scale + DynamicLayout.x_translate,
        travel * DynamicLayout.h_scale + DynamicLayout.t,
    )


def touch_to_lane(pos: Vec2, transform: StageScreenTransform) -> float:
    unrotated = transform.apply_inverse(pos).rotate(DynamicLayout.rotate)
    y_raw = (unrotated.y - DynamicLayout.t) / DynamicLayout.h_scale
    x_raw = (unrotated.x - DynamicLayout.x_translate) / DynamicLayout.w_scale
    width = tilt_width_factor(y_raw)
    if -1e-6 < width < 1e-6:
        width = 1e-6 if width >= 0 else -1e-6
    return x_raw / width


def perspective_vec(x: float, y: float, travel: float = 1.0) -> Vec2:
    return transform_vec(Vec2(x * tilt_width_factor(y * travel), y * travel))


def perspective_rect(l: float, r: float, t: float, b: float, travel: float = 1.0) -> Quad:
    depth_b = tilt_depth(b, travel)
    depth_t = tilt_depth(t, travel)
    wb = tilt_width_factor(depth_b)
    wt = tilt_width_factor(depth_t)
    return transform_quad(
        Quad(
            bl=Vec2(l * wb, depth_b),
            br=Vec2(r * wb, depth_b),
            tl=Vec2(l * wt, depth_t),
            tr=Vec2(r * wt, depth_t),
        )
    )


def layout_sekai_stage() -> Quad:
    w = (2048 / 1420) * 12 / 2
    h = 1176 / 850
    rect = Rect(l=-w, r=w, t=LANE_T, b=LANE_T + h)
    return transform_quad(rect)


def layout_stage_lane(left: float, right: float, top_left: float | None = None, top_right: float | None = None) -> Quad:
    bottom = DynamicLayout.stage_lane_b
    top = DynamicLayout.stage_lane_t
    return Quad(
        bl=transformed_vec_at(left, bottom),
        br=transformed_vec_at(right, bottom),
        tl=transformed_vec_at(left if top_left is None else top_left, top),
        tr=transformed_vec_at(right if top_right is None else top_right, top),
    )


def layout_particle_lane(
    lane: float, size: float, y_offset: float = 0.0, *, extend_down: bool = True, compensate_overshoot: bool = True
) -> Quad:
    travel = judge_line_travel(y_offset)
    top = max(tilt_depth(DynamicLayout.lane_t, travel), DynamicLayout.safe_lane_t)
    bottom = DynamicLayout.lane_b
    if extend_down:
        bottom = lerp(bottom, DynamicLayout.stage_lane_b, 0.25 * current_stage_tilt())
    bottom = max(tilt_depth(bottom, travel), top)
    if compensate_overshoot:
        # Account for overshoot in the animation
        top = max(top, lerp(DynamicLayout.safe_lane_t, bottom, 0.07 / 1.07))
    return Quad(
        bl=transformed_vec_at(lane - size, bottom),
        br=transformed_vec_at(lane + size, bottom),
        tl=transformed_vec_at(lane - size, top),
        tr=transformed_vec_at(lane + size, top),
    )


def layout_stage_cover(l: float = -6, r: float = 6) -> Quad:
    b = lerp(APPROACH_SCALE, 1.0, stage_cover_amount())
    return perspective_rect(
        l=l,
        r=r,
        t=DynamicLayout.lane_t,
        b=b,
    )


def layout_stage_cover_and_line(l: float = -6, r: float = 6) -> tuple[Quad, Quad]:
    b = lerp(APPROACH_SCALE, 1.0, stage_cover_amount())
    cover_b = b + 0.002
    return perspective_rect(
        l=l,
        r=r,
        t=DynamicLayout.lane_t,
        b=cover_b,
    ), perspective_rect(
        l=l,
        r=r,
        t=cover_b,
        b=b,
    )


def layout_full_width_stage_cover() -> Quad:
    pre_b = lerp(APPROACH_SCALE, 1.0, stage_cover_amount()) * DynamicLayout.h_scale + DynamicLayout.t
    big = 20.0
    return Quad(
        bl=rotate_with_camera(Vec2(-big, pre_b)),
        br=rotate_with_camera(Vec2(big, pre_b)),
        tl=rotate_with_camera(Vec2(-big, big)),
        tr=rotate_with_camera(Vec2(big, big)),
    )


def layout_hidden_cover(l: float = -6, r: float = 6) -> Quad:
    b = 1 - DynamicLayout.note_h
    t = min(b, max(lerp(1.0, APPROACH_SCALE, hidden_amount()), lerp(APPROACH_SCALE, 1.0, stage_cover_amount())))
    return perspective_rect(
        l=l,
        r=r,
        t=t,
        b=b,
    )


def layout_fallback_judge_line() -> Quad:
    nh = DynamicLayout.note_h
    return perspective_rect(l=-6, r=6, t=1 - nh, b=1 + nh)


def note_body_is_offscreen(lane: float, size: float, travel: float, transform: StageScreenTransform) -> bool:
    # The project skins extend each tip by up to 1.58 edge widths.
    tilt = current_stage_tilt()
    if transform.is_static_identity():
        half_y = NOTE_BODY_HEIGHT_BOUND * abs(lerp(1.0, travel, tilt)) * abs(DynamicLayout.scaled_note_h)
        return abs(travel * DynamicLayout.h_scale + DynamicLayout.t) > DynamicLayout.screen_y_extent + half_y

    # After camera rotation the sum of the half-extents bounds either coordinate.
    half_width = max(0.0, size - Options.note_margin) + 2 * NOTE_EDGE_W
    if tilt == 0:
        radius = half_width * STAGE_WIDTH_MID * DynamicLayout.w_scale + NOTE_BODY_HEIGHT_BOUND * abs(
            DynamicLayout.scaled_note_h
        )
    else:
        # Allow for the change in perspective across the body before either rotation.
        height_scale = NOTE_BODY_HEIGHT_BOUND * abs(lerp(1.0, travel, tilt))
        half_y = height_scale * abs(DynamicLayout.scaled_note_h)
        width_change = height_scale * DynamicLayout.note_h * tilt
        half_x = half_width * abs(tilt_width_factor(travel)) + (abs(lane) + half_width) * width_change
        radius = half_x * DynamicLayout.w_scale + half_y
    center = transform.apply(transformed_vec_at(lane, travel))
    if abs(center.y) > 1 + radius * (abs(transform.a10) + abs(transform.a11)):
        return True
    return abs(center.x) > aspect_ratio() + radius * (abs(transform.a00) + abs(transform.a01))


def layout_note_body_by_edges(l: float, r: float, h: float, travel: float):
    return perspective_rect(l=l, r=r, t=1 - h, b=1 + h, travel=travel)


def layout_note_body(
    lane: float, size: float, travel: float, transform: StageScreenTransform, *, slim: bool
) -> tuple[Quad, Quad, Quad]:
    l = lane - size + Options.note_margin
    r = lane + size - Options.note_margin
    if r < l:
        l = r = lane

    # At each depth the screen position is affine in lane, so split the projected body.
    body = transform.transform_quad(layout_note_body_by_edges(l=l, r=r, h=DynamicLayout.note_h, travel=travel))
    edge_w = NOTE_SLIM_EDGE_W if slim else NOTE_EDGE_W
    frac = edge_w / max(r - l, 2 * edge_w)

    middle = Quad(
        bl=lerp_point(body.bl, body.br, frac),
        tl=lerp_point(body.tl, body.tr, frac),
        tr=lerp_point(body.tl, body.tr, 1 - frac),
        br=lerp_point(body.bl, body.br, 1 - frac),
    )
    return (
        Quad(bl=body.bl, tl=body.tl, tr=middle.tl, br=middle.bl),
        middle,
        Quad(bl=middle.br, tl=middle.tr, tr=body.tr, br=body.br),
    )


def layout_note_body_fallback(lane: float, size: float, travel: float, *, slim: bool) -> Quad:
    return layout_note_body_by_edges(
        l=lane - size + Options.note_margin,
        r=lane + size - Options.note_margin,
        # Fallback sprites do not include the slim height adjustment.
        h=DynamicLayout.note_h / 2 if slim else DynamicLayout.note_h,
        travel=travel,
    )


def layout_tick(lane: float, travel: float) -> Quad:
    center = transformed_vec_at(lane, travel)
    h = -DynamicLayout.scaled_note_h * tilt_width_factor(travel)
    return tick_quad(center, h)


def tick_quad(center: Vec2, half_size: float) -> Quad:
    dx = rotate_with_camera(Vec2(half_size, 0))
    dy = dx.orthogonal()
    return Quad(
        bl=center - dx - dy,
        tl=center - dx + dy,
        tr=center + dx + dy,
        br=center + dx - dy,
    )


def layout_flick_arrow(
    lane: float, size: float, direction: FlickDirection, travel: float, animation_progress: float
) -> Quad:
    match direction:
        case FlickDirection.UP_OMNI:
            is_down = False
            reverse = False
            animation_top_x_offset = 0
        case FlickDirection.DOWN_OMNI:
            is_down = True
            reverse = False
            animation_top_x_offset = 0
        case FlickDirection.UP_LEFT:
            is_down = False
            reverse = False
            animation_top_x_offset = -1
        case FlickDirection.UP_RIGHT:
            is_down = False
            reverse = True
            animation_top_x_offset = 1
        case FlickDirection.DOWN_LEFT:
            is_down = True
            reverse = False
            animation_top_x_offset = 1
        case FlickDirection.DOWN_RIGHT:
            is_down = True
            reverse = True
            animation_top_x_offset = -1
        case _:
            assert_never(direction)
    w = clamp(size, 0, 3) / 2
    base_bl = transformed_vec_at(lane - w, travel)
    base_br = transformed_vec_at(lane + w, travel)
    up = (base_br - base_bl).rotate(pi / 2)
    base_tl = base_bl + up
    base_tr = base_br + up
    offset_scale = animation_progress if not is_down else 1 - animation_progress
    offset = (
        rotate_with_camera(Vec2(animation_top_x_offset * DynamicLayout.w_scale, 2 * DynamicLayout.w_scale))
        * offset_scale
        * tilt_width_factor(travel)
    )
    result = Quad(
        bl=base_bl,
        br=base_br,
        tl=base_tl,
        tr=base_tr,
    ).translate(offset)
    if reverse:
        swap(result.bl, result.br)
        swap(result.tl, result.tr)
    return result


def layout_flick_arrow_fallback(
    lane: float, size: float, direction: FlickDirection, travel: float, animation_progress: float
) -> Quad:
    match direction:
        case FlickDirection.UP_OMNI:
            rotation = 0
            animation_top_x_offset = 0
            is_down = False
        case FlickDirection.DOWN_OMNI:
            rotation = pi
            animation_top_x_offset = 0
            is_down = True
        case FlickDirection.UP_LEFT:
            rotation = pi / 6
            animation_top_x_offset = -1
            is_down = False
        case FlickDirection.UP_RIGHT:
            rotation = -pi / 6
            animation_top_x_offset = 1
            is_down = False
        case FlickDirection.DOWN_LEFT:
            rotation = pi * 5 / 6
            animation_top_x_offset = 1
            is_down = True
            lane -= 0.25  # Note: backwards from the regular skin due to how the sprites are designed
        case FlickDirection.DOWN_RIGHT:
            rotation = -pi * 5 / 6
            animation_top_x_offset = -1
            is_down = True
            lane += 0.25
        case _:
            assert_never(direction)

    w = clamp(size / 2, 1, 2)
    offset_scale = animation_progress if not is_down else 1 - animation_progress
    width = tilt_width_factor(travel)
    offset = Vec2(animation_top_x_offset * DynamicLayout.w_scale, 2 * DynamicLayout.w_scale) * offset_scale * width
    return (
        Rect(l=-1, r=1, t=1, b=-1)
        .as_quad()
        .rotate(rotation)
        .scale(Vec2(w, w) * DynamicLayout.w_scale * width)
        .translate(offset)
        .rotate(-DynamicLayout.rotate)
        .translate(transformed_vec_at(lane, travel))
    )


def layout_slot_effect(lane: float, travel: float) -> Quad:
    nh = DynamicLayout.note_h
    return perspective_rect(
        l=lane - 0.5,
        r=lane + 0.5,
        b=1 + nh,
        t=1 - nh,
        travel=travel,
    )


def layout_slot_glow_effect(lane: float, travel: float, size: float, height: float) -> Quad:
    s = 1 + 0.25 * Options.slot_effect_size
    h = 4.25 * DynamicLayout.w_scale * Options.slot_effect_size * tilt_width_factor(travel)
    up = rotate_with_camera(Vec2(0, h))
    l_min = transformed_vec_at(lane - size, travel)
    r_min = transformed_vec_at(lane + size, travel)
    l_max = transformed_vec_at((lane - size) * s, travel) + up
    r_max = transformed_vec_at((lane + size) * s, travel) + up
    return Quad(
        bl=l_min,
        br=r_min,
        tl=lerp(l_min, l_max, height),
        tr=lerp(r_min, r_max, height),
    )


class LinearEffectLayout(Record):
    """The effect on lane zero, plus the shift of each edge per lane."""

    base: Quad
    bottom_step: Vec2
    top_step: Vec2

    @classmethod
    def prepare(
        cls,
        travel: float,
        transform: StageScreenTransform,
        *,
        anchor_lane: float | None = None,
        rotation: Vec2 | None = None,
    ) -> Self:
        if rotation is None:
            rotation = transform.billboard_rotation()
        width = tilt_width_factor(travel) * DynamicLayout.w_scale
        step = rotate_with_camera(rotation) * width
        if anchor_lane is None:
            # Each connector slot gets its own anchor on the projected stage.
            origin = transform.apply(transformed_vec_at(0, travel))
            spacing = transform.apply_vector(rotate_with_camera(Vec2(width, 0)))
        else:
            # Note slots share the note's anchor and rotate as a group.
            origin = transform.apply(transformed_vec_at(anchor_lane, travel)) - step * anchor_lane
            spacing = step
        half_width = step * Options.note_effect_size
        bl = origin - half_width
        br = origin + half_width
        up = half_width.orthogonal() * 2
        return cls(
            base=Quad(bl=bl, br=br, tl=bl + up, tr=br + up),
            bottom_step=spacing,
            top_step=spacing + half_width * 0.125,
        )

    def at(self, lane: float) -> Quad:
        bottom = self.bottom_step * lane
        top = self.top_step * lane
        return Quad(bl=self.base.bl + bottom, br=self.base.br + bottom, tl=self.base.tl + top, tr=self.base.tr + top)


def layout_rotated_linear_effect(lane: float, travel: float, shear: float) -> Quad:
    w = Options.note_effect_size
    bl = transformed_vec_at(lane - w, travel)
    br = transformed_vec_at(lane + w, travel)
    up = (br - bl).orthogonal()
    return Quad(
        bl=bl,
        br=br,
        tl=bl + up,
        tr=br + up,
    ).rotate_about(atan(-(shear + 0.125 * lane) / 2), pivot=(bl + br) / 2)


def layout_circular_effect(lane: float, travel: float, w: float, h: float) -> Quad:
    width = tilt_width_factor(travel)
    w *= Options.note_effect_size * width
    h *= Options.note_effect_size * DynamicLayout.w_scale / DynamicLayout.h_scale
    t = travel + h * width
    b = travel - h * width
    wb = tilt_width_factor(b)
    wt = tilt_width_factor(t)
    return transform_quad(
        Quad(
            bl=Vec2(lane * wb - w, b),
            br=Vec2(lane * wb + w, b),
            tl=Vec2(lane * wt - w, t),
            tr=Vec2(lane * wt + w, t),
        )
    )


def layout_tick_effect(center: Vec2, travel: float) -> Quad:
    w = 4 * DynamicLayout.w_scale * Options.note_effect_size * tilt_width_factor(travel)
    return tick_quad(center, w)


def layout_slide_connector_segment(
    start_lane: float,
    start_size: float,
    start_travel: float,
    end_lane: float,
    end_size: float,
    end_travel: float,
) -> Quad:
    if start_travel < end_travel:
        start_lane, end_lane = end_lane, start_lane
        start_size, end_size = end_size, start_size
        start_travel, end_travel = end_travel, start_travel
    start_width = tilt_width_factor(start_travel)
    end_width = tilt_width_factor(end_travel)
    start_left_x = (start_lane - start_size) * start_width * DynamicLayout.w_scale + DynamicLayout.x_translate
    start_right_x = (start_lane + start_size) * start_width * DynamicLayout.w_scale + DynamicLayout.x_translate
    end_left_x = (end_lane - end_size) * end_width * DynamicLayout.w_scale + DynamicLayout.x_translate
    end_right_x = (end_lane + end_size) * end_width * DynamicLayout.w_scale + DynamicLayout.x_translate
    start_y = start_travel * DynamicLayout.h_scale + DynamicLayout.t
    end_y = end_travel * DynamicLayout.h_scale + DynamicLayout.t
    result = +Quad
    if DynamicLayout.rotate == 0:
        result @= Quad(
            bl=Vec2(start_left_x, start_y),
            br=Vec2(start_right_x, start_y),
            tl=Vec2(end_left_x, end_y),
            tr=Vec2(end_right_x, end_y),
        )
    else:
        result @= Quad(
            bl=rotate_with_camera(Vec2(start_left_x, start_y)),
            br=rotate_with_camera(Vec2(start_right_x, start_y)),
            tl=rotate_with_camera(Vec2(end_left_x, end_y)),
            tr=rotate_with_camera(Vec2(end_right_x, end_y)),
        )
    return result


def layout_elevation_connector(
    start_lane: float,
    start_size: float,
    end_lane: float,
    end_size: float,
    travel: float,
    start_transform: StageScreenTransform,
    end_transform: StageScreenTransform,
) -> Quad:
    layout = layout_slide_connector_segment(start_lane, start_size, travel, end_lane, end_size, travel)
    return Quad(
        bl=start_transform.apply(layout.bl),
        br=start_transform.apply(layout.br),
        tl=end_transform.apply(layout.tl),
        tr=end_transform.apply(layout.tr),
    )


def layout_sim_line(
    left_lane: float,
    left_travel: float,
    right_lane: float,
    right_travel: float,
    left_transform: StageScreenTransform,
    right_transform: StageScreenTransform,
) -> Quad:
    left = left_transform.apply(perspective_vec(left_lane, 1, left_travel))
    right = right_transform.apply(perspective_vec(right_lane, 1, right_travel))
    left_scale = max(0.0, left_transform.a00 * left_transform.a11 - left_transform.a01 * left_transform.a10)
    right_scale = max(0.0, right_transform.a00 * right_transform.a11 - right_transform.a01 * right_transform.a10)
    ml, mr = +Vec2, +Vec2
    if left_lane <= right_lane:
        ml @= left
        mr @= right
        ml_travel, mr_travel = left_travel, right_travel
        ml_scale, mr_scale = left_scale, right_scale
    else:
        ml @= right
        mr @= left
        ml_travel, mr_travel = right_travel, left_travel
        ml_scale, mr_scale = right_scale, left_scale
    ort = (mr - ml).orthogonal().normalize_or_zero()
    ml_h = DynamicLayout.scaled_note_h * tilt_width_factor(ml_travel) * ml_scale
    mr_h = DynamicLayout.scaled_note_h * tilt_width_factor(mr_travel) * mr_scale
    return Quad(
        bl=ml + ort * ml_h,
        br=mr + ort * mr_h,
        tl=ml - ort * ml_h,
        tr=mr - ort * mr_h,
    )


class HitboxTarget(Record):
    l: Vec2
    r: Vec2


class Hitbox(Record):
    target: HitboxTarget
    bounds: Quad


class LayoutTransform(Record):
    t: float
    w_scale: float
    h_scale: float
    x_translate: float
    rotate: float
    stage_tilt: float
    size_zoom: float


def current_layout_transform() -> LayoutTransform:
    return LayoutTransform(
        t=DynamicLayout.t,
        w_scale=DynamicLayout.w_scale,
        h_scale=DynamicLayout.h_scale,
        x_translate=DynamicLayout.x_translate,
        rotate=DynamicLayout.rotate,
        stage_tilt=DynamicLayout.stage_tilt,
        size_zoom=DynamicLayout.size_zoom,
    )


def base_layout_transform(camera: CameraInfo) -> LayoutTransform:
    size_zoom = 6.0 / camera.size
    t = Layout.field_h * FIELD_T_FACTOR
    w = Layout.field_w * FIELD_W_FACTOR * size_zoom
    return LayoutTransform(
        t=t,
        w_scale=w,
        h_scale=Layout.field_h * FIELD_B_FACTOR - t,
        x_translate=-camera.lane * w,
        rotate=0.0,
        stage_tilt=clamp(camera.stage_tilt, 0.0, 1.0),
        size_zoom=size_zoom,
    )


def zoomed_layout_transform(
    transform: LayoutTransform, zoom: float, target: Vec2, anchor: Vec2, rotate: float
) -> LayoutTransform:
    return LayoutTransform(
        t=zoom * (transform.t - target.y) + anchor.y,
        w_scale=zoom * transform.w_scale,
        h_scale=zoom * transform.h_scale,
        x_translate=zoom * (transform.x_translate - target.x) + anchor.x,
        rotate=rotate,
        stage_tilt=transform.stage_tilt,
        size_zoom=transform.size_zoom,
    )


def apply_test_aspect(transform: LayoutTransform) -> LayoutTransform:
    result = +LayoutTransform
    if test_aspect_active():
        result @= LayoutTransform(
            t=transform.t * TEST_ASPECT_SCALE,
            w_scale=transform.w_scale * TEST_ASPECT_SCALE,
            h_scale=transform.h_scale * TEST_ASPECT_SCALE,
            x_translate=transform.x_translate * TEST_ASPECT_SCALE,
            rotate=transform.rotate,
            stage_tilt=transform.stage_tilt,
            size_zoom=transform.size_zoom,
        )
    else:
        result @= transform
    return result


def layout_transform_at_camera(camera: CameraInfo) -> LayoutTransform:
    return zoomed_layout_transform(
        base_layout_transform(camera),
        camera.zoom,
        camera.zoom_target,
        camera.zoom_anchor,
        camera.rotate,
    )


def compute_hitbox(
    transform: LayoutTransform,
    lane: float,
    size: float,
    leniency: float,
    y_offset: float = 0.0,
    *,
    stage_transform: StageScreenTransform,
) -> Hitbox:
    tilt = transform.stage_tilt
    travel = judge_line_travel(y_offset, tilt)
    width_factor = width_factor_at_tilt(travel, tilt)
    l_x = (lane - size) * width_factor * transform.w_scale + transform.x_translate
    r_x = (lane + size) * width_factor * transform.w_scale + transform.x_translate
    note_y = travel * transform.h_scale + transform.t
    # We intentionally don't adjust for tilt to give the same screen-space leniency at low tilt
    lane_w = transform.w_scale
    # Dividing out size_zoom keeps the vertical extent constant in screen space regardless of camera size
    vertical_lane_w = lane_w / transform.size_zoom
    vertical_half_lanes = 2.5 if LevelConfig.dynamic_stages else 5.0
    if (
        Options.stage_cover_scroll_speed_compensation != StageCoverNoteSpeedCompensation.OFF
        and LevelConfig.dynamic_stages
    ):
        cover_travel = lerp(APPROACH_SCALE, 1.0, stage_cover_amount())
        vertical_half_lanes *= clamp((1 - cover_travel) / (1 - APPROACH_SCALE), 0, 1)
    vertical_extent = vertical_half_lanes * vertical_lane_w
    rot = -transform.rotate
    target_l = stage_transform.apply(Vec2(l_x, note_y).rotate(rot))
    target_r = stage_transform.apply(Vec2(r_x, note_y).rotate(rot))
    # Keep the hitbox height and leniency even when elevation flattens the stage to a line.
    axis = Vec2(1, 0).rotate(rot)
    horizontal = Vec2(
        stage_transform.a00 * axis.x + stage_transform.a01 * axis.y,
        stage_transform.a10 * axis.x + stage_transform.a11 * axis.y,
    ).normalize_or_zero()
    vertical = horizontal.orthogonal() * vertical_extent
    margin = horizontal * (leniency * lane_w)
    bound_bl = target_l - margin - vertical
    bound_br = target_r + margin - vertical
    bound_tl = target_l - margin + vertical
    bound_tr = target_r + margin + vertical
    return Hitbox(
        target=HitboxTarget(l=target_l, r=target_r),
        bounds=Quad(bl=bound_bl, br=bound_br, tl=bound_tl, tr=bound_tr),
    )


def camera_layout_transform_at_time(target_time: float) -> LayoutTransform:
    return apply_test_aspect(layout_transform_at_camera(get_camera_info(target_time)))


def segment_closeness_score(p: Vec2, seg: HitboxTarget) -> float:
    d = seg.r - seg.l
    length_squared = d.dot(d)
    if length_squared == 0:
        return -(p - seg.l).magnitude
    t = clamp((p - seg.l).dot(d) / length_squared, 0.0, 1.0)
    return -(p - (seg.l + d * t)).magnitude


def layout_lane_area(l: float, r: float) -> Quad:
    return perspective_rect(l, r, LANE_T, LANE_B)


def iter_slot_lanes(lane: float, size: float, pivot_lane: float = 0.0, half_offset: bool = False):
    e = 1e-6
    offset = 0.0 if half_offset else 0.5
    shift = pivot_lane + offset - 0.5
    shifted_lane = lane - shift
    for i in range(floor(shifted_lane - size + e), ceil(shifted_lane + size - e)):
        yield i + 0.5 + shift
