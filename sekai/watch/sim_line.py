from math import inf

from sonolus.script.archetype import EntityRef, WatchArchetype, callback, entity_data, entity_memory, imported
from sonolus.script.runtime import time

from sekai.debug import DISABLE_NOTES
from sekai.lib import archetype_names
from sekai.lib.options import Options
from sekai.lib.sim_line import draw_sim_line
from sekai.lib.timescale import MIN_START_TIME, TrajectoryCache
from sekai.lib.timescale_consumer import (
    note_visibility_end,
    register_note_group_window,
    register_progress_consumer,
)
from sekai.watch.note import WatchBaseNote


class WatchSimLine(WatchArchetype):
    name = archetype_names.SIM_LINE

    left_ref: EntityRef[WatchBaseNote] = imported(name="left")
    right_ref: EntityRef[WatchBaseNote] = imported(name="right")

    shared_stage_transform: bool = entity_data()
    shared_progress: bool = entity_data()
    left_trajectory_first: TrajectoryCache = entity_memory()
    left_trajectory_second: TrajectoryCache = entity_memory()
    right_trajectory_first: TrajectoryCache = entity_memory()
    right_trajectory_second: TrajectoryCache = entity_memory()

    start_time: float = entity_data()
    scheduled_spawn_time: float = entity_data()
    end_time: float = entity_data()

    @callback(order=1)
    def preprocess(self):
        self.start_time = inf
        self.scheduled_spawn_time = inf
        if DISABLE_NOTES or not Options.sim_line_enabled:
            return
        if not self.left.preprocess_done or not self.right.preprocess_done:
            return
        # Hiding either endpoint hides the line.
        visibility_end = min(note_visibility_end(self.left), note_visibility_end(self.right))
        if visibility_end <= MIN_START_TIME:
            return
        # A line fades out at a progress difference of one, before it can span the approach.
        start_time = min(self.left.scheduled_spawn_time, self.right.scheduled_spawn_time)
        if start_time == inf or start_time >= visibility_end:
            return
        self.end_time = min(self.left.despawn_time(), self.right.despawn_time(), self.left.target_time, visibility_end)
        self.left.extend_stage_windows(start_time - 1.0, self.end_time + 1.0)
        self.right.extend_stage_windows(start_time - 1.0, self.end_time + 1.0)

        register_progress_consumer(self.left)
        left, right = self.left, self.right
        self.shared_stage_transform = (
            not left.is_attached
            and not right.is_attached
            and left.stage_ref.index == right.stage_ref.index
            and left.elevation == right.elevation
        )
        self.shared_progress = (
            self.shared_stage_transform
            and left.target_time == right.target_time
            and left.timescale_group.index == right.timescale_group.index
        )
        if not self.shared_progress:
            register_progress_consumer(right)
        register_note_group_window(self.left, start_time, self.end_time)
        register_note_group_window(self.right, start_time, self.end_time)
        self.start_time = start_time
        self.scheduled_spawn_time = start_time

    def spawn_time(self) -> float:
        if DISABLE_NOTES:
            return 1e8
        return self.scheduled_spawn_time

    def despawn_time(self) -> float:
        return self.end_time

    def update_parallel(self):
        if time() < self.start_time:
            return
        draw_sim_line(self, time())

    @property
    def left(self) -> WatchBaseNote:
        return self.left_ref.get()

    @property
    def right(self) -> WatchBaseNote:
        return self.right_ref.get()
