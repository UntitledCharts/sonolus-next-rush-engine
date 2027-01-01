"""Common connector geometry for Play and Watch after input and replay processing."""

from typing import Any

from sonolus.script.interval import lerp
from sonolus.script.values import alloc

from sekai.lib.connector import (
    ConnectorVisualState,
    connector_outside_view,
    draw_connector,
    draw_stage_strip,
    get_connector_alpha_frac,
    get_connector_interp_frac,
    get_connector_render_info,
    is_stage_strip,
)
from sekai.lib.ease import is_in_step_ease, safe_unlerp_clamped
from sekai.lib.layout import (
    ElevationTransformPreparation,
    StageScreenTransform,
    StageTransform,
    blend_stage_transform,
    current_layout_transform,
)
from sekai.lib.note import prepare_note_elevation
from sekai.lib.stage import VisualMask
from sekai.lib.timescale import shared_connector_progress
from sekai.lib.timescale_consumer import note_visual_progress


def prepare_connector_render(connector: Any, head: Any, tail: Any):
    connector.ease_over_elevation = head.beat == tail.beat
    connector.time_attachment_slice = connector.ease_over_elevation and (
        head.has_time_attachment or tail.has_time_attachment
    )
    connector.shared_stage_transform = (
        not head.is_attached
        and not tail.is_attached
        and head.stage_ref.index == tail.stage_ref.index
        and head.elevation == tail.elevation
    )
    # Same-beat alpha uses authored attachment/elevation data, independent of the camera.
    connector.head_alpha_frac = -1.0
    connector.tail_alpha_frac = -1.0
    if connector.segment_head.beat == connector.segment_tail.beat:
        connector.head_alpha_frac = get_connector_alpha_frac(head, connector.segment_head, connector.segment_tail)
        connector.tail_alpha_frac = get_connector_alpha_frac(tail, connector.segment_head, connector.segment_tail)
    connector.kind = connector.segment_head.segment_kind
    connector.render_info = get_connector_render_info(
        connector.kind,
        connector.segment_head.segment_layer,
        connector.segment_head.target_time,
        connector.segment_head.lane,
    )
    connector.ease_type = head.connector_ease
    connector.stage_strip = is_stage_strip(connector, head, tail)
    connector.paired_progress = (
        connector.shared_stage_transform
        and (connector.segment_head.segment_through_judge_line or connector.stage_strip)
        and head.timescale_group.index > 0
        and head.timescale_group.index == tail.timescale_group.index
    )
    segment_head = connector.segment_head
    if connector.active_head_ref.index > 0:
        connector.animation_start_time = connector.active_head.target_time
    elif segment_head.active_head_ref.index > 0:
        connector.animation_start_time = segment_head.active_head_ref.get().target_time
    else:
        connector.animation_start_time = segment_head.target_time


def draw_visible_connector(
    connector: Any,
    head: Any,
    tail: Any,
    segment_head: Any,
    segment_tail: Any,
    visual_state: ConnectorVisualState,
    current_time: float,
):
    shared_stage_transform = connector.shared_stage_transform
    # Shared, unattached endpoints have one stage alpha. Defer that lookup
    # until their progress test passes, without skipping input or replay updates.
    if not shared_stage_transform:
        head_note_alpha = head.visual_note_alpha
        tail_note_alpha = tail.visual_note_alpha
        if head_note_alpha <= 0 and tail_note_alpha <= 0:
            return
    else:
        head_note_alpha = tail_note_alpha = 0.0
    paired = False
    head_visual_progress = 0.0
    tail_visual_progress = 0.0
    if connector.paired_progress:
        paired, head_visual_progress, tail_visual_progress = shared_connector_progress(
            head.timescale_group,
            head.target_position,
            tail.target_position,
            head.target_time,
            tail.target_time,
            current_time,
        )
    if paired:
        offset = head.visual_y_offset
        head_visual_progress -= offset
        tail_visual_progress -= offset
    else:
        tail_visual_progress = note_visual_progress(
            tail, connector.tail_trajectory_first, connector.tail_trajectory_second, current_time
        )
    head_passed = current_time >= head.target_time and not segment_head.segment_through_judge_line
    head_frac = 0.0
    if head_passed:
        head_frac = safe_unlerp_clamped(head.target_time, tail.target_time, current_time)
        head_visual_progress = 1.0 - lerp(head.visual_y_offset, tail.visual_y_offset, head_frac)
    elif not paired:
        head_visual_progress = note_visual_progress(
            head, connector.head_trajectory_first, connector.head_trajectory_second, current_time
        )

    if connector.stage_strip and not head.stage_ref.get().props.mask_notes:
        draw_stage_strip(
            connector.render_info,
            head,
            head_visual_progress,
            tail_visual_progress,
            connector.strip_cache,
            visual_state,
            connector.animation_start_time,
        )
        return
    # In a dense section most connectors are outside the visible span. draw_connector skips them on these
    # same conditions, so they are tested here, before the transforms and masks it would not use.
    if connector_outside_view(
        segment_head.segment_presentation,
        head_visual_progress,
        tail_visual_progress,
        current_time if head_passed else head.target_time,
        tail.target_time,
        shared_stage_transform,
    ):
        return
    if shared_stage_transform:
        tail_note_alpha = tail.visual_note_alpha
        if tail_note_alpha <= 0:
            return
        head_note_alpha = tail_note_alpha
    head_transform = +StageTransform
    tail_transform = +StageTransform
    tail_transform @= tail.visual_stage_transform()
    if shared_stage_transform:
        head_transform @= tail_transform
    else:
        head_transform @= head.visual_stage_transform()
    head_mask = +VisualMask
    tail_mask = tail.visual_mask
    if shared_stage_transform:
        head_mask @= tail_mask
    else:
        head_mask @= head.visual_mask
    head_alpha_frac = connector.head_alpha_frac
    tail_alpha_frac = connector.tail_alpha_frac
    if head_passed:
        head_target_time = current_time
        head_note_alpha = lerp(head_note_alpha, tail_note_alpha, head_frac)
        if head_alpha_frac >= 0:
            head_alpha_frac = lerp(head_alpha_frac, tail_alpha_frac, head_frac)
        if is_in_step_ease(connector.ease_type) or head_frac <= 0:
            head_lane = head.visual_lane
            head_size = head.size
            head_ease_frac = head.head_ease_frac
        else:
            head_ease_frac = lerp(head.head_ease_frac, tail.tail_ease_frac, head_frac)
            head_interp_frac = get_connector_interp_frac(
                connector.ease_type,
                head.head_ease_frac,
                tail.tail_ease_frac,
                head_ease_frac,
                head_frac,
            )
            head_lane = lerp(head.visual_lane, tail.visual_lane, head_interp_frac)
            head_size = lerp(head.size, tail.size, head_interp_frac)
            if head_mask.enabled and tail_mask.enabled:
                head_mask.left = lerp(head_mask.left, tail_mask.left, head_interp_frac)
                head_mask.right = lerp(head_mask.right, tail_mask.right, head_interp_frac)
            # The head has passed the judge line. Blend distinct endpoint transforms at its current position.
            if not shared_stage_transform:
                head_transform @= blend_stage_transform(head_transform, tail_transform, head_interp_frac)
    else:
        head_lane = head.visual_lane
        head_size = head.size
        head_target_time = head.target_time
        head_ease_frac = head.head_ease_frac

    tail_ease_frac = tail.tail_ease_frac
    if connector.time_attachment_slice:
        # Same-beat slices of time attachments use their own elevation span.
        head_ease_frac = 0.0
        tail_ease_frac = 1.0

    elevation_preparation = alloc(ElevationTransformPreparation)
    elevation_preparation.ready = False
    elevation_preparation.cache_valid = False

    def elevation_transform(interp_frac: float, elevation_frac: float) -> StageTransform:
        if not elevation_preparation.ready:
            camera = current_layout_transform()
            elevation_preparation.projection.prepare(camera)
            prepare_note_elevation(head, camera, elevation_preparation.projection, elevation_preparation.head)
            prepare_note_elevation(tail, camera, elevation_preparation.projection, elevation_preparation.tail)
            elevation_preparation.ready = True
        return elevation_preparation.at(interp_frac, elevation_frac)

    def screen_transform(transform: StageTransform) -> StageScreenTransform:
        result = +StageScreenTransform
        use_stage_transform = False
        if shared_stage_transform and tail.stage_ref.index > 0 and tail.elevation == 0.0:
            stage = tail.stage_ref.get()
            if stage.props.has_transform():
                result @= stage.visual_screen_transform
                use_stage_transform = True
        if not use_stage_transform:
            result @= transform.to_screen_transform()
        return result

    draw_connector(
        kind=connector.kind,
        render_info=connector.render_info,
        visibility_checked=True,
        animation_start_time=connector.animation_start_time,
        visual_state=visual_state,
        ease_type=connector.ease_type,
        head_lane=head_lane,
        head_size=head_size,
        head_visual_progress=head_visual_progress,
        head_target_time=head_target_time,
        head_ease_frac=head_ease_frac,
        tail_lane=tail.visual_lane,
        tail_size=tail.size,
        tail_visual_progress=tail_visual_progress,
        tail_target_time=tail.target_time,
        tail_ease_frac=tail_ease_frac,
        segment_head_target_time=segment_head.target_time,
        segment_head_lane=segment_head.lane,
        segment_head_alpha=segment_head.segment_alpha,
        segment_tail_target_time=segment_tail.target_time,
        segment_tail_alpha=segment_tail.segment_alpha,
        layer=segment_head.segment_layer,
        presentation=segment_head.segment_presentation,
        bypass_tail_target_time_check=segment_head.segment_through_judge_line,
        head_transform=head_transform,
        tail_transform=tail_transform,
        shared_transform=shared_stage_transform,
        screen_transform=screen_transform,
        head_note_alpha=head_note_alpha,
        tail_note_alpha=tail_note_alpha,
        head_mask=head_mask,
        tail_mask=tail_mask,
        ease_over_elevation=connector.ease_over_elevation,
        same_stage=head.stage_ref.index == tail.stage_ref.index,
        unattached_endpoints=connector.ease_over_elevation
        and not head_passed
        and not head.is_attached
        and not tail.is_attached,
        elevation_transform=elevation_transform,
        head_alpha_frac=head_alpha_frac,
        tail_alpha_frac=tail_alpha_frac,
    )
