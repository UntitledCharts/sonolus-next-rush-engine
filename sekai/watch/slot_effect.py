from sonolus.script.archetype import WatchArchetype, entity_memory
from sonolus.script.sprite import Sprite

from sekai.lib import archetype_names
from sekai.lib.layout import NoteStageParams
from sekai.lib.options import Options
from sekai.lib.slot_effect import (
    SLOT_EFFECT_DURATION,
    SLOT_GLOW_EFFECT_DURATION,
    SlotEffectLayout,
)


class WatchSlotGlowEffect(WatchArchetype):
    name = archetype_names.SLOT_GLOW_EFFECT

    sprite: Sprite = entity_memory()
    start_time: float = entity_memory()
    lane: float = entity_memory()
    size: float = entity_memory()
    y_offset: float = entity_memory()
    stage: NoteStageParams = entity_memory()
    layout: SlotEffectLayout = entity_memory()

    def spawn_time(self) -> float:
        return self.start_time

    def despawn_time(self) -> float:
        return self.start_time + SLOT_GLOW_EFFECT_DURATION / Options.effect_animation_speed

    def update_parallel(self):
        self.layout.draw(
            self.sprite, self.start_time, self.despawn_time(), self.lane, self.y_offset, self.stage, glow_size=self.size
        )


class WatchSlotEffect(WatchArchetype):
    name = archetype_names.SLOT_EFFECT

    sprite: Sprite = entity_memory()
    start_time: float = entity_memory()
    lane: float = entity_memory()
    y_offset: float = entity_memory()
    stage: NoteStageParams = entity_memory()
    layout: SlotEffectLayout = entity_memory()

    def spawn_time(self) -> float:
        return self.start_time

    def despawn_time(self) -> float:
        return self.start_time + SLOT_EFFECT_DURATION / Options.effect_animation_speed

    def update_parallel(self):
        self.layout.draw(self.sprite, self.start_time, self.despawn_time(), self.lane, self.y_offset, self.stage)


WATCH_SLOT_EFFECT_ARCHETYPES = (
    WatchSlotGlowEffect,
    WatchSlotEffect,
)
