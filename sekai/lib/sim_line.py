from typing import Any

from sonolus.script.interval import clamp, lerp, unlerp, unlerp_clamped
from sonolus.script.quad import Quad
from sonolus.script.vec import Vec2

from sekai.lib.layer import get_z, layers
from sekai.lib.layout import (
    IDENTITY_STAGE_SCREEN_TRANSFORM,
    DynamicLayout,
    StageScreenTransform,
    approach,
    get_alpha,
    layout_sim_line,
    tilt_width_factor,
)
from sekai.lib.options import Options
from sekai.lib.skin import ActiveSkin
from sekai.lib.timescale import group_hide_notes
from sekai.lib.timescale_consumer import note_visual_progress, static_note_progress


def sim_line_visible(left_visual_progress: float, right_visual_progress: float) -> bool:
    """Return whether a line between notes at these progresses can be drawn, before computing its geometry."""
    if not Options.sim_line_enabled:
        return False
    if left_visual_progress < DynamicLayout.progress_start and right_visual_progress < DynamicLayout.progress_start:
        return False
    if left_visual_progress > DynamicLayout.progress_cutoff and right_visual_progress > DynamicLayout.progress_cutoff:
        return False
    return not (
        (left_visual_progress < 1 < right_visual_progress) or (left_visual_progress > 1 > right_visual_progress)
    )


def draw_static_sim_line(line: Any, now: float):
    """Equal-time endpoints on the same untransformed stage share depth and opacity."""
    left = line.left
    if group_hide_notes(left.timescale_group):
        return
    progress = static_note_progress(left, line.left_trajectory_first, now)
    if not DynamicLayout.progress_start <= progress <= DynamicLayout.progress_cutoff:
        return
    travel = approach(progress)
    right = line.right
    layout = +Quad
    w = tilt_width_factor(travel)
    if DynamicLayout.rotate == 0 and w > 0 and DynamicLayout.w_scale > 0 and left.lane != right.lane:
        xl = min(left.lane, right.lane) * w * DynamicLayout.w_scale + DynamicLayout.x_translate
        xr = max(left.lane, right.lane) * w * DynamicLayout.w_scale + DynamicLayout.x_translate
        y = travel * DynamicLayout.h_scale + DynamicLayout.t
        h = DynamicLayout.scaled_note_h * w if xl != xr else 0.0
        layout @= Quad(bl=Vec2(xl, y + h), br=Vec2(xr, y + h), tl=Vec2(xl, y - h), tr=Vec2(xr, y - h))
    else:
        layout @= layout_sim_line(
            left.lane, travel, right.lane, travel, IDENTITY_STAGE_SCREEN_TRANSFORM, IDENTITY_STAGE_SCREEN_TRANSFORM
        )
    z = get_z(layers.sim_line, left.target_time, (left.lane + right.lane) / 2)
    ActiveSkin.sim_line.draw(layout, z=z.tuple, a=get_alpha(left.target_time))


def draw_sim_line(line: Any, now: float):
    if group_hide_notes(line.left.timescale_group) or (
        not line.shared_progress and group_hide_notes(line.right.timescale_group)
    ):
        return
    left_alpha = line.left.visual_note_alpha
    right_alpha = left_alpha if line.shared_stage_transform else line.right.visual_note_alpha
    if left_alpha <= 0 or right_alpha <= 0:
        return
    left_lane, left_size = line.left.visual_extents
    right_lane, right_size = line.right.visual_extents
    if left_size <= 0 or right_size <= 0:
        return
    left_visual_progress = note_visual_progress(line.left, line.left_trajectory_first, line.left_trajectory_second, now)
    right_visual_progress = (
        left_visual_progress
        if line.shared_progress
        else note_visual_progress(line.right, line.right_trajectory_first, line.right_trajectory_second, now)
    )
    # Skip the stage transforms for lines that will not be drawn.
    if not sim_line_visible(left_visual_progress, right_visual_progress):
        return
    if abs(left_visual_progress - right_visual_progress) >= 1:
        return
    left_transform = +StageScreenTransform
    right_transform = +StageScreenTransform
    # Notes without a stage transform draw with the identity, as in BaseNote.
    if line.left.has_stage_transform() or line.right.has_stage_transform():
        left_transform @= line.left.visual_stage_transform().to_screen_transform()
        # Sonolus.py requires a separate record copy on each control-flow path.
        if line.shared_stage_transform:
            right_transform @= left_transform
        else:
            right_transform @= line.right.visual_stage_transform().to_screen_transform()
    else:
        left_transform @= IDENTITY_STAGE_SCREEN_TRANSFORM
        right_transform @= IDENTITY_STAGE_SCREEN_TRANSFORM
    _draw_visible_line(
        left_lane=left_lane,
        left_visual_progress=left_visual_progress,
        left_target_time=line.left.target_time,
        right_lane=right_lane,
        right_visual_progress=right_visual_progress,
        right_target_time=line.right.target_time,
        left_transform=left_transform,
        right_transform=right_transform,
        left_note_alpha=left_alpha,
        right_note_alpha=right_alpha,
    )


def _draw_visible_line(
    left_lane: float,
    left_visual_progress: float,
    left_target_time: float,
    right_lane: float,
    right_visual_progress: float,
    right_target_time: float,
    left_transform: StageScreenTransform,
    right_transform: StageScreenTransform,
    left_note_alpha: float,
    right_note_alpha: float,
):
    adj_left_progress = clamp(left_visual_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff)
    adj_right_progress = clamp(right_visual_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff)
    if abs(left_visual_progress - right_visual_progress) > 1e-6:
        adj_left_frac = unlerp(left_visual_progress, right_visual_progress, adj_left_progress)
        adj_right_frac = unlerp(left_visual_progress, right_visual_progress, adj_right_progress)
        adj_left_lane = lerp(left_lane, right_lane, adj_left_frac)
        adj_right_lane = lerp(left_lane, right_lane, adj_right_frac)
    else:
        adj_left_lane = left_lane
        adj_right_lane = right_lane
    adj_left_travel = approach(adj_left_progress)
    adj_right_travel = adj_left_travel if adj_left_progress == adj_right_progress else approach(adj_right_progress)
    layout = layout_sim_line(
        adj_left_lane,
        adj_left_travel,
        adj_right_lane,
        adj_right_travel,
        left_transform,
        right_transform,
    )
    progress_diff = abs(left_visual_progress - right_visual_progress)
    fade_alpha = unlerp_clamped(1, 0.5, progress_diff)
    z = get_z(
        layers.sim_line,
        (left_target_time + right_target_time) / 2,
        (left_lane + right_lane) / 2,
        # Keep the line below both endpoint notes.
        elevation=min(left_transform.elevation, right_transform.elevation),
    )
    a = (
        min(
            get_alpha(left_target_time) * left_note_alpha,
            get_alpha(right_target_time) * right_note_alpha,
            1.0,
        )
        * fade_alpha
    )
    if a <= 0:
        return
    ActiveSkin.sim_line.draw(layout, z=z.tuple, a=a)
