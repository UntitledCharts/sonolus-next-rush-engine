from sonolus.script.archetype import EntityRef, WatchArchetype, callback, entity_memory
from sonolus.script.runtime import is_skip, time

from sekai.lib import archetype_names
from sekai.lib.custom_elements import LifeManager, ScoreBarCache, ScoreIndicator, reset_skill_hide
from sekai.lib.events import reset_fever_bounds
from sekai.lib.initialization import LastNote
from sekai.lib.layout import (
    IDENTITY_STAGE_SCREEN_TRANSFORM,
    StaticStageData,
    refresh_layout,
)
from sekai.lib.stage import draw_stage_and_accessories, get_stage_props, play_lane_particle
from sekai.watch.dynamic_stage import WatchDynamicStage


class WatchStaticStage(WatchArchetype):
    name = archetype_names.STATIC_STAGE
    dead_time: float = entity_memory()
    score_cache: ScoreBarCache = entity_memory()

    def spawn_time(self) -> float:
        return -1e8

    def despawn_time(self) -> float:
        return 1e8

    def initialize(self):
        self.dead_time = -2
        self.score_cache.ready = False

    @callback(order=-3)
    def update_sequential(self):
        refresh_layout()
        reset_fever_bounds()
        reset_skill_hide()

    def update_parallel(self):
        draw_stage_and_accessories(
            ScoreIndicator.ap,
            ScoreIndicator.score,
            ScoreIndicator.note_score,
            ScoreIndicator.note_time,
            ScoreIndicator.percentage,
            StaticStageData.background_cover,
            StaticStageData.dead_effect_quads,
            StaticStageData.ui_layout,
            self.score_cache,
            LifeManager.life / LifeManager.scale,
            LastNote.last_time,
            self.dead_time,
            StaticStageData.layout_stage,
        )
        if LifeManager.life == 0 and self.dead_time != -2:
            self.dead_time = time()


class WatchScheduledLaneEffect(WatchArchetype):
    name = archetype_names.SCHEDULED_LANE_EFFECT

    lane: float = entity_memory()
    target_time: float = entity_memory()
    stage_ref: EntityRef[WatchDynamicStage] = entity_memory()
    played: bool = entity_memory()

    def spawn_time(self) -> float:
        return self.target_time

    def despawn_time(self) -> float:
        return self.target_time + 1

    def initialize(self):
        self.played = False

    def update_sequential(self):
        if self.played:
            return
        self.played = True
        if is_skip():
            return
        transform = +IDENTITY_STAGE_SCREEN_TRANSFORM
        y_offset = 0.0
        if self.stage_ref.index > 0:
            props = get_stage_props(self.stage_ref.get(), self.target_time, right_limit=True)
            transform @= props.stage_transform().to_screen_transform()
            y_offset = props.y_offset
        play_lane_particle(self.lane, transform, y_offset=y_offset)
