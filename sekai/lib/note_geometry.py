from __future__ import annotations

from typing import TYPE_CHECKING

from sonolus.script.interval import lerp

from sekai.lib.layout import (
    NOTE_BODY_HEIGHT_BOUND,
    DynamicLayout,
    ElevationProjectionPreparation,
    ElevationTransformPreparation,
    LayoutTransform,
    NoteElevationPreparation,
    NoteStageParams,
    StageScreenTransform,
    StageTransform,
    StageTransformParams,
    blend_stage_transform,
    blend_stage_transform_over_elevation,
    compute_stage_transform,
    current_layout_transform,
    current_stage_tilt,
    identity_stage_transform,
)
from sekai.lib.stage import (
    InputGeometry,
    InputGeometryContext,
    interpolate_visual_masks,
    stage_transform_params,
)

if TYPE_CHECKING:
    from sekai.play.note import BaseNote
    from sekai.watch.note import WatchBaseNote


def fixed_lane_distance(note: BaseNote | WatchBaseNote, rel_lane: float, radius: float) -> float:
    """Nearest lane to the camera pivot on a flat stage. Negative disables culling."""
    # Without translation, masking or elevation the span can only rotate about the pivot.
    if note.stage_ref.index <= 0:
        return -1
    stage = note.stage_ref.get()
    plan, props = stage.sampling_plan, stage.props
    if (
        plan.pivot_dynamic
        or plan.mask_dynamic
        or plan.transform_dynamic
        or props.mask_notes
        or not props.uses_camera_pivot(note.elevation, tilt=0.0)
        or props.x_lane_translate != 0
        or props.y_lane_translate != 0
        or props.center_weight != 0
    ):
        return -1
    return max(0.0, abs(props.pivot_lane + rel_lane) - radius)


def outside_flat_view(lane_distance: float, start_progress: float, end_progress: float | None = None) -> bool:
    """Compare the nearest point of a note or ribbon with the viewport radius, in lanes."""
    if lane_distance < 0 or current_stage_tilt() != 0:
        return False
    if end_progress is None:
        # On a flat stage the body is one lane tall before the skin transform.
        height = max(0.0, abs(start_progress - 1) * DynamicLayout.flat_progress_scale - NOTE_BODY_HEIGHT_BOUND / 2)
    else:
        # A ribbon crossing the judgment line has zero vertical distance to it.
        distance = max(0.0, min(start_progress, end_progress) - 1, 1 - max(start_progress, end_progress))
        height = distance * DynamicLayout.flat_progress_scale
    return lane_distance * lane_distance + height * height > DynamicLayout.flat_view_radius**2


def share_stage_transform(left: BaseNote | WatchBaseNote, right: BaseNote | WatchBaseNote) -> bool:
    return (
        not left.is_attached
        and not right.is_attached
        and left.stage_ref.index == right.stage_ref.index
        and left.elevation == right.elevation
    )


def share_trajectory(left: BaseNote | WatchBaseNote, right: BaseNote | WatchBaseNote) -> bool:
    return (
        not left.is_attached
        and not right.is_attached
        and left.beat == right.beat
        and left.timescale_group.index == right.timescale_group.index
    )


def _basic_transform_params(
    note: BaseNote | WatchBaseNote, context: InputGeometryContext | None = None
) -> StageTransformParams:
    result = +StageTransformParams
    if note.stage_ref.index > 0:
        if context is None:
            result @= stage_transform_params(note.stage_ref.get().props, note.elevation)
        else:
            result @= context.prepared_params(note.stage_ref.index, note.elevation)
    else:
        result.elevation = note.elevation
    return result


def _same_beat_attachment_transform(
    note: BaseNote | WatchBaseNote, context: InputGeometryContext | None = None
) -> StageTransform:
    head = note.attach_head_ref.get()
    tail = note.attach_tail_ref.get()
    return blend_stage_transform_over_elevation(
        context.layout if context is not None else current_layout_transform(),
        _basic_transform_params(head, context),
        _basic_transform_params(tail, context),
        note.attach_eased_frac,
        note.head_ease_frac,
    )


def _basic_visual_stage_transform(note: BaseNote | WatchBaseNote) -> StageTransform:
    result = +StageTransform
    if note.stage_ref.index > 0:
        result @= note.stage_ref.get().props.stage_transform(note.elevation)
    elif note.elevation != 0.0:
        result @= compute_stage_transform(current_layout_transform(), 0.0, 0.0, 0.0, 0.0, elevation=note.elevation)
    else:
        result @= identity_stage_transform()
    return result


def visual_stage_transform(note: BaseNote | WatchBaseNote) -> StageTransform:
    result = +StageTransform
    if note.is_attached:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        if head.beat == tail.beat:
            result @= _same_beat_attachment_transform(note)
        else:
            result @= blend_stage_transform(
                _basic_visual_stage_transform(head),
                _basic_visual_stage_transform(tail),
                note.attach_eased_frac,
            )
    else:
        result @= _basic_visual_stage_transform(note)
    return result


def visual_screen_transform(note: BaseNote | WatchBaseNote) -> StageScreenTransform:
    # Compose the camera-pivot case directly, while the projection is known to be identity.
    result = +StageScreenTransform
    if (
        not note.is_attached
        and note.stage_ref.index > 0
        and note.stage_ref.get().props.uses_camera_pivot(note.elevation)
    ):
        result @= note.stage_ref.get().props.camera_transform().to_screen_transform()
    else:
        result @= visual_stage_transform(note).to_screen_transform()
    return result


def attached_stage_params(
    note: BaseNote | WatchBaseNote, head: StageTransformParams, tail: StageTransformParams
) -> NoteStageParams:
    result = NoteStageParams(head=head, tail=tail, frac=note.attach_eased_frac)
    if note.attach_head_ref.get().beat == note.attach_tail_ref.get().beat:
        elevation = lerp(head.elevation, tail.elevation, note.head_ease_frac)
        result.head.elevation = elevation
        result.tail.elevation = elevation
    return result


def note_stage_params(note: BaseNote | WatchBaseNote) -> NoteStageParams:
    result = +NoteStageParams
    if note.is_attached:
        result @= attached_stage_params(
            note,
            _basic_transform_params(note.attach_head_ref.get()),
            _basic_transform_params(note.attach_tail_ref.get()),
        )
    else:
        result.head @= _basic_transform_params(note)
    return result


def _basic_input_geometry(note: BaseNote | WatchBaseNote, context: InputGeometryContext) -> InputGeometry:
    result = +InputGeometry
    if note.stage_ref.index > 0:
        result @= context.stage_geometry(note.stage_ref.get(), note.elevation)
        result.lane += note.rel_lane
    else:
        result.lane = note.lane
        if note.elevation != 0.0:
            result.transform @= compute_stage_transform(context.layout, 0.0, 0.0, 0.0, 0.0, elevation=note.elevation)
        else:
            result.transform @= identity_stage_transform()
    return result


def input_geometry(note: BaseNote | WatchBaseNote, context: InputGeometryContext) -> InputGeometry:
    """Sample the left limit at the context time. Drawing uses the right limit at frame time."""
    result = +InputGeometry
    if note.is_attached:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        head_geometry = _basic_input_geometry(head, context)
        tail_geometry = _basic_input_geometry(tail, context)
        result.lane = lerp(head_geometry.lane, tail_geometry.lane, note.attach_eased_frac)
        result.mask @= interpolate_visual_masks(head_geometry.mask, tail_geometry.mask, note.attach_eased_frac)
        result.y_offset = lerp(
            head_geometry.y_offset,
            tail_geometry.y_offset,
            note.head_ease_frac,
        )
        if head.beat == tail.beat:
            result.transform @= _same_beat_attachment_transform(note, context)
        else:
            result.transform @= blend_stage_transform(
                head_geometry.transform,
                tail_geometry.transform,
                note.attach_eased_frac,
            )
    else:
        result @= _basic_input_geometry(note, context)
    return result


def _prepare_note_elevation(
    note: BaseNote | WatchBaseNote,
    camera: LayoutTransform,
    shared: ElevationProjectionPreparation,
    result: NoteElevationPreparation,
    context: InputGeometryContext | None,
):
    result.attached = note.is_attached
    if note.is_attached:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        head_params = _basic_transform_params(head, context)
        tail_params = _basic_transform_params(tail, context)
        result.head.prepare(camera, head_params, shared)
        result.tail.prepare(camera, tail_params, shared)
        result.time_parent = head.beat != tail.beat
        result.frac = note.attach_eased_frac
        result.head_elevation = head_params.elevation
        result.tail_elevation = tail_params.elevation
        elevation_frac = note.attach_eased_frac if result.time_parent else note.head_ease_frac
        result.effective_elevation = lerp(head_params.elevation, tail_params.elevation, elevation_frac)
    else:
        params = _basic_transform_params(note, context)
        result.head.prepare(camera, params, shared)
        result.effective_elevation = params.elevation


def prepare_connector_elevation(
    result: ElevationTransformPreparation,
    head: BaseNote | WatchBaseNote,
    tail: BaseNote | WatchBaseNote,
    context: InputGeometryContext | None = None,
):
    """For hitboxes, call input_geometry on both endpoints first with the same context."""
    camera = context.layout if context is not None else current_layout_transform()
    result.projection.prepare(camera)
    _prepare_note_elevation(head, camera, result.projection, result.head, context)
    _prepare_note_elevation(tail, camera, result.projection, result.tail, context)
    result.ready = True
