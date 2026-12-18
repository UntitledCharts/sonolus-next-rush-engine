from math import inf

from sonolus.script.archetype import EntityRef, PlayArchetype, callback, entity_data, entity_memory, imported
from sonolus.script.runtime import time

from sekai.debug import DISABLE_NOTES
from sekai.lib import archetype_names
from sekai.lib.sim_line import draw_sim_line, prepare_sim_line
from sekai.lib.timescale import TrajectoryCache
from sekai.lib.timescale_consumer import register_note_group_window
from sekai.play.note import BaseNote


class SimLine(PlayArchetype):
    name = archetype_names.SIM_LINE

    left_ref: EntityRef[BaseNote] = imported(name="left")
    right_ref: EntityRef[BaseNote] = imported(name="right")

    shared_trajectory: bool = entity_data()
    shared_stage_transform: bool = entity_data()
    left_trajectory_first: TrajectoryCache = entity_memory()
    left_trajectory_second: TrajectoryCache = entity_memory()
    right_trajectory_first: TrajectoryCache = entity_memory()
    right_trajectory_second: TrajectoryCache = entity_memory()

    spawn_time: float = entity_data()
    visibility_end_time: float = entity_data()

    @callback(order=1)
    def preprocess(self):
        visibility = prepare_sim_line(self)
        start_time, self.visibility_end_time = visibility.start, visibility.end
        self.spawn_time = start_time
        if start_time == inf:
            return
        end_time = min(max(self.left.target_time, self.right.target_time), self.visibility_end_time) + 1.0
        self.left.extend_stage_windows(start_time - 1.0, end_time)
        self.right.extend_stage_windows(start_time - 1.0, end_time)

        # Keep timescale groups active through the line's final update.
        group_end = max(start_time, min(self.left.target_time, self.visibility_end_time))
        register_note_group_window(self.left, start_time, group_end)
        register_note_group_window(self.right, start_time, group_end)

    def spawn_order(self) -> float:
        if DISABLE_NOTES:
            return 1e8
        return self.spawn_time

    def should_spawn(self) -> bool:
        if DISABLE_NOTES:
            return False
        return time() >= self.spawn_time

    def update_parallel(self):
        if (
            self.left.is_despawned
            or self.right.is_despawned
            or time() > self.left.target_time
            or time() >= self.visibility_end_time
        ):
            self.despawn = True
            return
        draw_sim_line(self)

    @property
    def left(self) -> BaseNote:
        return self.left_ref.get()

    @property
    def right(self) -> BaseNote:
        return self.right_ref.get()
