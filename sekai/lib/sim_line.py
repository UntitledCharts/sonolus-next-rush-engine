from __future__ import annotations

from math import inf
from typing import TYPE_CHECKING

from sonolus.script.interval import Interval, clamp, lerp, unlerp, unlerp_clamped
from sonolus.script.runtime import time

from sekai.debug import DISABLE_NOTES
from sekai.lib.layer import get_z, layers
from sekai.lib.layout import (
    IDENTITY_STAGE_SCREEN_TRANSFORM,
    DynamicLayout,
    StageScreenTransform,
    approach,
    get_alpha,
    layout_sim_line,
    segment_outside_progress_range,
)
from sekai.lib.note_geometry import share_stage_transform, share_trajectory
from sekai.lib.options import Options
from sekai.lib.skin import ActiveSkin
from sekai.lib.timescale import MIN_START_TIME, group_hide_notes
from sekai.lib.timescale_consumer import note_progress, note_visibility_end

if TYPE_CHECKING:
    from sekai.play.sim_line import SimLine
    from sekai.watch.sim_line import WatchSimLine


def prepare_sim_line(line: SimLine | WatchSimLine) -> Interval:
    left, right = line.left, line.right
    start, end = inf, inf
    if not DISABLE_NOTES and Options.sim_line_enabled and left.preprocess_done and right.preprocess_done:
        line.shared_trajectory = share_trajectory(left, right)
        line.shared_stage_transform = share_stage_transform(left, right)
        # Hiding either endpoint hides the line. It also fades out at a progress
        # difference of one, so it cannot span the approach before either note is due.
        end = min(note_visibility_end(left), note_visibility_end(right))
        start = min(left.scheduled_spawn_time, right.scheduled_spawn_time)
        if end <= MIN_START_TIME or start >= end:
            start = inf
    return Interval(start, end)


def draw_sim_line(line: SimLine | WatchSimLine):
    left = line.left
    right = line.right
    shared = line.shared_stage_transform
    if group_hide_notes(left.timescale_group) or (
        not line.shared_trajectory and group_hide_notes(right.timescale_group)
    ):
        return
    left_note_alpha = left.visual_note_alpha
    right_note_alpha = left_note_alpha if shared else right.visual_note_alpha
    if left_note_alpha <= 0 or right_note_alpha <= 0:
        return
    left_lane, left_size = left.visual_extents
    right_lane, right_size = right.visual_extents
    if left_size <= 0 or right_size <= 0:
        return

    left_progress = note_progress(left, line.left_trajectory_first, line.left_trajectory_second, time())
    right_progress = (
        left_progress
        if line.shared_trajectory
        else note_progress(right, line.right_trajectory_first, line.right_trajectory_second, time())
    )
    left_offset = left.visual_y_offset
    left_visual_progress = left_progress - left_offset
    right_visual_progress = right_progress - (left_offset if shared else right.visual_y_offset)
    if segment_outside_progress_range(left_visual_progress, right_visual_progress):
        return
    if (left_visual_progress < 1 < right_visual_progress) or (left_visual_progress > 1 > right_visual_progress):
        return

    left_target_time = left.target_time
    right_target_time = right.target_time
    progress_diff = abs(left_visual_progress - right_visual_progress)
    fade_alpha = unlerp_clamped(1, 0.5, progress_diff)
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

    adj_left_progress = clamp(left_visual_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff)
    adj_right_progress = clamp(right_visual_progress, DynamicLayout.progress_start, DynamicLayout.progress_cutoff)
    if progress_diff > 1e-6:
        adj_left_frac = unlerp(left_visual_progress, right_visual_progress, adj_left_progress)
        adj_right_frac = unlerp(left_visual_progress, right_visual_progress, adj_right_progress)
        adj_left_lane = lerp(left_lane, right_lane, adj_left_frac)
        adj_right_lane = lerp(left_lane, right_lane, adj_right_frac)
    else:
        adj_left_lane = left_lane
        adj_right_lane = right_lane
    adj_left_travel = approach(adj_left_progress)
    adj_right_travel = adj_left_travel if adj_left_progress == adj_right_progress else approach(adj_right_progress)
    left_transform = +StageScreenTransform
    if not shared or left.has_stage_transform():
        left_transform @= left.visual_stage_transform().to_screen_transform()
    else:
        left_transform @= IDENTITY_STAGE_SCREEN_TRANSFORM
    right_transform = +StageScreenTransform
    if shared:
        right_transform @= left_transform
    else:
        right_transform @= right.visual_stage_transform().to_screen_transform()
    layout = layout_sim_line(
        adj_left_lane,
        adj_left_travel,
        adj_right_lane,
        adj_right_travel,
        left_transform,
        right_transform,
    )
    z = get_z(
        layers.sim_line,
        (left_target_time + right_target_time) / 2,
        (left_lane + right_lane) / 2,
        # Keep the line below both endpoint notes.
        elevation=min(left_transform.elevation, right_transform.elevation),
    )
    ActiveSkin.sim_line.draw(layout, z=z.tuple, a=a)
