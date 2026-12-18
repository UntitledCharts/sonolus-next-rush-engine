from __future__ import annotations

from sonolus.script.archetype import PlayArchetype, callback
from sonolus.script.array import Array, Dim
from sonolus.script.containers import ArrayMap, ArraySet, VarArray
from sonolus.script.globals import level_memory
from sonolus.script.interval import clamp
from sonolus.script.iterator import maybe_next
from sonolus.script.runtime import Touch, screen, time, touches

from sekai.lib import archetype_names
from sekai.lib.buckets import SLIDE_END_LOCKOUT_DURATION
from sekai.lib.layout import DynamicLayout, Layout, segment_closeness_score, stage_aspect_ratio_locked
from sekai.lib.note import is_head
from sekai.lib.options import Options
from sekai.play import note

INPUT_SLOTS = 16
INPUT_SCORE_TIME_SCALE = 0.05


@level_memory
class InputState:
    processed_touches: VarArray[Touch, Dim[32]]
    disallowed_empty_touches: ArraySet[int, Dim[32]]
    disallowed_release_touches: ArrayMap[int, float, Dim[32]]


def preprocess_touches():
    result = InputState.processed_touches
    result.clear()

    should_correct = Options.edge_touch_correction and stage_aspect_ratio_locked()
    field_bottom = screen().center.y - Layout.field_h / 2
    field_top = screen().center.y + Layout.field_h / 2

    for raw_touch in touches():
        if result.is_full():
            break

        touch = +raw_touch
        if should_correct:
            prev_position = raw_touch.prev_position
            touch.position.y = clamp(raw_touch.position.y, field_bottom, field_top)
            touch.start_position.y = clamp(raw_touch.start_position.y, field_bottom, field_top)
            touch.delta.y = touch.position.y - clamp(prev_position.y, field_bottom, field_top)
        result.append(touch)


def processed_touches() -> VarArray[Touch, Dim[32]]:
    return InputState.processed_touches


def disallow_empty(touch: Touch):
    InputState.disallowed_empty_touches.add(touch.id)


def disallow_release(touch: Touch, until_time: float):
    if touch.id in InputState.disallowed_release_touches:
        until_time = max(InputState.disallowed_release_touches[touch.id], until_time)
    InputState.disallowed_release_touches[touch.id] = until_time


def is_allowed_empty(touch: Touch) -> bool:
    return touch.id not in InputState.disallowed_empty_touches


def is_allowed_release(touch: Touch, target_note: note.BaseNote) -> bool:
    if touch.id not in InputState.disallowed_release_touches:
        return True
    if InputState.disallowed_release_touches[touch.id] <= target_note.target_time:
        return True
    if target_note.active_head_ref.index <= 0:
        return False

    # Ignore the lockout if no finger remains inside the slide.
    bounds = target_note.active_head_ref.get().active_connector_info.input_bounds
    ongoing = False
    for other in processed_touches():
        if not other.ended and bounds.contains_point(other.position):
            ongoing = True
            break
    return not ongoing


class InputManager(PlayArchetype):
    name = archetype_names.INPUT_MANAGER

    @callback(order=-4)
    def update_sequential(self):
        preprocess_touches()
        note.NoteMemory.active_tap_input_notes.clear()
        note.NoteMemory.active_release_input_notes.clear()

    @callback(order=-1)
    def touch(self):
        update_input_state()
        preassign_inputs(release=False)
        preassign_inputs(release=True)


def update_input_state():
    old_disallowed_empty_touches = +InputState.disallowed_empty_touches
    InputState.disallowed_empty_touches.clear()
    for existing_id in old_disallowed_empty_touches:
        maybe_touch = maybe_next(touch for touch in processed_touches() if touch.id == existing_id)
        if maybe_touch.is_nothing:
            continue
        touch = maybe_touch.get()
        disallow_empty(touch)

    old_disallowed_release_touches = +InputState.disallowed_release_touches
    InputState.disallowed_release_touches.clear()
    for existing_id, until_time in old_disallowed_release_touches.items():
        maybe_touch = maybe_next(touch for touch in processed_touches() if touch.id == existing_id)
        if maybe_touch.is_nothing:
            continue
        touch = maybe_touch.get()
        InputState.disallowed_release_touches[touch.id] = until_time


def preassign_inputs(*, release: bool):
    active = note.NoteMemory.active_release_input_notes if release else note.NoteMemory.active_tap_input_notes
    if len(active) == 0:
        return
    active.sort(key=lambda ref: ref.get().target_time)

    touch_count = min(INPUT_SLOTS, len(processed_touches()))
    available = +Array[bool, Dim[INPUT_SLOTS]]
    for i in range(touch_count):
        touch = processed_touches()[i]
        available[i] = touch.ended if release else touch.started

    scores = +Array[float, Dim[INPUT_SLOTS]]
    preferred = +Array[int, Dim[INPUT_SLOTS]]

    # Each successful round assigns at least one remaining touch.
    for _ in range(touch_count):
        for i in range(touch_count):
            scores[i] = 0.0
            preferred[i] = -1

        for i in range(touch_count):
            if not available[i]:
                continue
            touch = processed_touches()[i]
            for note_i in range(len(active)):
                target_note = active[note_i].get()
                if target_note.captured_touch_id != 0:
                    continue
                if not target_note.hitbox.bounds.contains_point(touch.position):
                    continue
                if touch.time not in target_note.unadjusted_input_interval:
                    continue
                if release and not is_allowed_release(touch, target_note):
                    continue
                score = (
                    segment_closeness_score(touch.position, target_note.hitbox.target) / DynamicLayout.w_scale
                    + (time() - target_note.target_time) / INPUT_SCORE_TIME_SCALE
                )
                if preferred[i] == -1 or score > scores[i]:
                    scores[i] = score
                    preferred[i] = note_i

        any_assigned = False
        for i in range(touch_count):
            note_i = preferred[i]
            if note_i < 0:
                continue
            is_best = True
            for j in range(touch_count):
                if j == i or preferred[j] != note_i:
                    continue
                if scores[j] > scores[i] or (scores[j] == scores[i] and j < i):
                    is_best = False
                    break
            if not is_best:
                continue
            target_note = active[note_i].get()
            touch = processed_touches()[i]
            disallow_empty(touch)
            if not release and not is_head(target_note.kind):
                disallow_release(touch, target_note.target_time + SLIDE_END_LOCKOUT_DURATION)
            target_note.captured_touch_id = touch.id
            target_note.captured_touch_time = touch.time if release else min(touch.time, touch.start_time)
            available[i] = False
            any_assigned = True

        if not any_assigned:
            break
