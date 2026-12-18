from __future__ import annotations

from typing import TYPE_CHECKING

from sonolus.script.interval import clamp, lerp, unlerp, unlerp_clamped
from sonolus.script.runtime import time

from sekai.lib.layer import get_z, layers
from sekai.lib.layout import (
    DynamicLayout,
    approach,
    get_alpha,
    layout_sim_line,
    segment_outside_progress_range,
)
from sekai.lib.options import Options
from sekai.lib.skin import ActiveSkin
from sekai.lib.timescale import group_hide_notes
from sekai.lib.timescale_consumer import note_visual_progress, prepare_note_trajectories

if TYPE_CHECKING:
    from sekai.play.sim_line import SimLine
    from sekai.watch.sim_line import WatchSimLine


def draw_sim_line(line: SimLine | WatchSimLine):
    if not Options.sim_line_enabled:
        return
    left = line.left
    right = line.right
    if group_hide_notes(left.timescale_group) or group_hide_notes(right.timescale_group):
        return
    left_note_alpha = left.visual_note_alpha
    right_note_alpha = right.visual_note_alpha
    if left_note_alpha <= 0 or right_note_alpha <= 0:
        return
    left_lane, left_size = left.visual_extents
    right_lane, right_size = right.visual_extents
    if left_size <= 0 or right_size <= 0:
        return

    prepare_note_trajectories(left, line.left_trajectory_first, line.left_trajectory_second, time())
    prepare_note_trajectories(right, line.right_trajectory_first, line.right_trajectory_second, time())
    left_visual_progress = note_visual_progress(left, line.left_trajectory_first, line.left_trajectory_second, time())
    right_visual_progress = note_visual_progress(
        right, line.right_trajectory_first, line.right_trajectory_second, time()
    )
    if segment_outside_progress_range(left_visual_progress, right_visual_progress):
        return
    if (left_visual_progress < 1 < right_visual_progress) or (left_visual_progress > 1 > right_visual_progress):
        return

    left_transform = left.visual_stage_transform().to_screen_transform()
    right_transform = right.visual_stage_transform().to_screen_transform()
    left_target_time = left.target_time
    right_target_time = right.target_time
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
    adj_right_travel = approach(adj_right_progress)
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
