from math import inf
from typing import Any

from sonolus.script.archetype import get_archetype_by_name
from sonolus.script.array import Dim
from sonolus.script.containers import VarArray
from sonolus.script.interval import Interval, lerp
from sonolus.script.record import Record

from sekai.lib import archetype_names
from sekai.lib.ease import is_in_step_ease, safe_unlerp_clamped
from sekai.lib.layout import camera_approach_window, conservative_progress_bounds
from sekai.lib.stage import stage_note_visibility_end_before, stage_note_visibility_start
from sekai.lib.timescale import (
    MIN_START_TIME,
    TrajectoryCache,
    evaluate_trajectory,
    group_preempt_time,
    group_visibility_end,
    group_visibility_end_before,
    group_visibility_start,
    locate_time_from,
    register_group_window,
    timescale_change_archetype,
    timescale_group_archetype,
)
from sekai.lib.timescale_visibility import SPAWN_PADDING, VisibilitySource, first_visible


def register_note_group_window(note: Any, start: float, end: float) -> None:
    register_group_window(note.timescale_group, start, end)
    if note.is_attached:
        # Keep anchor groups active for attached notes, even if the anchors never spawn.
        register_group_window(note.attach_head_ref.get().timescale_group, start, end)
        register_group_window(note.attach_tail_ref.get().timescale_group, start, end)


class StoppedProgress(Record):
    """Cache both endpoints if the guide spawns near a stop."""

    event: int
    head: float
    tail: float

    def prepare(self, head: Any, tail: Any):
        group_index = head.timescale_group.index
        if group_index <= 0 or group_index != tail.timescale_group.index:
            return
        group = timescale_group_archetype().at(group_index)
        # Both targets must share one integrated timescale run.
        if group.has_scroll or min(head.target_position.event_ref, tail.target_position.event_ref) <= 0:
            return
        # Undo early spawn padding to try the event near the first visible frame.
        # The draw callback checks the actual event, including after Watch seeks.
        start = connector_approach_start(head, tail) + SPAWN_PADDING
        ref = locate_time_from(group_index, start, group.lookup_ref, use_visibility_index=True)
        if ref <= 0:
            return
        event = timescale_change_archetype().at(ref)
        if event.timescale != 0:
            return
        if event.next_ref.index > 0:
            if not is_in_step_ease(event.timescale_ease):
                return
            # The group integrates from the nearer end. Require the same coordinate at both.
            following = timescale_change_archetype().at(event.next_ref.index)
            if following.converted_skip != 0 or event.position != following.position:
                return
        self.event = ref
        origin = event.position.add(0.0)
        self.head = 1.0 - head.target_position.coordinate.difference(origin) / group.effective_preempt
        self.tail = 1.0 - tail.target_position.coordinate.difference(origin) / group.effective_preempt

    def applies_to(self, note: Any) -> bool:
        return self.event > 0 and self.event == timescale_group_archetype().at(note.timescale_group.index).current_event


def _basic_progress(note: Any, cache: TrajectoryCache, now: float) -> float:
    distance = evaluate_trajectory(note.timescale_group, note.target_time, note.target_position, cache, now)
    return 1.0 - distance / group_preempt_time(note.timescale_group)


def note_progress(note: Any, first: TrajectoryCache, second: TrajectoryCache, now: float) -> float:
    if not note.is_attached:
        return _basic_progress(note, first, now)
    head = note.attach_head_ref.get()
    tail = note.attach_tail_ref.get()
    same_beat = head.beat == tail.beat
    before_head = now < head.target_time
    # Same-beat attachments follow elevation until judgment, then stay on the line.
    if same_beat and not before_head:
        return 1.0
    head_progress = _basic_progress(head, first, now) if before_head else 1.0
    tail_progress = _basic_progress(tail, second, now)
    if same_beat:
        return lerp(head_progress, tail_progress, note.head_ease_frac)
    head_frac = 0.0 if before_head else safe_unlerp_clamped(head.target_time, tail.target_time, now)
    return lerp(head_progress, tail_progress, safe_unlerp_clamped(head_frac, 1.0, note.head_ease_frac))


def note_visual_progress(note: Any, first: TrajectoryCache, second: TrajectoryCache, now: float) -> float:
    return note_progress(note, first, second, now) - note.visual_y_offset


def basic_note_offset_bounds(note: Any) -> Interval:
    result = Interval(0, 0)
    if note.stage_ref.index > 0:
        result @= note.stage_ref.get().y_offset_bounds
    return result


def note_offset_bounds(note: Any) -> Interval:
    result = +Interval
    if note.is_attached:
        head = basic_note_offset_bounds(note.attach_head_ref.get())
        tail = basic_note_offset_bounds(note.attach_tail_ref.get())
        result @= Interval(min(head.start, tail.start), max(head.end, tail.end))
    else:
        result @= basic_note_offset_bounds(note)
    return result


def _basic_note_stage_visibility_end(note: Any) -> float:
    return note.stage_ref.get().note_visibility_end if note.stage_ref.index > 0 else inf


def note_stage_visibility_end(note: Any) -> float:
    """Return a time after which the note's stages keep it invisible."""
    if not note.is_attached:
        return _basic_note_stage_visibility_end(note)
    head = note.attach_head_ref.get()
    tail = note.attach_tail_ref.get()
    fraction = note.head_ease_frac
    if fraction <= 0:
        return _basic_note_stage_visibility_end(head)
    if fraction >= 1:
        return _basic_note_stage_visibility_end(tail)
    return max(_basic_note_stage_visibility_end(head), _basic_note_stage_visibility_end(tail))


def note_visibility_end(note: Any) -> float:
    """Return when timescale hiding or stage alpha keeps the note invisible for the rest of the level."""
    return min(group_visibility_end(note.timescale_group), note_stage_visibility_end(note))


def _basic_note_stage_visibility_start(note: Any, start: float) -> float:
    return stage_note_visibility_start(note.stage_ref.get(), start) if note.stage_ref.index > 0 else start


def note_stage_visibility_start(note: Any, start: float) -> float:
    """Return a later start if the note's stages keep it invisible after start."""
    if not note.is_attached:
        return _basic_note_stage_visibility_start(note, start)
    head = note.attach_head_ref.get()
    tail = note.attach_tail_ref.get()
    fraction = note.head_ease_frac
    if fraction <= 0:
        return _basic_note_stage_visibility_start(head, start)
    if fraction >= 1:
        return _basic_note_stage_visibility_start(tail, start)
    return min(_basic_note_stage_visibility_start(head, start), _basic_note_stage_visibility_start(tail, start))


def note_visibility_start(note: Any, start: float) -> float:
    """Return a spawn time after skipping known periods of invisibility."""
    if start == inf:
        return start
    return max(group_visibility_start(note.timescale_group, start), note_stage_visibility_start(note, start))


class _ConnectorVisibilityStage(Record):
    """Remember each stage's visibility boundary to avoid rescanning hidden intervals."""

    stage_index: int
    bound: float


def _append_connector_visibility_stages(
    note: Any, stages: VarArray[_ConnectorVisibilityStage, Dim[4]], bound: float
) -> None:
    if not note.is_attached:
        stages.append(_ConnectorVisibilityStage(note.stage_ref.index, bound))
    else:
        head = note.attach_head_ref.get()
        tail = note.attach_tail_ref.get()
        fraction = note.head_ease_frac
        if fraction <= 0:
            stages.append(_ConnectorVisibilityStage(head.stage_ref.index, bound))
        elif fraction >= 1:
            stages.append(_ConnectorVisibilityStage(tail.stage_ref.index, bound))
        else:
            stages.append(_ConnectorVisibilityStage(head.stage_ref.index, bound))
            stages.append(_ConnectorVisibilityStage(tail.stage_ref.index, bound))


def _visibility_stage(index: int) -> Any:
    return get_archetype_by_name(archetype_names.STAGE).at(index)


def connector_visibility_start(head: Any, tail: Any, group: Any, start: float, latest: float) -> float:
    """Skip connector hiding before latest, when its group hides it or both endpoint stages do."""
    if start >= latest:
        return start
    stages = +VarArray[_ConnectorVisibilityStage, Dim[4]]
    _append_connector_visibility_stages(head, stages, start)
    _append_connector_visibility_stages(tail, stages, start)
    while start < latest:
        previous = start
        start = min(latest, group_visibility_start(group, start))
        if start >= latest:
            break
        stage_start = latest
        for i in range(len(stages)):
            source = stages[i]
            if source.bound <= start:
                source.bound = (
                    stage_note_visibility_start(_visibility_stage(source.stage_index), start, latest)
                    if source.stage_index > 0
                    else start
                )
            stage_start = min(stage_start, source.bound)
            if stage_start == start:
                break
        start = stage_start
        if start == previous:
            break
    return start


def connector_visibility_end(head: Any, tail: Any, group: Any, end: float, earliest: float) -> float:
    """Trim connector hiding before an exclusive end, stopping at earliest."""
    if end <= earliest:
        return end
    stages = +VarArray[_ConnectorVisibilityStage, Dim[4]]
    _append_connector_visibility_stages(head, stages, end)
    _append_connector_visibility_stages(tail, stages, end)
    while end > earliest:
        previous = end
        end = max(earliest, group_visibility_end_before(group, end))
        if end <= earliest:
            break
        stage_end = earliest
        for i in range(len(stages)):
            source = stages[i]
            if source.bound >= end:
                source.bound = (
                    stage_note_visibility_end_before(_visibility_stage(source.stage_index), end, earliest)
                    if source.stage_index > 0
                    else end
                )
            stage_end = max(stage_end, source.bound)
            if stage_end == end:
                break
        end = stage_end
        if end == previous:
            break
    return end


def extend_note_chain_stage_windows(head: Any, start: float, end: float) -> None:
    """Keep the stages of each note pair updating while the slide manager uses them."""
    if start >= end:
        return
    ref = +head.ref()
    while ref.index > 0:
        current = ref.get()
        segment_start = max(start, current.target_time)
        next_ref = +current.next_ref
        if next_ref.index <= 0:
            if segment_start < end:
                current.extend_stage_windows(segment_start - 1.0, end + 1.0)
            return
        following = next_ref.get()
        segment_end = min(end, following.target_time)
        if segment_start < segment_end:
            current.extend_stage_windows(segment_start - 1.0, segment_end + 1.0)
            following.extend_stage_windows(segment_start - 1.0, segment_end + 1.0)
        if following.target_time >= end:
            return
        ref.index = next_ref.index


def _append_visibility_source(
    note: Any, sources: VarArray[VisibilitySource, Dim[4]], offsets: Interval, clamp_after_hit: bool
) -> None:
    sources.append(
        VisibilitySource(
            note.timescale_group.index,
            note.target_time,
            note.target_position,
            group_preempt_time(note.timescale_group),
            offsets.start,
            offsets.end,
            clamp_after_hit,
        )
    )


def append_note_visibility_sources(note: Any, sources: VarArray[VisibilitySource, Dim[4]]) -> None:
    offsets = note_offset_bounds(note)
    if note.is_attached:
        # Give both sources the full offset range: after the head's hit time,
        # progress and y offset can use different interpolation fractions.
        _append_visibility_source(note.attach_head_ref.get(), sources, offsets, True)
        _append_visibility_source(note.attach_tail_ref.get(), sources, offsets, False)
    else:
        _append_visibility_source(note, sources, offsets, False)


def note_spawn_times(note: Any, latest: float) -> tuple[float, float]:
    sources = +VarArray[VisibilitySource, Dim[4]]
    append_note_visibility_sources(note, sources)
    bounds = conservative_progress_bounds()
    # Keep the original eligibility window. Reversing connectors can have one
    # endpoint on each side of the screen long before either becomes eligible.
    low, high = bounds.start, bounds.end
    eligible, approach = inf, -inf
    until = inf
    # Keep one call site for the inlined visibility search.
    for i in range(2):
        first = first_visible(sources, low, high, MIN_START_TIME, min(latest, until))
        if i == 0:
            eligible = first
            if first >= latest:
                break
            start, until = camera_approach_window(first)
            if first >= until or start <= low:
                break
            # Search from the beginning to catch jumps past the entire screen.
            # Before eligibility the endpoint can only be below both lower
            # bounds or beyond the upper bound, regardless of the earlier tilt.
            low, high = start, inf
        else:
            approach = min(first, until - SPAWN_PADDING)
    return eligible, approach


def connector_approach_start(head: Any, tail: Any) -> float:
    # Before either end reaches the approach, the entire span is out of range.
    return max(
        min(head.spawn_eligibility_time, tail.spawn_eligibility_time),
        min(head.approach_time, tail.approach_time),
    )
