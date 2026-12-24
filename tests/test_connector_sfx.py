"""Overlapping hold sounds follow per-channel playback ownership."""

import unittest
from contextlib import ExitStack
from types import SimpleNamespace as Namespace
from typing import cast
from unittest.mock import Mock, patch

from sonolus.script.array import Array, Dim
from sonolus.script.debug import simulation_context
from sonolus.script.effect import LoopedEffectHandle
from sonolus.script.quad import Rect
from sonolus.script.vec import Vec2

from sekai.lib import connector as lib
from sekai.lib.ease import EaseType
from sekai.lib.note import NoteKind
from sekai.play import connector as play
from sekai.play import initialization as play_init
from sekai.watch import connector as watch
from sekai.watch import initialization as watch_init

K = lib.ConnectorKind


class Hold:
    tail_finished = play.SlideManager.tail_finished
    update_sequential = play.SlideManager.update_sequential
    touch = play.SlideManager.touch
    update_hold_state = play.SlideManager.update_hold_state
    accept_hold_input = play.SlideManager.accept_hold_input
    activate_sfx_if_needed = play.SlideManager.activate_sfx_if_needed
    deactivate_sfx_if_needed = play.SlideManager.deactivate_sfx_if_needed

    def __init__(self, index, kind=K.ACTIVE_NORMAL):
        bounds = Rect(l=-1, r=1, b=-1, t=1).as_quad()
        self.active_head = Namespace(
            index=index,
            segment_kind=kind,
            target_time=1,
            kind=NoteKind.NORM_HEAD_TAP,
            is_scored=True,
            timescale_group=0,
            hitbox=Namespace(bounds=bounds),
            active_connector_info=Namespace(
                input_bounds=bounds,
                input_kind=kind,
                input_frame=0,
                head_judgment_frame=0,
                hold_input_frame=0,
                is_active=False,
            ),
        )
        self.active_tail = Namespace(
            target_time=5, is_scored=True, is_despawned=False, pending_despawn=False, connector_ease=EaseType.LINEAR
        )
        self.effect_pool_slot = 1
        self.cleanup_time = 5
        self.sfx_active = False
        self.write_sfx_times = Mock()


class ConnectorChannelOwnershipTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.stack.enter_context(simulation_context())
        lib.init_connector_sfx_times()
        self.now = 2
        self.stack.enter_context(patch.object(lib, "offset_adjusted_time", side_effect=lambda: self.now))
        self.stack.enter_context(patch.object(play, "offset_adjusted_time", side_effect=lambda: self.now))
        self.stack.enter_context(patch.object(play, "time", side_effect=lambda: self.now))
        self.stack.enter_context(patch.object(play, "delta_time", return_value=0.01))
        self.stack.enter_context(patch.object(play, "Options", Namespace(auto_sfx=False, connector_animation=True)))
        self.stack.enter_context(patch.object(play, "group_hide_notes", return_value=False))
        self.touches = self.stack.enter_context(patch.object(play.input_manager, "processed_touches", return_value=[]))
        self.stack.enter_context(
            patch.object(
                play.note, "compute_slide_input_bounds", side_effect=lambda *args: Rect(l=-1, r=1, b=-1, t=1).as_quad()
            )
        )

    def step(self, hold, now, held, *, head_hit=False):
        self.now = now
        play.input_manager.InputState.frame += 1
        frame = play.input_manager.InputState.frame
        info = hold.active_head.active_connector_info
        if head_hit:
            info.head_judgment_frame = frame
        if hold.active_head.target_time <= now < hold.active_tail.target_time:
            info.input_frame = frame
        self.touches.return_value = [Namespace(id=1, position=Vec2(0, 0), ended=False)] if held else []
        hold.update_sequential()
        if held:
            hold.touch()

    def test_approaching_holds_leave_pairs_for_simultaneous_hits_and_retry(self):
        holds = [Hold(i) for i in range(11)]
        for hold in holds:
            hold.effect_pool_slot = -1
            self.step(hold, 0.5, False)
            assert hold.effect_pool_slot == -1
        for hold in holds:
            self.step(hold, 1, True, head_hit=True)
        assert [h.effect_pool_slot for h in holds] == [*range(1, 11), 0]
        holds[0].active_tail.is_despawned = True
        self.step(holds[0], 2, False)
        self.step(holds[-1], 2, True)
        assert holds[-1].effect_pool_slot == 1

    def test_replaced_hold_release_cannot_stop_the_new_owner(self):
        a, b = Hold(1), Hold(2)
        a.activate_sfx_if_needed(K.ACTIVE_NORMAL, 1)
        b.activate_sfx_if_needed(K.ACTIVE_NORMAL, 2)
        a.deactivate_sfx_if_needed(2.5)
        channel = lib.connector_sfx_channel(K.ACTIVE_NORMAL)
        assert channel.active_head_index == 2
        assert lib.current_connector_sfx_is_active(K.ACTIVE_NORMAL)
        assert a.write_sfx_times.call_count == 1

    def test_latest_hold_release_does_not_resume_the_older_held_cue(self):
        a, b = Hold(1), Hold(2)
        a.activate_sfx_if_needed(K.ACTIVE_NORMAL, 1)
        b.activate_sfx_if_needed(K.ACTIVE_NORMAL, 2)
        b.deactivate_sfx_if_needed(3)
        a.activate_sfx_if_needed(K.ACTIVE_NORMAL, 4)
        assert not lib.current_connector_sfx_is_active(K.ACTIVE_NORMAL)
        a.deactivate_sfx_if_needed(4.1)
        a.activate_sfx_if_needed(K.ACTIVE_NORMAL, 4.2)
        self.now = 4.2
        assert lib.connector_sfx_channel(K.ACTIVE_NORMAL).active_head_index == 1
        assert lib.current_connector_sfx_is_active(K.ACTIVE_NORMAL)

    def test_normal_and_critical_have_separate_cue_limits(self):
        a, b = Hold(1), Hold(2, K.ACTIVE_CRITICAL)
        a.activate_sfx_if_needed(K.ACTIVE_NORMAL, 1)
        b.activate_sfx_if_needed(K.ACTIVE_CRITICAL, 2)
        a.deactivate_sfx_if_needed(2.1)
        assert not lib.current_connector_sfx_is_active(K.ACTIVE_NORMAL)
        assert lib.current_connector_sfx_is_active(K.ACTIVE_CRITICAL)

    def test_same_frame_replacement_changes_owner_and_restarts_only_that_cue(self):
        manager = cast(
            play.ConnectorSfxManager, Namespace(sfx=+Array[LoopedEffectHandle, Dim[2]], last_head=+Array[int, Dim[2]])
        )
        with patch.object(play, "update_connector_sfx") as update, patch.object(play, "destroy_looped_sfx"):
            lib.activate_connector_sfx(K.ACTIVE_NORMAL, 2, 1, 5, 1)
            play.ConnectorSfxManager.update_parallel(manager)
            lib.activate_connector_sfx(K.ACTIVE_NORMAL, 2, 1, 5, 2)
            play.ConnectorSfxManager.update_parallel(manager)
        assert [call.args[2] for call in update.call_args_list] == [True, True]
        assert manager.last_head[0] == 2
        assert manager.last_head[1] == 0

    def test_early_tap_and_cached_trace_head_follow_input_began(self):
        tap = Hold(1)
        self.step(tap, 0.95, True, head_hit=True)
        assert lib.connector_sfx_channel(K.ACTIVE_NORMAL).active_time == 0.95
        self.step(tap, 0.96, False)
        trace = Hold(2)
        trace.active_head.kind = NoteKind.NORM_HEAD_TRACE
        self.step(trace, 0.95, True)
        assert not trace.sfx_active
        self.step(trace, 1.01, False, head_hit=True)
        assert trace.sfx_active
        self.step(trace, 1.02, False)
        self.step(trace, 1.03, False)
        assert trace.sfx_active
        self.step(trace, 1.04, False)
        assert not trace.sfx_active

    def test_release_grace_expires_before_input_and_never_refreshes_contact(self):
        for kind in (K.ACTIVE_NORMAL, K.ACTIVE_CRITICAL):
            for gap in (1, 2, 3):
                hold = Hold(1, kind)
                info = hold.active_head.active_connector_info
                self.step(hold, 1, True, head_hit=True)
                last = info.hold_input_frame
                for i in range(1, gap + 1):
                    self.step(hold, 1 + i / 30, False)
                    assert info.hold_input_frame == last
                    assert info.in_release_grace == (i <= 2)
                    assert info.is_active == hold.sfx_active == (i <= 2)
                self.step(hold, 1.2, True)
                assert info.is_active
                assert hold.sfx_active
                assert not info.in_release_grace
                assert info.active_start_time == (1 if gap == 1 else 1.2)
                assert info.hold_input_frame == last + gap + 1

    def test_lift_in_bounds_refreshes_last_real_contact_once(self):
        hold = Hold(1)
        info = hold.active_head.active_connector_info
        self.step(hold, 1, True, head_hit=True)
        play.input_manager.InputState.frame += 1
        info.input_frame = play.input_manager.InputState.frame
        self.touches.return_value = [Namespace(id=1, position=Vec2(0, 0), ended=True)]
        hold.touch()
        assert info.hold_input_frame == info.input_frame
        self.step(hold, 1.03, False)
        self.step(hold, 1.04, False)
        assert info.is_active
        self.step(hold, 1.05, False)
        assert not info.is_active

    def test_fake_connector_does_not_extend_past_its_bounds(self):
        hold = Hold(1, K.FAKE_ACTIVE_NORMAL)
        self.step(hold, 4.99, False)
        assert hold.active_head.active_connector_info.is_active
        self.step(hold, 5, False)
        assert not hold.active_head.active_connector_info.is_active

    def test_tail_judgment_ends_grace_immediately(self):
        hold = Hold(1)
        hold.active_tail.target_time = 2
        self.step(hold, 2.05, True, head_hit=True)
        assert hold.sfx_active
        self.step(hold, 2.06, False)
        assert hold.active_head.active_connector_info.in_release_grace
        assert hold.sfx_active
        hold.active_tail.pending_despawn = True
        self.step(hold, 2.07, False)
        assert not hold.active_head.active_connector_info.is_active
        assert not hold.sfx_active

    def test_parent_input_deadline_stops_refreshing_grace(self):
        for kind, late in ((NoteKind.NORM_HEAD_TAP, 0.13), (NoteKind.NORM_HEAD_TRACE, 0.09)):
            hold = Hold(1)
            hold.active_head.kind = kind
            hold.active_tail.target_time = 2
            self.step(hold, 2.05, True, head_hit=True)
            assert hold.sfx_active
            self.step(hold, 2 + late, True)
            self.step(hold, 2.005 + late, True)
            assert hold.sfx_active
            self.step(hold, 2.01 + late, True)
            assert not hold.sfx_active
            assert not hold.active_tail.pending_despawn

    def test_auto_sfx_matches_latest_owner_and_does_not_restore_stolen_cues(self):
        for module, cls in ((play_init, play.Connector), (watch_init, watch.WatchConnector)):
            entities = {}
            for index, start, end, kind in (
                (1, 1, 5, K.ACTIVE_NORMAL),
                (2, 2, 3, K.ACTIVE_NORMAL),
                (3, 1.5, 4, K.ACTIVE_CRITICAL),
                (4, 3, 3, K.ACTIVE_NORMAL),
            ):
                entities[index] = Namespace(
                    index=index,
                    head_ref=Namespace(index=index),
                    active_head_ref=Namespace(index=index),
                    active_head=Namespace(target_time=start),
                    active_tail=Namespace(target_time=end),
                    segment_head=Namespace(segment_kind=kind, timescale_group=0),
                    sfx_act_next=Namespace(index=0),
                    sfx_deact_next=Namespace(index=0),
                    ref=lambda index=index: Namespace(index=index),
                )

            def sort_chain(ref, *, get_value, get_next_ref, entities=entities):
                indices = []
                while ref.index:
                    indices.append(ref.index)
                    ref = get_next_ref(entities[ref.index])
                indices.sort(key=lambda i: get_value(entities[i]))
                for pos, index in enumerate(indices):
                    get_next_ref(entities[index]).index = indices[pos + 1] if pos + 1 < len(indices) else 0
                return Namespace(index=indices[0])

            archetype = module.PlayArchetype if module is play_init else module.WatchArchetype
            with (
                patch.object(cls, "_compile_time_id", return_value=1),
                patch.object(cls, "at", side_effect=entities.__getitem__),
                patch.object(archetype, "_get_mro_id_array", side_effect=lambda i: [i]),
                patch.object(module, "entity_info_at", side_effect=lambda i: Namespace(archetype_id=int(i > 0))),
                patch.object(module, "sort_linked_entities", side_effect=sort_chain),
                patch.object(module, "schedule_connector_sfx") as schedule,
            ):
                module.schedule_auto_connector_sfx(5)
            assert [call.args for call in schedule.call_args_list] == [
                (K.ACTIVE_NORMAL, 0, 1, 2),
                (K.ACTIVE_NORMAL, 0, 2, 3),
                (K.ACTIVE_CRITICAL, 0, 1.5, 4),
            ]

    def test_kind_tracks_replay_the_audible_owner_intervals_and_keep_legacy_reader(self):
        on1 = lib.ConnectorSfxTimes(1, -1e8)
        on2 = lib.ConnectorSfxTimes(2, -1e8)
        off = lib.ConnectorSfxTimes(-1e8, 3)
        stream = Namespace(iter_items_from=lambda start: iter([(1, on1), (2, on2), (3, off)]))
        with patch.object(watch_init, "schedule_connector_sfx_between") as schedule:
            watch_init.schedule_replay_connector_sfx(stream, K.ACTIVE_NORMAL)
        assert [call.args for call in schedule.call_args_list] == [(K.ACTIVE_NORMAL, 1, 2), (K.ACTIVE_NORMAL, 2, 3)]
        legacy = Namespace(
            iter_items_from=lambda start: iter(
                [(1, lib.ConnectorSfxEvent(on1, K.ACTIVE_NORMAL)), (3, lib.ConnectorSfxEvent(off, K.NONE))]
            )
        )
        with (
            patch.object(watch_init, "Streams", Namespace(connector_sfx_events=legacy)),
            patch.object(watch_init, "schedule_connector_sfx_between") as schedule,
        ):
            watch_init.schedule_unified_replay_connector_sfx()
        assert [call.args for call in schedule.call_args_list] == [(K.ACTIVE_NORMAL, 1, 3)]


if __name__ == "__main__":
    unittest.main()
