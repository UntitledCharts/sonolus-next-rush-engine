"""Contact lifetime, empty-lane effects and slide point judgment."""

import unittest
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock, patch

from sonolus.script.archetype import EntityRef
from sonolus.script.array import Dim
from sonolus.script.containers import VarArray
from sonolus.script.debug import simulation_context
from sonolus.script.interval import Interval
from sonolus.script.quad import Rect
from sonolus.script.runtime import Touch
from sonolus.script.vec import Vec2

from sekai.lib.connector import ConnectorKind
from sekai.lib.note import NoteKind, get_note_window
from sekai.play import input_manager as manager
from sekai.play import note
from sekai.play.connector import SlideManager
from sekai.play.note import BaseNote


class NoteStub(SimpleNamespace):
    handle_flick_input = BaseNote.handle_flick_input
    handle_tap_input = BaseNote.handle_tap_input
    handle_release_input = BaseNote.handle_release_input
    uses_frame_miss = BaseNote.uses_frame_miss
    handle_trace_input = BaseNote.handle_trace_input
    handle_trace_flick_input = BaseNote.handle_trace_flick_input
    flick_touch_index = BaseNote.flick_touch_index
    register_flick_touch = BaseNote.register_flick_touch
    store_flick_motion = BaseNote.store_flick_motion
    finish_flick = BaseNote.finish_flick
    check_direction_matches = BaseNote.check_direction_matches
    is_friction_flick = BaseNote.is_friction_flick
    is_slide_end_flick = BaseNote.is_slide_end_flick
    is_trace_flick = BaseNote.is_trace_flick
    is_tail = BaseNote.is_tail
    is_connector_tick = BaseNote.is_connector_tick
    connector_tick_tail = BaseNote.connector_tick_tail
    update_connector_tick_parallel = BaseNote.update_connector_tick_parallel
    handle_tick_input = BaseNote.handle_tick_input
    should_do_delayed_trigger = BaseNote.should_do_delayed_trigger


def contact(finger=1, *, x=0, t=1.02, dy: float = 0, started=False, ended=False) -> Touch:
    touch = +Touch
    touch.id = finger
    touch.position = Vec2(x, 0)
    touch.time = t
    touch.start_time = t
    touch.delta = Vec2(0, dy)
    touch.started = started
    touch.ended = ended
    return touch


class PlayJudgmentTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(simulation_context())
        self.now = 1.02
        self.enterContext(patch.object(note, "time", side_effect=lambda: self.now))
        self.enterContext(patch.object(note, "offset_adjusted_time", side_effect=lambda: self.now))
        self.enterContext(patch.object(note, "delta_time", return_value=1 / 60))
        self.enterContext(patch.object(note, "DynamicLayout", SimpleNamespace(rotate=0)))
        self.enterContext(patch.object(note, "Layout", SimpleNamespace(flick_speed_threshold=1)))
        self.touches = self.enterContext(patch.object(manager, "processed_touches", return_value=[]))
        manager.InputState.frame = 10
        self.n: Any = NoteStub(
            kind=NoteKind.NORM_TRACE_FLICK,
            captured_touch_id=0,
            best_touch_time=note.DEFAULT_BEST_TOUCH_TIME,
            late_miss_pending=False,
            direction=note.FlickDirection.UP_OMNI,
            visual_stage_rotate=0,
            target_time=1,
            unadjusted_input_interval=Interval(0.90, 1.125),
            input_interval=Interval(0.90, 1.125),
            hitbox=SimpleNamespace(bounds=Rect(l=-1, r=1, b=-1, t=1).as_quad()),
            flick_touch_ids=VarArray[int, Dim[8]].new(),
            flick_touch_states=0,
            best_touch_matches_direction=False,
            complete=Mock(),
            complete_tick=Mock(),
            judge=Mock(),
            fail_late=Mock(),
            slide_end_input=False,
            is_scored=True,
            despawn=False,
            pending_despawn=False,
            pending_post_judge=False,
            trace_touched=False,
            is_attached=False,
            tick_pending=False,
            active_head_ref=+EntityRef[BaseNote],
            tick_head_ref=+EntityRef[BaseNote],
            tick_tail_ref=+EntityRef[BaseNote],
        )

    def test_tap_onset_in_window_delivered_after_frame_deadline(self):
        n = self.n
        for kind in (NoteKind.NORM_TAP, NoteKind.CRIT_TAP, NoteKind.NORM_HEAD_TAP, NoteKind.CRIT_HEAD_TAP):
            n.kind = kind
            n.captured_touch_id = 0
            n.late_miss_pending = False
            n.judge.reset_mock()
            self.check_late_press()

    def check_late_press(self):
        n = self.n
        n.input_interval = n.unadjusted_input_interval = Interval(0.875, 1.125)
        n.ref = lambda: SimpleNamespace(get=lambda: n)
        n.beat = 1
        n.hitbox.target = SimpleNamespace(l=Vec2(-1, 0), r=Vec2(1, 0))
        self.now = 1.15
        tap = contact(started=True, t=self.now)
        self.touches.return_value = [tap]
        for t in (0.875, 1.125, 1.15):
            tap.start_time = t
            assert not manager.tap_input_is_eligible(tap, n)
        tap.start_time = 1.12
        with (
            patch.object(note, "publish_note_progress"),
            patch.object(note, "input_offset", return_value=0),
            patch.object(note, "NoteMemory", SimpleNamespace(active_tap_input_notes=[])),
        ):
            BaseNote.update_sequential(n)
            assert n.late_miss_pending
            manager.preassign_taps()
            BaseNote.touch(n)
        n.judge.assert_called_once_with(1.12)

    def test_tail_release_uses_lift_timestamp_with_strict_limits(self):
        n = self.n
        n.ref = lambda: SimpleNamespace(get=lambda: n)
        n.beat = 1
        n.hitbox.target = SimpleNamespace(l=Vec2(-1, 0), r=Vec2(1, 0))
        self.now = 1.15
        with (
            patch.object(note, "publish_note_progress"),
            patch.object(note, "input_offset", return_value=0),
            patch.object(manager, "time", return_value=self.now),
            patch.object(manager, "DynamicLayout", SimpleNamespace(w_scale=1)),
        ):
            for kind in (NoteKind.NORM_TAIL_RELEASE, NoteKind.CRIT_TAIL_RELEASE):
                n.kind = kind
                window = get_note_window(kind, False)
                n.input_interval = n.unadjusted_input_interval = window.bad + n.target_time
                for t, ended, accepted in (
                    (1.14, True, True),
                    (1.14, False, False),
                    (n.input_interval.start, True, False),
                    (n.input_interval.end, True, False),
                    (self.now, True, False),
                ):
                    n.captured_touch_id = 0
                    n.late_miss_pending = False
                    n.judge.reset_mock()
                    self.touches.return_value = [contact(t=t, started=not ended, ended=ended)]
                    with patch.object(note, "NoteMemory", SimpleNamespace(active_release_input_notes=[])):
                        BaseNote.update_sequential(n)
                        assert n.late_miss_pending
                        manager.preassign_releases()
                        BaseNote.touch(n)
                    if accepted:
                        n.judge.assert_called_once_with(t)
                    else:
                        n.judge.assert_not_called()

    def test_tail_release_grades_are_asymmetric_with_no_bad_band(self):
        j = note.JudgmentType
        for kind in (NoteKind.NORM_TAIL_RELEASE, NoteKind.CRIT_TAIL_RELEASE):
            window = get_note_window(kind, False)
            for sign, perfect, great, good in ((-1, 3.5, 6.5, 7.5), (1, 4, 8, 8.5)):
                for frames, grade in (
                    (perfect, j.PERFECT),
                    (perfect + 0.01, j.GREAT),
                    (great, j.GREAT),
                    (great + 0.01, j.GOOD),
                    (good - 0.01, j.GOOD),
                    (good + 0.01, j.MISS),
                ):
                    assert window.judge(sign * frames / 60, 0) == grade

    def test_release_lockout_exempts_perfect_and_other_fingers(self):
        n = self.n
        n.kind = NoteKind.NORM_TAIL_RELEASE
        manager.InputState.recent_note_input_times[1] = 0.96
        assert manager.is_allowed_release(contact(t=1.06, ended=True), n)
        assert not manager.is_allowed_release(contact(t=1.08, ended=True), n)
        assert manager.is_allowed_release(contact(2, t=1.08, ended=True), n)
        assert manager.is_allowed_release(contact(t=1.13, ended=True), n)

    def test_rush_specific_press_and_release_types_keep_their_frame_cutoff(self):
        for kind in (NoteKind.NORM_TAIL_TAP, NoteKind.CRIT_TAIL_TAP, NoteKind.NORM_RELEASE, NoteKind.CRIT_HEAD_RELEASE):
            assert not note.uses_contact_timestamp(kind)

    def test_normal_and_critical_tap_grades(self):
        j = note.JudgmentType
        for kind, perfect, great in (
            (NoteKind.NORM_TAP, 2.5, 5),
            (NoteKind.CRIT_TAP, 3.3, 4.5),
            (NoteKind.NORM_HEAD_TAP, 2.5, 5),
            (NoteKind.CRIT_HEAD_TAP, 3.3, 4.5),
        ):
            window = get_note_window(kind, False)
            for sign in (-1, 1):
                for frames, expected in (
                    (0.5, j.JUST_PERFECT),
                    (perfect, j.PERFECT),
                    (perfect + 0.01, j.GREAT),
                    (great, j.GREAT),
                    (great + 0.01, j.GOOD),
                    (6.5, j.GOOD),
                    (6.51, j.BAD),
                    (7.51, j.MISS),
                ):
                    assert window.judge(sign * frames / 60, 0) == expected

    def test_regular_flick_needs_onset_then_motion_from_registered_finger(self):
        n = self.n
        n.kind = NoteKind.NORM_FLICK
        n.direction = note.FlickDirection.UP_LEFT
        n.captured_touch_id = 1
        self.touches.return_value = [contact(started=True, dy=0.1), contact(2, started=True)]
        with patch.object(
            note,
            "NoteMemory",
            SimpleNamespace(active_tap_input_notes=[SimpleNamespace(get=lambda: SimpleNamespace(captured_touch_id=2))]),
        ):
            n.handle_flick_input()
        assert list(n.flick_touch_ids) == [1]
        self.touches.return_value = [contact(2, dy=0.1), contact(dy=1 / 60)]
        n.handle_flick_input()
        n.judge.assert_not_called()
        self.touches.return_value = [contact(x=2, dy=-0.1)]
        n.handle_flick_input()
        n.judge.assert_called_once_with(1.02, wrong_way=True)

    def test_tail_flick_weak_contact_then_valid_held_swipe(self):
        n = self.n
        n.kind = NoteKind.CRIT_TAIL_FLICK
        weak = contact(dy=0.001)
        weak.speed = 10
        self.touches.return_value = [weak]
        n.handle_trace_flick_input()
        assert n.slide_end_input
        assert len(n.flick_touch_ids) == 0
        self.touches.return_value = [contact(x=2, dy=0.1)]
        n.handle_trace_flick_input()
        n.judge.assert_not_called()
        self.touches.return_value = [contact(dy=0.1, ended=True)]
        n.handle_trace_flick_input()
        n.judge.assert_called_once_with(1.02)

    def test_early_tail_flick_waits_for_break_in_contact(self):
        n = self.n
        n.kind = NoteKind.NORM_TAIL_FLICK
        self.touches.return_value = [contact(t=0.98, dy=0.1)]
        n.handle_trace_flick_input()
        with patch.object(note, "publish_note_progress"), patch.object(note, "input_offset", return_value=0):
            n.captured_touch_id = 1
            manager.InputState.frame = 11
            BaseNote.update_sequential(n)
            n.judge.assert_not_called()
            manager.InputState.frame = 12
            BaseNote.update_sequential(n)
        n.judge.assert_called_once_with(self.now)

    def test_plain_trace_latches_stationary_or_lifted_contact_until_target(self):
        n = self.n
        n.kind = NoteKind.NORM_TRACE
        self.now = 0.96
        self.touches.return_value = [contact(t=0.05, ended=True), contact(2, x=2)]
        n.handle_trace_input()
        assert n.trace_touched
        assert not manager.is_allowed_empty(self.touches.return_value[0])
        assert manager.is_allowed_empty(self.touches.return_value[1])
        assert manager.InputState.recent_note_input_times[1] == 0.05
        n.complete.assert_not_called()
        self.touches.return_value = []
        self.now = 1
        with patch.object(note, "publish_note_progress"):
            BaseNote.update_sequential(n)
        n.complete.assert_called_once_with()

    def test_plain_tail_uses_frame_offset_with_strict_endpoints(self):
        n = self.n
        self.touches.return_value = [contact(t=0.4)]
        for kind in (NoteKind.NORM_TAIL_TRACE, NoteKind.CRIT_TAIL_TRACE):
            n.kind = kind
            n.input_interval = get_note_window(kind, False).bad + 1
            self.now = 1 - 8 / 60
            n.handle_trace_input()
            assert not n.slide_end_input
            self.now = 0.88
            n.handle_trace_input()
            assert n.slide_end_input
            n.slide_end_input = False
            self.now = 1 + 6.5 / 60
            n.handle_trace_input()
            n.complete.assert_not_called()
            self.now = 1.10
            n.handle_trace_input()
            n.complete.assert_called_once_with()
            n.complete.reset_mock()

    def test_weak_trace_flick_does_not_capture_outside_swipe(self):
        n = self.n
        for kind in (NoteKind.NORM_TRACE_FLICK, NoteKind.CRIT_HEAD_TRACE_FLICK, NoteKind.NORM_TAIL_TRACE_FLICK):
            n.kind = kind
            self.touches.return_value = [contact(t=0.99, dy=0.001)]
            n.handle_trace_flick_input()
            assert n.last_flick_input_frame == 10
            assert not manager.is_allowed_empty(self.touches.return_value[0])
            assert n.slide_end_input == n.is_slide_end_flick
            self.touches.return_value = [contact(x=2, dy=0.1)]
            n.handle_trace_flick_input()
            assert len(n.flick_touch_ids) == 0
            n.judge.assert_not_called()

    def test_trace_flick_threshold_and_began(self):
        for fps in (30, 60, 120):
            dt = 1 / fps
            assert not note.has_flick_motion(contact(dy=2 * dt, started=True), dt)
            assert not note.has_flick_motion(contact(dy=dt), dt)
            assert note.has_flick_motion(contact(dy=1.01 * dt), dt)
        assert not note.has_flick_motion(contact(dy=0.001), 0)
        assert note.has_flick_motion(contact(dy=0.02), 0)

    def test_trace_flick_corrects_direction_after_strong_motion(self):
        n = self.n
        n.direction = note.FlickDirection.UP_LEFT
        self.touches.return_value = [contact(t=0.99, dy=-0.1)]
        n.handle_trace_flick_input()
        assert n.flick_touch_states == 1
        n.judge.assert_not_called()
        self.touches.return_value = [contact(x=2, dy=0.1)]
        n.handle_trace_flick_input()
        assert n.flick_touch_states == 2
        n.judge.assert_called_once_with(1.02)

    def test_weak_contacts_do_not_fill_the_eight_flick_slots(self):
        self.touches.return_value = [contact(i) for i in range(1, 9)] + [contact(9, dy=0.1)]
        self.n.handle_trace_flick_input()
        assert list(self.n.flick_touch_ids) == [9]
        self.n.judge.assert_called_once_with(1.02)

    def test_empty_input_start_change_stage_and_gap(self):
        register = manager.register_empty_input
        state = manager.InputState
        state.frame = 1
        self.touches.return_value = [contact(started=True)]
        manager.update_input_state()
        held = contact()
        assert not register(held, 4)
        assert register(contact(started=True), 0)
        state.frame += 1
        assert not register(held, 0)
        state.frame += 1
        assert register(held, 3)
        assert register(held, 3, 2)
        assert not register(held, 3, 2)
        state.frame += 2
        assert not register(held, 5, 2)
        assert register(contact(started=True), 3, 2)

    def test_empty_lane_persists_when_note_uses_recycled_slot(self):
        state = manager.InputState
        for lane, expected in ((4, False), (0, True)):
            self.touches.return_value = [contact(1, started=True), contact(2, started=True)]
            manager.update_input_state()
            assert manager.register_empty_input(self.touches.return_value[0], 4)
            assert manager.register_empty_input(self.touches.return_value[1], 7)

            state.frame += 1
            other = contact(2)
            self.touches.return_value = [other]
            manager.update_input_state()
            assert state.empty_slots[2] == 1
            assert not manager.register_empty_input(other, 7)

            state.frame += 1
            new = contact(3, started=True)
            self.touches.return_value = [new, other]
            manager.update_input_state()
            manager.disallow_empty(new)
            assert state.empty_slots[3] == 0
            assert not manager.register_empty_input(other, 7)

            state.frame += 1
            state.disallowed_empty_touches.clear()
            moved = contact(3)
            self.touches.return_value = [other, moved]
            manager.update_input_state()
            assert manager.register_empty_input(moved, lane) == expected
            assert not manager.register_empty_input(other, 7)

    def test_slots_preserve_held_contacts_at_capacity_and_across_reordering(self):
        state = manager.InputState
        self.touches.return_value = [contact(i, started=True) for i in range(1, 33)]
        manager.update_input_state()
        self.touches.return_value = [contact(33, started=True), *[contact(i) for i in range(32, 0, -1) if i != 31]]
        manager.update_input_state()
        assert state.empty_slots[33] == 30
        assert state.empty_slots[32] == 31
        assert state.empty_slots[1] == 0
        assert len(state.empty_slots) == 32

    def test_new_empty_press_always_plays_on_reused_slot(self):
        self.touches.return_value = [contact(17, started=True)]
        manager.update_input_state()
        assert manager.register_empty_input(self.touches.return_value[0], 5, 3)
        manager.InputState.frame += 1
        self.touches.return_value = [contact(92, started=True)]
        manager.update_input_state()
        assert manager.register_empty_input(self.touches.return_value[0], 5, 3)

    def test_switching_hold_fingers_consumes_the_new_contact(self):
        hold: Any = SimpleNamespace(
            active_head=SimpleNamespace(is_scored=True, active_connector_info=SimpleNamespace(head_judgment_frame=1))
        )
        new, old = contact(2, started=True), contact(1, ended=True)
        self.touches.return_value = [new, old]
        assert SlideManager.accept_hold_input(hold, ConnectorKind.ACTIVE_NORMAL, self.n.hitbox.bounds, 10)
        assert not manager.is_allowed_empty(new)
        assert not manager.is_allowed_empty(old)

    def test_pending_connector_tick_uses_current_parent_contact_only(self):
        n = self.n
        n.kind = NoteKind.NORM_TICK
        n.is_attached = True
        info = SimpleNamespace(hold_input_frame=9, is_active=True, connector_kind=ConnectorKind.ACTIVE_NORMAL)
        head = SimpleNamespace(active_connector_info=info)
        n.attach_head_ref = SimpleNamespace(
            get=lambda: SimpleNamespace(tick_head_ref=EntityRef[BaseNote](1), tick_tail_ref=+EntityRef[BaseNote])
        )
        with patch.object(BaseNote, "at", return_value=head):
            n.tick_pending = True
            n.update_connector_tick_parallel()
            n.complete_tick.assert_not_called()
            info.hold_input_frame = 10
            n.tick_pending = False
            n.update_connector_tick_parallel()
            n.complete_tick.assert_not_called()
            n.tick_pending = True
            n.update_connector_tick_parallel()
            n.complete_tick.assert_called_once_with()

    def test_independent_tick_does_not_inherit_release_grace(self):
        n = self.n
        n.kind = NoteKind.NORM_TICK
        n.tick_head_ref = EntityRef[BaseNote](1)
        info = SimpleNamespace(is_active=True, in_release_grace=True)
        with patch.object(BaseNote, "at", return_value=SimpleNamespace(active_connector_info=info)):
            assert not n.is_connector_tick
            assert not BaseNote.tick_trigger(n)
            info.in_release_grace = False
            assert BaseNote.tick_trigger(n)

    def test_connector_ticks_use_existing_tail_input_only_at_target(self):
        n = self.n
        n.active_head_ref = EntityRef[BaseNote](1)
        n.tick_tail_ref = EntityRef[BaseNote](2)
        end = SimpleNamespace(
            slide_end_input=True, slide_end_frame=0, is_scored=True, is_despawned=False, pending_despawn=False
        )
        with patch.object(note, "publish_note_progress"), patch.object(BaseNote, "at", return_value=end):
            for kind in (NoteKind.NORM_TICK, NoteKind.CRIT_TICK, NoteKind.HIDE_TICK):
                with self.subTest(kind=kind):
                    n.kind = kind
                    n.tick_pending = False
                    n.complete_tick.reset_mock()
                    self.now = 0.99
                    BaseNote.update_sequential(n)
                    n.update_connector_tick_parallel()
                    n.complete_tick.assert_not_called()
                    self.now = n.target_time
                    BaseNote.update_sequential(n)
                    n.complete_tick.assert_called_once_with()
                    assert not n.tick_pending

    def test_attached_ticks_see_tail_input_arriving_during_touch(self):
        n = self.n
        n.is_attached = True
        n.attach_head_ref = SimpleNamespace(
            get=lambda: SimpleNamespace(tick_head_ref=EntityRef[BaseNote](1), tick_tail_ref=EntityRef[BaseNote](2))
        )
        head = SimpleNamespace(active_connector_info=SimpleNamespace(hold_input_frame=0, is_active=False))
        end = SimpleNamespace(slide_end_frame=0, is_scored=True, is_despawned=False, pending_despawn=False)
        with (
            patch.object(note, "publish_note_progress"),
            patch.object(BaseNote, "at", side_effect=lambda i, **kw: head if i == 1 else end),
        ):
            for kind in (NoteKind.NORM_TICK, NoteKind.CRIT_TICK, NoteKind.HIDE_TICK):
                with self.subTest(kind=kind):
                    n.kind = kind
                    n.tick_pending = False
                    n.complete_tick.reset_mock()
                    end.slide_end_input = False
                    BaseNote.update_sequential(n)
                    assert n.tick_pending
                    end.slide_end_input = True
                    n.update_connector_tick_parallel()
                    n.complete_tick.assert_called_once_with()

    def test_hidden_tick_termination_distinguishes_recent_hold_from_stale_hold(self):
        n = self.n
        n.kind = NoteKind.HIDE_TICK
        n.active_head_ref = EntityRef[BaseNote](1)
        n.tick_tail_ref = EntityRef[BaseNote](2)
        end = SimpleNamespace(slide_end_input=False, slide_end_frame=10)
        info = SimpleNamespace(hold_input_frame=7)
        head = SimpleNamespace(active_connector_info=info)
        with patch.object(BaseNote, "at", side_effect=lambda i, **kw: head if i == 1 else end):
            n.update_connector_tick_parallel()
            n.fail_late.assert_called_once_with(0.125)
            n.complete_tick.assert_not_called()
            info.hold_input_frame = 8
            n.update_connector_tick_parallel()
            n.complete_tick.assert_called_once_with()

    def test_pending_hidden_tick_misses_next_frame_without_contact(self):
        n = self.n
        n.kind = NoteKind.HIDE_TICK
        n.active_head_ref = EntityRef[BaseNote](1)
        with patch.object(note, "publish_note_progress"):
            BaseNote.update_sequential(n)
            assert n.tick_pending
            n.fail_late.assert_not_called()
            manager.InputState.frame += 1
            BaseNote.update_sequential(n)
            n.fail_late.assert_called_once_with(0.125)

    def test_standalone_tick_still_uses_own_hitbox_and_early_input(self):
        n = self.n
        for kind in (NoteKind.NORM_TICK, NoteKind.CRIT_TICK, NoteKind.HIDE_TICK):
            n.kind = kind
            assert not n.is_connector_tick
            self.now = 0.99
            self.touches.return_value = [contact()]
            n.handle_tick_input()
            assert n.best_touch_time == n.target_time
            assert not n.should_do_delayed_trigger()
            self.now = 1.03
            self.touches.return_value = []
            assert n.should_do_delayed_trigger()
            self.touches.return_value = [contact()]
            n.handle_tick_input()
            n.complete.assert_called_once_with()
            n.complete.reset_mock()
            n.complete_tick.assert_not_called()
