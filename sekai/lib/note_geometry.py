"""Note and attachment geometry shared by Play and Watch.

Draws use stage properties prepared for the current frame. Input and scheduled
effects sample the left limit at their own timestamps, using the same projection.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sonolus.script.interval import lerp

from sekai.lib.layout import (
    ElevationProjectionPreparation,
    ElevationTransformPreparation,
    LayoutTransform,
    NoteElevationPreparation,
    NoteStageParams,
    StageTransform,
    StageTransformParams,
    blend_stage_transform,
    blend_stage_transform_over_elevation,
    compute_stage_transform,
    current_layout_transform,
    identity_stage_transform,
)
from sekai.lib.stage import (
    InputGeometry,
    InputGeometryContext,
    get_stage_input_props,
    interpolate_visual_masks,
    stage_transform_params,
)

if TYPE_CHECKING:
    from sekai.play.note import BaseNote
    from sekai.watch.note import WatchBaseNote


def _basic_transform_params(note: BaseNote | WatchBaseNote, t: float | None = None) -> StageTransformParams:
    result = +StageTransformParams
    if note.stage_ref.index > 0:
        stage = note.stage_ref.get()
        props = stage.props if t is None else get_stage_input_props(stage, t)
        result @= stage_transform_params(props, note.elevation)
    else:
        result.elevation = note.elevation
    return result


def _same_beat_attachment_transform(
    note: BaseNote | WatchBaseNote, camera: LayoutTransform, t: float | None = None
) -> StageTransform:
    head = note.attach_head_ref.get()
    tail = note.attach_tail_ref.get()
    return blend_stage_transform_over_elevation(
        camera,
        _basic_transform_params(head, t),
        _basic_transform_params(tail, t),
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
            result @= _same_beat_attachment_transform(note, current_layout_transform())
        else:
            result @= blend_stage_transform(
                _basic_visual_stage_transform(head),
                _basic_visual_stage_transform(tail),
                note.attach_eased_frac,
            )
    else:
        result @= _basic_visual_stage_transform(note)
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
            result.transform @= _same_beat_attachment_transform(note, context.layout, context.time)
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
    t: float | None,
):
    result.attached = note.is_attached
    if note.is_attached:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        head_params = _basic_transform_params(head, t)
        tail_params = _basic_transform_params(tail, t)
        result.head.prepare(camera, head_params, shared)
        result.tail.prepare(camera, tail_params, shared)
        result.time_parent = head.beat != tail.beat
        result.frac = note.attach_eased_frac
        result.head_elevation = head_params.elevation
        result.tail_elevation = tail_params.elevation
        elevation_frac = note.attach_eased_frac if result.time_parent else note.head_ease_frac
        result.effective_elevation = lerp(head_params.elevation, tail_params.elevation, elevation_frac)
    else:
        params = _basic_transform_params(note, t)
        result.head.prepare(camera, params, shared)
        result.effective_elevation = params.elevation


def prepare_connector_elevation(
    result: ElevationTransformPreparation,
    head: BaseNote | WatchBaseNote,
    tail: BaseNote | WatchBaseNote,
    camera: LayoutTransform,
    t: float | None = None,
):
    result.projection.prepare(camera)
    _prepare_note_elevation(head, camera, result.projection, result.head, t)
    _prepare_note_elevation(tail, camera, result.projection, result.tail, t)
    result.ready = True
