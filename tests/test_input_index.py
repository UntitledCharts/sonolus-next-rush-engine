"""Input indexing preserves stable ties, overlap priority, and allocation rounds."""

import gzip
import random
import struct
import unittest
from types import ModuleType, SimpleNamespace
from typing import Any, cast
from unittest.mock import patch

from sonolus.backend.blocks import PlayBlock
from sonolus.backend.interpret import Interpreter
from sonolus.backend.node import FunctionNode
from sonolus.backend.ops import Op
from sonolus.build.engine import package_engine, unpackage_data
from sonolus.script.archetype import EntityRef, PlayArchetype, entity_memory, imported, shared_memory
from sonolus.script.array import Dim
from sonolus.script.containers import VarArray
from sonolus.script.debug import simulation_context
from sonolus.script.engine import EngineData, PlayMode
from sonolus.script.globals import level_memory
from sonolus.script.interval import Interval
from sonolus.script.quad import Quad, Rect
from sonolus.script.record import Record
from sonolus.script.runtime import Touch
from sonolus.script.values import alloc
from sonolus.script.vec import Vec2

from sekai.lib.layout import DynamicLayout, Hitbox, HitboxTarget, segment_closeness_score
from sekai.lib.note import NoteKind, get_note_window, is_head
from sekai.play import input_manager as manager
from sekai.play.input_index import TapPriorityQuery, sort_input_notes


class Ref:
    def __init__(self, index, registry):
        self.index = index
        self.registry = registry

    def get(self):
        return self.registry[self.index]


class ActiveRefs(list):
    def get_unchecked(self, index):
        return self[index]


def make_notes(specs):
    registry = {}
    for i, spec in enumerate(specs, 1):
        x, width = spec["x"], spec["width"]
        registry[i] = SimpleNamespace(
            beat=spec["beat"],
            target_time=spec["target_time"],
            is_trace_flick=spec["trace"],
            captured_touch_id=spec["captured"],
            captured_touch_time=0,
            kind=spec["kind"],
            unadjusted_input_interval=Interval(*spec["interval"]),
            hitbox=Hitbox(
                target=HitboxTarget(Vec2(x - width, 0), Vec2(x + width, 0)),
                bounds=Rect(x - width, x + width, 1, -1).as_quad(),
            ),
        )
    return ActiveRefs(Ref(i, registry) for i in registry), registry


def reference_allocate(active, touches):
    active.sort(key=lambda ref: ref.get().target_time)
    rows = []
    for touch in touches[: manager.INPUT_SLOTS]:
        candidates = []
        if touch.started:
            for j, ref in enumerate(active):
                target = ref.get()
                if (
                    target.captured_touch_id
                    or not target.unadjusted_input_interval.start
                    < touch.start_time
                    < target.unadjusted_input_interval.end
                    or not target.hitbox.bounds.contains_point(touch.position)
                ):
                    continue
                candidates.append(j)
        rows.append(candidates)
    records = [
        (touches[i].id, touches[i].time)
        for i, row in enumerate(rows)
        if any(not is_head(active[index].get().kind) for index in row)
    ]
    # Resolve isolated pairs from the full candidate sets before the distance pass.
    eligible = [set(row) for row in rows]
    for i, left in enumerate(eligible):
        for j in range(i + 1, len(rows)):
            right = eligible[j]
            pair = left | right
            if len(pair) != 2 or not left & right or touches[i].id == touches[j].id:
                continue
            if any(row & pair for k, row in enumerate(eligible) if k not in (i, j)):
                continue
            if any(active[n].get().kind not in (NoteKind.NORM_TAP, NoteKind.CRIT_TAP) for n in pair):
                continue
            a, b = sorted(pair)
            if left == right:
                target = active[a].get().hitbox.target
                axis = (target.r - target.l).normalize_or_zero()
                center = (target.r + target.l) / 2
                if abs((touches[i].position - center).dot(axis)) < abs((touches[j].position - center).dot(axis)):
                    a, b = b, a
            elif a not in left or b not in right:
                a, b = b, a
            rows[i], rows[j] = [a], [b]
    for i in reversed(range(len(rows))):
        for j in reversed(range(i)):
            for index in list(reversed(rows[i])):
                if index not in rows[j]:
                    continue
                target = active[index].get()
                segment = target.hitbox.target
                axis = (segment.r - segment.l).normalize_or_zero()
                center = (segment.r + segment.l) / 2
                d_i = ((touches[i].position - center).dot(axis)) ** 2
                d_j = ((touches[j].position - center).dot(axis)) ** 2
                rows[i if d_j <= d_i else j].remove(index)
    for i, row in enumerate(rows):
        touch = touches[i]
        rows[i] = [
            index
            for index in row
            if not active[index].get().is_trace_flick
            or not any(
                not other.get().is_trace_flick
                and not other.get().captured_touch_id
                and other.get().beat == active[index].get().beat
                and other.get().unadjusted_input_interval.start
                < touch.start_time
                < other.get().unadjusted_input_interval.end
                and other.get().hitbox.bounds.contains_point(touch.position)
                for other in active
            )
        ]
    empty = []
    for i, candidates in enumerate(rows):
        touch = touches[i]
        while len(candidates) > 1:
            first, last = [active[index].get() for index in (candidates[0], candidates[-1])]
            if first.target_time == last.target_time:
                scores = []
                for target in (first, last):
                    segment = target.hitbox.target
                    axis = (segment.r - segment.l).normalize_or_zero()
                    scores.append(-(((touch.position - (segment.r + segment.l) / 2).dot(axis)) ** 2))
                discard_first = scores[0] <= scores[1]
            else:
                last_high = touch.start_time - last.target_time in get_note_window(last.kind, False).great
                first_high = touch.start_time - first.target_time in get_note_window(first.kind, False).great
                discard_first = last_high and not first_high
            candidates.pop(0 if discard_first else -1)
        if not candidates:
            continue
        target = active[candidates[0]].get()
        empty.append(touch.id)
        target.captured_touch_id = touch.id
        target.captured_touch_time = touch.start_time
    return empty, records


class InputIndexTests(unittest.TestCase):
    def test_overlapping_taps_split_by_candidates_before_distance_pruning(self):
        with simulation_context():
            for widths, starts, positions, second_time, second_kind, expected in (
                ((1, 1), (1, 1.012), (0, 0), 1.03, NoteKind.NORM_TAP, (1, 2)),
                ((1, 1), (1, 1.012), (0.1, 0), 1.03, NoteKind.CRIT_TAP, (1, 2)),
                ((1, 1), (1, 1.012), (0, 0.1), 1.03, NoteKind.CRIT_TAP, (2, 1)),
                ((1, 1), (1, 1), (0, 0), 1.03, NoteKind.NORM_TAP, (1, 2)),
                ((1, 1), (1, 1.012), (0, 0), 1.11, NoteKind.NORM_TAP, (1, 2)),
                ((1, 0.5), (1, 1.012), (0.75, 0), 1.03, NoteKind.NORM_TAP, (1, 2)),
                ((1, 0.5), (1, 1.012), (0, 0.75), 1.03, NoteKind.NORM_TAP, (2, 1)),
                ((0.5, 1), (1, 1.012), (0, 0.75), 1.03, NoteKind.NORM_TAP, (1, 2)),
                ((0.5, 1), (1, 1.012), (0.75, 0), 1.03, NoteKind.NORM_TAP, (2, 1)),
                ((1, 1), (1,), (0,), 1.03, NoteKind.NORM_TAP, (1, 0)),
                ((1, 1), (1, 1.012), (0, 2), 1.03, NoteKind.NORM_TAP, (1, 0)),
                ((1, 1), (1, 1.012), (0, 0), 1.15, NoteKind.NORM_TAP, (1, 0)),
                ((1, 1), (1, 1.012), (0, 0), 1.03, NoteKind.NORM_HEAD_TAP, (1, 0)),
                ((1, 1), (1, 1.012), (0, 0), 1.03, NoteKind.NORM_TRACE_FLICK, (1, 0)),
            ):
                specs = [
                    {
                        "beat": i,
                        "target_time": t,
                        "trace": kind == NoteKind.NORM_TRACE_FLICK,
                        "captured": 0,
                        "x": 0,
                        "width": widths[i],
                        "kind": kind,
                        "interval": (t - 0.125, t + 0.125),
                    }
                    for i, (t, kind) in enumerate(((1, NoteKind.NORM_TAP), (second_time, second_kind)))
                ]
                active, registry = make_notes(specs)
                touches = [
                    SimpleNamespace(id=i + 1, started=True, time=1.015, start_time=t, position=Vec2(positions[i], 0))
                    for i, t in enumerate(starts)
                ]
                with (
                    patch.object(
                        manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(active_tap_input_notes=active))
                    ),
                    patch.object(manager, "processed_touches", return_value=touches),
                    patch.object(manager, "disallow_empty") as consumed,
                    patch.object(manager, "record_note_input"),
                ):
                    manager.preassign_taps()
                assert tuple(n.captured_touch_id for n in registry.values()) == expected
                assert consumed.call_count == sum(bool(i) for i in expected)
                for n in registry.values():
                    if n.captured_touch_id:
                        assert n.captured_touch_time == starts[n.captured_touch_id - 1]

    def test_sort_preserves_ties_for_sorted_reverse_and_shuffled_windows(self):
        rng = random.Random(1304)
        with simulation_context():
            for count in (0, 1, 15, 16, 32, 64, 256):
                for shape in range(3):
                    values = [float(i // 3) for i in range(count)]
                    if shape == 1:
                        values.reverse()
                    if shape == 2:
                        rng.shuffle(values)
                    registry = {i: SimpleNamespace(target_time=t) for i, t in enumerate(values, 1)}
                    active = ActiveRefs(Ref(i, registry) for i in registry)
                    expected = sorted(registry, key=lambda i: registry[i].target_time)
                    sort_input_notes(active)
                    assert [ref.index for ref in active] == expected

    def test_priority_index_matches_scans_and_is_refreshed_after_capture(self):
        with simulation_context():
            specs = [
                {
                    "beat": i % 5 - 2,
                    "target_time": 1,
                    "trace": i % 3 == 0,
                    "captured": int(i % 7 == 0),
                    "x": i % 3 - 1,
                    "width": 0.75,
                    "kind": NoteKind.NORM_TAP,
                    "interval": (0.5, 1.5),
                }
                for i in range(64)
            ]
            active, registry = make_notes(specs)
            touch = SimpleNamespace(time=1, start_time=1, position=Vec2(0, 0))
            with patch.object(
                manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(active_tap_input_notes=active))
            ):
                for round_index in range(2):
                    query = TapPriorityQuery.new()
                    for beat in (-3, -2, -1, 0, 1, 2, 3, 0, -1):
                        assert query.contains(
                            active, touch, beat, manager.has_priority_tap
                        ) == manager.has_priority_tap(cast(Touch, touch), beat)
                    if round_index == 0:
                        for target in registry.values():
                            target.captured_touch_id = 99

    def test_priority_cache_matches_scans_before_and_after_many_queries(self):
        with simulation_context():
            specs = [
                {
                    "beat": (i * 31) % 97 - 48,
                    "target_time": 1,
                    "trace": i < 24,
                    "captured": 0,
                    "x": 0,
                    "width": 1,
                    "kind": NoteKind.NORM_TAP,
                    "interval": (0, 2),
                }
                for i in range(96)
            ]
            active, _ = make_notes(specs)
            touch = SimpleNamespace(time=1, start_time=1, position=Vec2(0, 0))
            with patch.object(
                manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(active_tap_input_notes=active))
            ):
                query = TapPriorityQuery.new()
                for beat in range(-60, 60):
                    assert query.contains(active, touch, beat, manager.has_priority_tap) == manager.has_priority_tap(
                        cast(Touch, touch), beat
                    )

    def test_full_allocator_matches_source_candidate_ownership(self):
        rng = random.Random(277)
        with simulation_context():
            for case in range(32):
                specs = []
                for _ in range(rng.choice((8, 16, 32, 64))):
                    trace = rng.random() < 0.65
                    specs.append(
                        {
                            "beat": rng.choice((-2, -0.5, 0, 1, 2)),
                            "target_time": rng.choice((0.98, 1, 1.02)),
                            "trace": trace,
                            "captured": 99 if rng.random() < 0.1 else 0,
                            "x": rng.choice((-1, 0, 1)),
                            "width": rng.choice((0.5, 1.5)),
                            "kind": NoteKind.NORM_TRACE_FLICK if trace else NoteKind.NORM_TAP,
                            "interval": rng.choice(((0.5, 1.5), (0, 0.99), (1, 1.2))),
                        }
                    )
                touches = [
                    SimpleNamespace(
                        id=i + 1,
                        started=rng.random() < 0.9,
                        time=1,
                        start_time=rng.choice((0.9, 1)),
                        position=Vec2(rng.choice((-1, 0, 1)), 0),
                    )
                    for i in range(rng.randrange(1, 7))
                ]
                expected, expected_registry = make_notes(specs)
                actual, actual_registry = make_notes(specs)
                expected_events = reference_allocate(expected, touches)
                empty, releases = [], []
                with (
                    patch.object(
                        manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(active_tap_input_notes=actual))
                    ),
                    patch.object(manager, "processed_touches", return_value=touches),
                    patch.object(manager, "time", return_value=1),
                    patch.object(manager, "DynamicLayout", SimpleNamespace(w_scale=1)),
                    patch.object(manager, "disallow_empty", side_effect=lambda t, events=empty: events.append(t.id)),
                    patch.object(
                        manager,
                        "record_note_input",
                        side_effect=lambda t, events=releases: events.append((t.id, t.time)),
                    ),
                ):
                    manager.preassign_taps()
                assert (empty, releases) == expected_events, case
                if any(touch.started for touch in touches[: manager.INPUT_SLOTS]):
                    assert [ref.index for ref in actual] == [ref.index for ref in expected], case
                assert [(n.captured_touch_id, n.captured_touch_time) for n in actual_registry.values()] == [
                    (n.captured_touch_id, n.captured_touch_time) for n in expected_registry.values()
                ], case

    def test_ownership_matches_source_with_partial_inputs_ties_and_preclaimed_notes(self):
        rng = random.Random(777)
        with simulation_context():
            for case in range(80):
                specs = [
                    {
                        "beat": i,
                        "target_time": rng.choice((0.98, 1, 1.02)),
                        "trace": False,
                        "captured": 99 if rng.random() < 0.1 else 0,
                        "x": rng.choice((-1, 0, 1)),
                        "width": rng.choice((0.5, 1.5)),
                        "kind": rng.choice((NoteKind.NORM_TAP, NoteKind.NORM_HEAD_TAP)),
                        "interval": rng.choice(((0.5, 1.5), (0, 0.99), (1, 1.2))),
                    }
                    for i in range(rng.choice((32, 64, 128, 256)))
                ]
                touches = [
                    SimpleNamespace(
                        id=i + 1,
                        started=rng.random() < 0.9,
                        ended=False,
                        time=rng.choice((0.99, 1)),
                        start_time=0.9,
                        position=Vec2(rng.choice((-1, 0, 1)), 0),
                    )
                    for i in range(rng.randrange(4, 19))
                ]
                expected, expected_registry = make_notes(specs)
                actual, actual_registry = make_notes(specs)
                expected_events = reference_allocate(expected, touches)
                empty, releases = [], []
                with (
                    patch.object(
                        manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(active_tap_input_notes=actual))
                    ),
                    patch.object(manager, "processed_touches", return_value=touches),
                    patch.object(manager, "time", return_value=1),
                    patch.object(manager, "DynamicLayout", SimpleNamespace(w_scale=1)),
                    patch.object(manager, "disallow_empty", side_effect=lambda t, events=empty: events.append(t.id)),
                    patch.object(
                        manager,
                        "record_note_input",
                        side_effect=lambda t, events=releases: events.append((t.id, t.time)),
                    ),
                ):
                    manager.preassign_taps()
                assert (empty, releases) == expected_events, case
                assert [(n.captured_touch_id, n.captured_touch_time) for n in actual_registry.values()] == [
                    (n.captured_touch_id, n.captured_touch_time) for n in expected_registry.values()
                ], case

    def test_shortlisted_releases_match_rounds_with_lockouts(self):
        rng = random.Random(778)
        with simulation_context():
            for case in range(60):
                specs = [
                    {
                        "beat": i,
                        "target_time": rng.choice((0.98, 1, 1.02)),
                        "trace": False,
                        "captured": 99 if rng.random() < 0.1 else 0,
                        "x": rng.choice((-1, 0, 1)),
                        "width": rng.choice((0.5, 1.5)),
                        "kind": NoteKind.NORM_RELEASE,
                        "interval": rng.choice(((0, 2), (0, 0.99), (1, 1.2))),
                    }
                    for i in range(rng.choice((32, 64, 128)))
                ]
                active, registry = make_notes(specs)
                touches = [
                    SimpleNamespace(
                        id=i + 1,
                        started=False,
                        ended=rng.random() < 0.85,
                        time=1,
                        start_time=0.9,
                        position=Vec2(rng.choice((-1, 0, 1)), 0),
                    )
                    for i in range(rng.randrange(4, 19))
                ]
                lockouts = {t.id: rng.choice((0, 0.99, 1.01, 2)) for t in touches}
                for i, target in registry.items():
                    bounds = Rect(-0.5, 0.5, 1, -1).as_quad()
                    target.active_head_ref = SimpleNamespace(
                        index=i % 3,
                        get=lambda bounds=bounds: SimpleNamespace(
                            active_connector_info=SimpleNamespace(input_bounds=bounds)
                        ),
                    )
                ordered = sorted(registry, key=lambda i: registry[i].target_time)
                rows = {}
                for ti, touch in enumerate(touches[: manager.INPUT_SLOTS]):
                    if not touch.ended:
                        continue
                    row = {}
                    for ni in ordered:
                        target = registry[ni]
                        if (
                            target.captured_touch_id
                            or not target.unadjusted_input_interval.start
                            < touch.time
                            < target.unadjusted_input_interval.end
                        ):
                            continue
                        if not target.hitbox.bounds.contains_point(touch.position):
                            continue
                        if lockouts[touch.id] > target.target_time:
                            continue
                        row[ni] = (
                            segment_closeness_score(touch.position, target.hitbox.target)
                            + (1 - target.target_time) / manager.INPUT_SCORE_TIME_SCALE
                        )
                    rows[ti] = row
                assigned = {}
                captured = set()
                expected_empty = []
                for _ in range(manager.INPUT_SLOTS):
                    proposals = {}
                    for ti, row in rows.items():
                        if ti in assigned:
                            continue
                        available = [ni for ni in row if ni not in captured]
                        if not available:
                            continue
                        ni = max(available, key=lambda n: (row[n], -ordered.index(n)))
                        if ni not in proposals or (row[ni], -ti) > proposals[ni][0]:
                            proposals[ni] = ((row[ni], -ti), ti)
                    if not proposals:
                        break
                    winners = sorted((ti, ni) for ni, (_, ti) in proposals.items())
                    for ti, ni in winners:
                        assigned[ti] = ni
                        captured.add(ni)
                        expected_empty.append(touches[ti].id)
                empty = []
                with (
                    patch.object(
                        manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(active_release_input_notes=active))
                    ),
                    patch.object(manager, "processed_touches", return_value=touches),
                    patch.object(manager, "time", return_value=1),
                    patch.object(manager, "DynamicLayout", SimpleNamespace(w_scale=1)),
                    patch.object(
                        manager,
                        "is_allowed_release",
                        side_effect=lambda t, target, locks=lockouts: locks[t.id] <= target.target_time,
                    ),
                    patch.object(manager, "disallow_empty", side_effect=lambda t, events=empty: events.append(t.id)),
                ):
                    manager.preassign_releases()
                assert empty == expected_empty, case
                for ti, ni in assigned.items():
                    assert registry[ni].captured_touch_id == touches[ti].id, case
                    assert registry[ni].captured_touch_time == touches[ti].time, case


class IdleInputTests(unittest.TestCase):
    def test_empty_windows_and_ineligible_touches_skip_sorting_and_assignment(self):
        for assign, flag, active_name in (
            (manager.preassign_taps, "started", "active_tap_input_notes"),
            (manager.preassign_releases, "ended", "active_release_input_notes"),
        ):
            for count, touch_count, eligible_index in ((0, 2, 0), (32, 0, -1), (256, 16, -1), (32, 17, 16)):
                active = [None] * count
                touches = [SimpleNamespace(**{flag: i == eligible_index}) for i in range(touch_count)]
                with (
                    patch.object(manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(**{active_name: active}))),
                    patch.object(manager, "processed_touches", return_value=touches),
                    patch.object(manager, "sort_input_notes") as sort,
                    patch.object(manager, "disallow_empty") as disallow,
                ):
                    assign()
                    sort.assert_not_called()
                    disallow.assert_not_called()

    def test_later_eligible_input_preserves_stable_ties_after_idle_callbacks(self):
        with simulation_context():
            for assign, flag, active_name in (
                (manager.preassign_taps, "started", "active_tap_input_notes"),
                (manager.preassign_releases, "ended", "active_release_input_notes"),
            ):
                specs = [
                    {
                        "beat": i,
                        "target_time": 1 if i % 3 else 1.01,
                        "trace": False,
                        "captured": 0,
                        "x": 0,
                        "width": 1,
                        "kind": NoteKind.NORM_TAP,
                        "interval": (0, 2),
                    }
                    for i in range(32)
                ]
                active, registry = make_notes(specs)
                for target in registry.values():
                    target.active_head_ref = SimpleNamespace(index=0)
                touch = SimpleNamespace(id=1, started=False, ended=False, time=1, start_time=0.9, position=Vec2(0, 0))
                with (
                    patch.object(manager, "note", SimpleNamespace(NoteMemory=SimpleNamespace(**{active_name: active}))),
                    patch.object(manager, "processed_touches", return_value=[touch]),
                    patch.object(manager, "time", return_value=1),
                    patch.object(manager, "DynamicLayout", SimpleNamespace(w_scale=1)),
                    patch.object(manager, "disallow_empty"),
                    patch.object(manager, "record_note_input"),
                    patch.object(manager, "is_allowed_release", return_value=True),
                ):
                    for _ in range(3):
                        assign()
                    setattr(touch, flag, True)
                    assign()
                assert registry[32 if assign is manager.preassign_taps else 2].captured_touch_id == 1
                assert sum(target.captured_touch_id != 0 for target in registry.values()) == 1
                assert [ref.index for ref in active] == sorted(registry, key=lambda i: registry[i].target_time)


class FixtureConnectorInfo(Record):
    input_bounds: Quad


class FixtureHead(PlayArchetype):
    active_connector_info: FixtureConnectorInfo = shared_memory()


class FixtureNote(PlayArchetype):
    target_time: float = shared_memory()
    beat: float = shared_memory()
    is_trace_flick: bool = shared_memory()
    captured_touch_id: int = shared_memory()
    captured_touch_time: float = shared_memory()
    kind: NoteKind = shared_memory()
    unadjusted_input_interval: Interval = shared_memory()
    hitbox: Hitbox = shared_memory()
    active_head_ref: EntityRef[FixtureHead] = shared_memory()


@level_memory
class FixtureNotes:
    active_tap_input_notes: VarArray[EntityRef[FixtureNote], Dim[256]]
    active_release_input_notes: VarArray[EntityRef[FixtureNote], Dim[256]]


def fixture_time():
    return 1.0


def run_fixture(probe, assign):
    manager.InputState.processed_touches.clear()
    manager.InputState.disallowed_empty_touches.clear()
    manager.InputState.recent_note_input_times.clear()
    FixtureNotes.active_tap_input_notes.clear()
    FixtureNotes.active_release_input_notes.clear()
    DynamicLayout.w_scale = 1
    for i in range(probe.touch_count):
        touch = alloc(Touch)
        touch.id = i + 1
        touch.started = probe.touch_events == 0 or (probe.touch_events == 3 and i == 16)
        touch.ended = probe.touch_events == 2 or (probe.touch_events == 4 and i == 16)
        touch.time = 1.015 if probe.shape == 5 else 1
        touch.start_time = 1.0 + i * 0.012 if probe.shape == 5 else 0.9
        touch.position = Vec2(0, 0)
        manager.InputState.processed_touches.append(touch)
    for i in range(probe.note_count):
        target = FixtureNote.at(i + 1)
        target.beat = 1 if probe.same_beat else (i * 31) % probe.note_count if probe.beat_order else i
        target.target_time = 1 if probe.shape >= 2 else 1 + (probe.note_count - i if probe.shape == 1 else i) / 512
        if probe.shape == 5:
            target.target_time = 1 + i * 0.03
        target.is_trace_flick = i < probe.trace_count
        target.kind = NoteKind.NORM_TRACE_FLICK if target.is_trace_flick else NoteKind.NORM_TAP
        target.captured_touch_id = 0
        target.captured_touch_time = 0
        target.unadjusted_input_interval = Interval(0, 2)
        y = 0.0
        if probe.shape == 3:
            y = (probe.note_count - i) / probe.note_count
        elif probe.shape == 4:
            y = ((i * 31) % probe.note_count) / probe.note_count
        target.hitbox = Hitbox(HitboxTarget(Vec2(-1, y), Vec2(1, y)), Rect(-1, 1, 1, -1).as_quad())
        target.active_head_ref.index = 0
        FixtureNotes.active_tap_input_notes.append(target.ref())
        FixtureNotes.active_release_input_notes.append(target.ref())
    assign()
    probe.captured = 0
    probe.snapshot = 0
    for i in range(probe.note_count):
        target = FixtureNote.at(i + 1)
        probe.captured += target.captured_touch_id != 0
        probe.snapshot += (i + 1) * target.captured_touch_id


class CompiledInputProbe(PlayArchetype):
    note_count: int = imported()
    trace_count: int = imported()
    touch_count: int = imported()
    shape: int = imported()
    same_beat: bool = imported()
    touch_events: int = imported()
    beat_order: bool = imported()
    captured: int = entity_memory()
    snapshot: float = entity_memory()

    def update_sequential(self):
        run_fixture(self, manager.preassign_taps)


class CompiledReleaseProbe(CompiledInputProbe):
    def update_sequential(self):
        run_fixture(self, manager.preassign_releases)


class CompiledInputIndexTests(unittest.TestCase):
    def test_compiled_sort_priority_and_allocation_rounds(self):
        fixture_module = ModuleType("fixture_notes")
        fixture_module.__dict__["NoteMemory"] = FixtureNotes
        with (
            patch.object(manager, "note", fixture_module),
            patch.object(manager, "time", fixture_time),
        ):
            packaged = package_engine(
                EngineData(
                    play=PlayMode(archetypes=[FixtureHead, FixtureNote, CompiledInputProbe, CompiledReleaseProbe])
                )
            )
        payload = cast(dict[str, Any], unpackage_data(packaged.play_data))
        nodes = []
        for node in payload["nodes"]:
            nodes.append(
                node["value"]
                if "value" in node
                else FunctionNode(Op(node["func"]), tuple(nodes[i] for i in node["args"]))
            )
        rom = gzip.decompress(packaged.rom)
        for probe_index, count, shape, traces, touches, events, same_beat, expected_count, expected in (
            # Two onsets 12 ms apart, delivered together for taps 30 ms apart.
            (2, 2, 5, 0, 2, 0, False, 2, 5),
            (2, 32, 0, 0, 2, 0, False, 2, 5),
            (2, 256, 2, 0, 4, 0, False, 4, 30),
            (2, 256, 2, 0, 16, 0, False, 16, 1496),
            (2, 64, 1, 0, 8, 0, False, 8, 2136),
            (2, 64, 3, 0, 8, 0, False, 8, 2136),
            (2, 32, 1, 32, 2, 0, False, 2, 94),
            (2, 32, 2, 32, 2, 0, False, 2, 5),
            (2, 32, 2, 31, 2, 0, True, 2, 34),
            (2, 32, 2, 32, 16, 0, False, 16, 1496),
            (2, 32, 2, 32, 17, 0, False, 16, 1496),
            (2, 256, 1, 256, 16, 1, False, 0, 0),
            (2, 32, 1, 0, 17, 3, False, 0, 0),
            (2, 0, 0, 0, 2, 0, False, 0, 0),
            (3, 32, 1, 0, 2, 2, False, 2, 94),
            (3, 32, 2, 0, 2, 2, False, 2, 5),
            (3, 32, 2, 0, 17, 2, False, 16, 1496),
            (3, 256, 1, 0, 16, 1, False, 0, 0),
            (3, 32, 1, 0, 17, 4, False, 0, 0),
            (3, 0, 0, 0, 2, 2, False, 0, 0),
            (2, 128, 2, 64, 2, 0, False, 2, 5),
            (2, 128, 2, 127, 2, 0, True, 2, 130),
        ):
            if probe_index == 2 and shape != 5:
                with simulation_context():
                    specs = [
                        {
                            "beat": 1 if same_beat else (i * 31) % count if count == 128 else i,
                            "target_time": 1 if shape >= 2 else 1 + (count - i if shape == 1 else i) / 512,
                            "trace": i < traces,
                            "captured": 0,
                            "x": 0,
                            "width": 1,
                            "kind": NoteKind.NORM_TRACE_FLICK if i < traces else NoteKind.NORM_TAP,
                            "interval": (0, 2),
                        }
                        for i in range(count)
                    ]
                    active, registry = make_notes(specs)
                    inputs = [
                        SimpleNamespace(
                            id=i + 1,
                            started=events == 0 or (events == 3 and i == 16),
                            time=1,
                            start_time=0.9,
                            position=Vec2(0, 0),
                        )
                        for i in range(touches)
                    ]
                    reference_allocate(active, inputs)
                    expected = sum(index * n.captured_touch_id for index, n in registry.items())
                    expected_count = sum(n.captured_touch_id != 0 for n in registry.values())
            archetype = payload["archetypes"][probe_index]
            runner = Interpreter()
            runner.blocks = {block: [0.0] * 32768 for block in PlayBlock}
            runner.blocks[PlayBlock.EngineRom] = list(struct.unpack(f"<{len(rom) // 4}f", rom))
            values = {
                "note_count": count,
                "trace_count": traces,
                "touch_count": touches,
                "shape": shape,
                "same_beat": same_beat,
                "touch_events": events,
                "beat_order": count == 128,
            }
            for field in archetype["imports"]:
                runner.set(PlayBlock.EntityData, field["index"], values[field["name"]])
            runner.run(nodes[archetype["updateSequential"]["index"]])
            assert (
                runner.get(PlayBlock.EntityMemory, CompiledInputProbe._memory_fields_["captured"].offset)
                == expected_count
            )
            assert runner.get(PlayBlock.EntityMemory, CompiledInputProbe._memory_fields_["snapshot"].offset) == expected


if __name__ == "__main__":
    unittest.main()
