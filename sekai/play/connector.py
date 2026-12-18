from __future__ import annotations

from math import inf
from typing import assert_never, cast

from sonolus.script.archetype import EntityRef, PlayArchetype, callback, entity_data, entity_memory, imported
from sonolus.script.effect import LoopedEffectHandle
from sonolus.script.interval import Interval, lerp
from sonolus.script.particle import ParticleHandle
from sonolus.script.runtime import input_offset, offset_adjusted_time, time
from sonolus.script.timing import beat_to_time

from sekai.debug import DISABLE_NOTES
from sekai.lib import archetype_names
from sekai.lib.connector import (
    CONNECTOR_SLOT_SPAWN_PERIOD,
    CONNECTOR_THROUGH_JUDGE_LINE_DESPAWN_DELAY,
    CONNECTOR_TRAIL_SPAWN_PERIOD,
    ActiveConnectorInfo,
    ActiveConnectorKind,
    ConnectorKind,
    ConnectorRenderInfo,
    ConnectorVisualState,
    DamageConnectorKind,
    SlideConnectorKind,
    compute_slide_input_bounds,
    destroy_looped_particle,
    destroy_looped_sfx,
    draw_connector_slot_glow_effect,
    draw_note_connector,
    get_connector_base_kind,
    get_connector_fractions,
    get_connector_input_leniency,
    get_connector_render_info,
    is_fake_active_connector,
    schedule_connector_sfx,
    should_show_connector_hitbox,
    spawn_connector_slot_particles,
    spawn_linear_connector_trail_particle,
    update_circular_connector_particle,
    update_connector_sfx,
    update_linear_connector_particle,
)
from sekai.lib.ease import EaseType, is_in_step_ease, safe_unlerp_clamped
from sekai.lib.layout import (
    StageTransform,
    blend_stage_transform,
)
from sekai.lib.note import NoteKind, draw_connector_hitbox_overlay, draw_slide_note_head
from sekai.lib.options import Options
from sekai.lib.stage import masked_note_extents_by_limits
from sekai.lib.streams import Streams
from sekai.lib.timescale import (
    MIN_START_TIME,
    TrajectoryCache,
    group_hide_notes,
    register_group_window,
)
from sekai.lib.timescale_consumer import (
    connector_visibility_end,
    connector_visibility_start,
    extend_note_chain_stage_windows,
    register_note_group_window,
)
from sekai.play import input_manager, note

START_LENIENCY_BEATS = 0.5


class Connector(PlayArchetype):
    name = archetype_names.CONNECTOR

    head_ref: EntityRef[note.BaseNote] = imported(name="head")
    tail_ref: EntityRef[note.BaseNote] = imported(name="tail")
    segment_head_ref: EntityRef[note.BaseNote] = imported(name="segmentHead")
    segment_tail_ref: EntityRef[note.BaseNote] = imported(name="segmentTail")
    active_head_ref: EntityRef[note.BaseNote] = imported(name="activeHead")
    active_tail_ref: EntityRef[note.BaseNote] = imported(name="activeTail")

    kind: ConnectorKind = entity_data()
    ease_type: EaseType = entity_data()
    shared_stage_transform: bool = entity_data()
    start_time: float = entity_data()
    scheduled_spawn_time: float = entity_data()
    end_time: float = entity_data()
    visual_active_interval: Interval = entity_data()

    head_trajectory_first: TrajectoryCache = entity_memory()
    head_trajectory_second: TrajectoryCache = entity_memory()
    tail_trajectory_first: TrajectoryCache = entity_memory()
    tail_trajectory_second: TrajectoryCache = entity_memory()
    input_active_interval: Interval = entity_data()
    ease_over_elevation: bool = entity_data()
    time_attachment_slice: bool = entity_data()
    render_info: ConnectorRenderInfo = entity_data()

    last_visual_state: ConnectorVisualState = entity_memory()

    @callback(order=1)
    def preprocess(self):
        self.start_time = inf
        self.scheduled_spawn_time = inf
        if DISABLE_NOTES:
            return
        head = self.head
        tail = self.tail
        if not head.preprocess_done or not tail.preprocess_done:
            return
        if not self.segment_head.preprocess_done or not self.segment_tail.preprocess_done:
            return
        if self.active_head_ref.index > 0 and not self.active_head.preprocess_done:
            return
        if self.active_tail_ref.index > 0 and not self.active_tail.preprocess_done:
            return
        self.ease_over_elevation = head.beat == tail.beat
        self.time_attachment_slice = self.ease_over_elevation and (head.has_time_attachment or tail.has_time_attachment)
        self.shared_stage_transform = (
            not head.is_attached
            and not tail.is_attached
            and head.stage_ref.index == tail.stage_ref.index
            and head.elevation == tail.elevation
        )
        self.kind = self.segment_head.segment_kind
        self.render_info = get_connector_render_info(self.kind, self.segment_head.segment_layer)
        self.ease_type = head.connector_ease
        self.visual_active_interval.start = min(head.target_time, tail.target_time)
        self.visual_active_interval.end = max(head.target_time, tail.target_time)
        self.input_active_interval = self.visual_active_interval + input_offset()
        self.end_time = max(self.visual_active_interval.end, self.input_active_interval.end)
        if self.segment_head.segment_through_judge_line:
            self.end_time += CONNECTOR_THROUGH_JUDGE_LINE_DESPAWN_DELAY
        self.last_visual_state = ConnectorVisualState.WAITING

        if Options.auto_sfx and self.head_ref.index == self.segment_head_ref.index:
            base_kind = self.render_info.base_kind
            match base_kind:
                case (
                    ConnectorKind.ACTIVE_NORMAL
                    | ConnectorKind.ACTIVE_CRITICAL
                    | ConnectorKind.FAKE_ACTIVE_NORMAL
                    | ConnectorKind.FAKE_ACTIVE_CRITICAL
                ):
                    schedule_connector_sfx(
                        cast(ActiveConnectorKind, self.kind),
                        self.segment_head.timescale_group,
                        self.segment_head.target_time,
                        self.segment_tail.target_time,
                    )
                case (
                    ConnectorKind.NONE
                    | ConnectorKind.GUIDE_NEUTRAL
                    | ConnectorKind.GUIDE_RED
                    | ConnectorKind.GUIDE_GREEN
                    | ConnectorKind.GUIDE_BLUE
                    | ConnectorKind.GUIDE_YELLOW
                    | ConnectorKind.GUIDE_PURPLE
                    | ConnectorKind.GUIDE_CYAN
                    | ConnectorKind.GUIDE_BLACK
                    | ConnectorKind.DAMAGE
                    | ConnectorKind.FAKE_DAMAGE
                ):
                    pass
                case _:
                    assert_never(base_kind)

        start_time = min(
            self.visual_active_interval.start,
            self.input_active_interval.start,
            head.spawn_eligibility_time,
            tail.spawn_eligibility_time,
        )
        if self.active_head_ref.index <= 0:
            self.end_time = connector_visibility_end(
                head, tail, self.segment_head.timescale_group, self.end_time, start_time
            )
            start_time = connector_visibility_start(
                head, tail, self.segment_head.timescale_group, start_time, self.end_time
            )
            if start_time >= self.end_time or self.end_time <= MIN_START_TIME:
                return

        spawn_time = start_time
        if self.active_head_ref.index > 0:
            spawn_time = min(spawn_time, self.active_head.target_time + min(0, input_offset()))

        head.extend_stage_windows(spawn_time - 1.0, self.end_time + 1.0)
        tail.extend_stage_windows(spawn_time - 1.0, self.end_time + 1.0)
        if self.head_ref.index == self.active_head_ref.index:
            extend_note_chain_stage_windows(
                self.active_head, self.active_head.target_time, self.active_tail.target_time
            )

        register_note_group_window(head, spawn_time, self.end_time)
        register_note_group_window(tail, spawn_time, self.end_time)
        register_group_window(self.segment_head.timescale_group, spawn_time, self.end_time)
        self.start_time = start_time
        self.scheduled_spawn_time = spawn_time

    def initialize(self):
        if self.head_ref.index == self.active_head_ref.index:
            SlideManager.spawn(active_head_ref=self.active_head_ref, active_tail_ref=self.active_tail_ref)
        Streams.connector_visual_states[self.index][-2] = ConnectorVisualState.WAITING

    def spawn_order(self) -> float:
        if DISABLE_NOTES:
            return 1e8
        return self.scheduled_spawn_time

    def should_spawn(self) -> bool:
        if DISABLE_NOTES:
            return False
        return time() >= self.scheduled_spawn_time

    @callback(order=-1)
    def update_sequential(self):
        if time() < self.start_time:
            return
        if time() >= self.end_time:
            self.despawn = True
            return

        if self.active_head_ref.index > 0:
            if time() in self.input_active_interval:
                self.active_connector_info.input_bounds @= compute_slide_input_bounds(
                    self.ease_type,
                    self.head,
                    self.tail,
                    offset_adjusted_time(),
                    get_connector_input_leniency(self.kind, base_kind=self.render_info.base_kind),
                )
                bounds = self.active_connector_info.input_bounds
                for touch in input_manager.processed_touches():
                    if not touch.ended and bounds.contains_point(touch.position):
                        input_manager.disallow_empty(touch)
                        if not self.active_connector_info.is_active:
                            self.active_connector_info.active_start_time = time()
                        self.active_connector_info.last_active_time = time()
                        break
                if is_fake_active_connector(self.kind, base_kind=self.render_info.base_kind):
                    if not self.active_connector_info.is_active:
                        self.active_connector_info.active_start_time = time()
                    self.active_connector_info.last_active_time = time()
            if time() in self.visual_active_interval:
                self.active_connector_info.visual_connector_index = self.index + 1
                self.active_connector_info.visual_update_time = time()
                self.active_connector_info.connector_kind = self.kind
            if self.active_connector_info.visual_connector_index == self.index + 1 and group_hide_notes(
                self.segment_head.timescale_group
            ):
                self.active_connector_info.connector_kind = ConnectorKind.NONE

    def update_parallel(self):
        if time() < self.start_time and self.active_head_ref.index <= 0:
            return
        if self.despawn:
            return
        if time() >= self.start_time:
            self.draw_hitbox()
        if time() < self.visual_active_interval.end or self.segment_head.segment_through_judge_line:
            segment_head = self.segment_head
            if self.active_head_ref.index > 0:
                active_head = self.active_head
                if self.render_info.base_kind == ConnectorKind.DAMAGE:
                    # Damage connectors do not get the initial grace period for staying active.
                    if self.active_connector_info.is_active:
                        visual_state = ConnectorVisualState.ACTIVE
                    else:
                        visual_state = ConnectorVisualState.WAITING
                elif time() < active_head.target_time:
                    visual_state = ConnectorVisualState.WAITING
                elif (
                    offset_adjusted_time() < beat_to_time(active_head.beat + START_LENIENCY_BEATS)
                    or self.active_connector_info.is_active
                ):
                    visual_state = ConnectorVisualState.ACTIVE
                else:
                    visual_state = ConnectorVisualState.INACTIVE
            else:
                visual_state = ConnectorVisualState.WAITING
            if visual_state != self.last_visual_state:
                self.last_visual_state = visual_state
                Streams.connector_visual_states[self.index][offset_adjusted_time()] = visual_state
            if time() < self.start_time:
                return
            if group_hide_notes(segment_head.timescale_group):
                return
            if self.active_tail_ref.index > 0:
                active_tail = self.active_tail
                # A hidden fake tail can despawn while its connector is still visible.
                if (active_tail.is_scored and active_tail.is_despawned) or (
                    not active_tail.is_scored
                    and active_tail.kind != NoteKind.ANCHOR
                    and time() >= active_tail.target_time
                ):
                    return
            self.draw_fake_damage_head()
            draw_note_connector(self, visual_state)

    def draw_fake_damage_head(self):
        if (
            self.render_info.base_kind != ConnectorKind.FAKE_DAMAGE
            or self.active_head_ref.index > 0
            or Options.disable_fake_notes
            or not self.visual_active_interval.start <= time() < self.visual_active_interval.end
        ):
            return
        lane, size = self.current_visual_head_extents()
        if size <= 0:
            return
        head = self.head
        tail = self.tail
        frac, transform_frac = get_connector_fractions(
            self.ease_type,
            head.target_time,
            head.head_ease_frac,
            tail.target_time,
            tail.tail_ease_frac,
            time(),
        )
        transform = blend_stage_transform(head.visual_stage_transform(), tail.visual_stage_transform(), transform_frac)
        draw_slide_note_head(
            self.segment_head.kind,
            cast(DamageConnectorKind, self.kind),
            lane,
            size,
            self.segment_head.target_time,
            1.0 - lerp(head.visual_y_offset, tail.visual_y_offset, frac),
            transform=transform.to_screen_transform(),
            note_alpha=lerp(head.visual_note_alpha, tail.visual_note_alpha, frac),
            style=self.segment_head.style,
        )

    def draw_hitbox(self):
        if not Options.allow_debug_options_in_play_mode or not Options.show_hitboxes:
            return
        if self.active_head_ref.index <= 0 or not should_show_connector_hitbox(
            self.kind, base_kind=self.render_info.base_kind
        ):
            return
        if time() in self.input_active_interval:
            draw_connector_hitbox_overlay(self.active_connector_info.input_bounds, 0.6)

    def current_visual_head_extents(self) -> tuple[float, float]:
        head = self.head
        tail = self.tail
        result_lane = head.visual_lane
        result_size = head.size
        head_mask = head.visual_mask
        tail_mask = tail.visual_mask
        mask_left = head_mask.left
        mask_right = head_mask.right
        if not is_in_step_ease(self.ease_type):
            _, interp_frac = get_connector_fractions(
                self.ease_type,
                head.target_time,
                head.head_ease_frac,
                tail.target_time,
                tail.tail_ease_frac,
                time(),
            )
            result_lane = lerp(head.visual_lane, tail.visual_lane, interp_frac)
            result_size = lerp(head.size, tail.size, interp_frac)
            mask_left = lerp(head_mask.left, tail_mask.left, interp_frac)
            mask_right = lerp(head_mask.right, tail_mask.right, interp_frac)
        return masked_note_extents_by_limits(
            result_lane,
            result_size,
            mask_left,
            mask_right,
            head_mask.enabled and tail_mask.enabled,
        )

    @property
    def head(self):
        return self.head_ref.get()

    @property
    def tail(self):
        return self.tail_ref.get()

    @property
    def segment_head(self):
        return self.segment_head_ref.get()

    @property
    def segment_tail(self):
        return self.segment_tail_ref.get()

    @property
    def active_head(self):
        return self.active_head_ref.get()

    @property
    def active_tail(self):
        return self.active_tail_ref.get()

    @property
    def active_connector_info(self) -> ActiveConnectorInfo:
        return self.active_head_ref.get().active_connector_info


class SlideManager(PlayArchetype):
    name = archetype_names.SLIDE_MANAGER

    active_head_ref: EntityRef[note.BaseNote] = entity_memory()
    active_tail_ref: EntityRef[note.BaseNote] = entity_memory()

    visual_lane: float = entity_memory()
    visual_size: float = entity_memory()
    visual_y_offset: float = entity_memory()
    segment_head_ref: EntityRef[note.BaseNote] = entity_memory()
    segment_cursor_time: float = entity_memory()

    last_kind: ConnectorKind = entity_memory()
    circular_particle: ParticleHandle = entity_memory()
    linear_particle: ParticleHandle = entity_memory()
    sfx: LoopedEffectHandle = entity_memory()
    next_trail_spawn_time: float = entity_memory()
    next_slot_spawn_time: float = entity_memory()
    last_effect_kind: ConnectorKind = entity_memory()
    cleanup_time: float = entity_memory()

    def initialize(self):
        self.cleanup_time = self.active_tail.target_time
        self.segment_head_ref @= self.active_head_ref
        self.segment_cursor_time = -1e8
        self.next_trail_spawn_time = -1e8
        self.next_slot_spawn_time = -1e8
        Streams.connector_effect_kinds[self.active_head.index][-2] = ConnectorKind.NONE
        self.last_effect_kind = ConnectorKind.NONE

    def update_parallel(self):
        connector_effect_kind_stream = Streams.connector_effect_kinds[self.active_head.index]
        if time() >= self.cleanup_time or (self.active_tail.is_scored and self.active_tail.is_despawned):
            destroy_looped_particle(self.circular_particle)
            destroy_looped_particle(self.linear_particle)
            destroy_looped_sfx(self.sfx)
            connector_effect_kind_stream[offset_adjusted_time()] = ConnectorKind.NONE
            self.last_effect_kind = ConnectorKind.NONE
            self.despawn = True
            return
        info = self.active_head.active_connector_info
        if info.visual_connector_index > 0 and info.visual_update_time == time():
            connector = EntityRef[Connector](index=info.visual_connector_index - 1).get()
            visual_lane, visual_size = connector.current_visual_head_extents()
            self.visual_lane = visual_lane
            self.visual_size = visual_size
            self.visual_y_offset = lerp(
                connector.head.visual_y_offset,
                connector.tail.visual_y_offset,
                safe_unlerp_clamped(connector.head.target_time, connector.tail.target_time, time()),
            )
        if time() < self.active_head.target_time:
            return
        segment_transform, segment_note_alpha = self.active_segment_transform_and_note_alpha()
        head_transform = segment_transform.to_screen_transform()
        match get_connector_base_kind(info.connector_kind):
            case (
                ConnectorKind.ACTIVE_NORMAL
                | ConnectorKind.ACTIVE_CRITICAL
                | ConnectorKind.FAKE_ACTIVE_NORMAL
                | ConnectorKind.FAKE_ACTIVE_CRITICAL
            ) if info.is_active:
                replace = info.connector_kind != self.last_kind
                replace_sfx = get_connector_base_kind(info.connector_kind) != get_connector_base_kind(self.last_kind)
                self.last_kind = info.connector_kind
                update_connector_sfx(self.sfx, cast(ActiveConnectorKind, info.connector_kind), replace_sfx)
                if self.last_effect_kind != info.connector_kind:
                    connector_effect_kind_stream[offset_adjusted_time()] = info.connector_kind
                    self.last_effect_kind = info.connector_kind
                update_circular_connector_particle(
                    self.circular_particle,
                    cast(ActiveConnectorKind, info.connector_kind),
                    self.visual_lane,
                    replace,
                    self.visual_y_offset,
                    transform=head_transform,
                )
                update_linear_connector_particle(
                    self.linear_particle,
                    cast(ActiveConnectorKind, info.connector_kind),
                    self.visual_lane,
                    replace,
                    self.visual_y_offset,
                    transform=head_transform,
                )
                trail_period = CONNECTOR_TRAIL_SPAWN_PERIOD / Options.effect_animation_speed
                if time() >= self.next_trail_spawn_time:
                    self.next_trail_spawn_time = max(
                        self.next_trail_spawn_time + trail_period,
                        time() + trail_period / 2,
                    )
                    spawn_linear_connector_trail_particle(
                        cast(ActiveConnectorKind, info.connector_kind),
                        self.visual_lane,
                        self.visual_y_offset,
                        transform=head_transform,
                    )
                if self.visual_size > 0:
                    slot_period = CONNECTOR_SLOT_SPAWN_PERIOD / Options.effect_animation_speed
                    if time() >= self.next_slot_spawn_time:
                        self.next_slot_spawn_time = max(
                            self.next_slot_spawn_time + slot_period,
                            time() + slot_period / 2,
                        )
                        spawn_connector_slot_particles(
                            cast(ActiveConnectorKind, info.connector_kind),
                            self.visual_lane,
                            self.visual_size,
                            self.visual_y_offset,
                            transform=head_transform,
                        )
                    draw_connector_slot_glow_effect(
                        cast(ActiveConnectorKind, info.connector_kind),
                        info.active_start_time,
                        self.visual_lane,
                        self.visual_size,
                        self.visual_y_offset,
                        transform=head_transform,
                    )
            case _:
                destroy_looped_sfx(self.sfx)
                destroy_looped_particle(self.circular_particle)
                destroy_looped_particle(self.linear_particle)
                if self.last_effect_kind != ConnectorKind.NONE:
                    connector_effect_kind_stream[offset_adjusted_time()] = ConnectorKind.NONE
                    self.last_effect_kind = ConnectorKind.NONE
        match get_connector_base_kind(info.connector_kind):
            case (
                ConnectorKind.ACTIVE_NORMAL
                | ConnectorKind.ACTIVE_CRITICAL
                | ConnectorKind.FAKE_ACTIVE_NORMAL
                | ConnectorKind.FAKE_ACTIVE_CRITICAL
                | ConnectorKind.DAMAGE
                | ConnectorKind.FAKE_DAMAGE
            ) if self.visual_size > 0:
                draw_slide_note_head(
                    self.active_head.kind,
                    cast(SlideConnectorKind, info.connector_kind),
                    self.visual_lane,
                    self.visual_size,
                    self.active_head.target_time,
                    1.0 - self.visual_y_offset,
                    transform=head_transform,
                    note_alpha=segment_note_alpha,
                    style=self.active_head.style,
                )
            case _:
                pass

    def active_segment_transform_and_note_alpha(self) -> tuple[StageTransform, float]:
        result = +StageTransform
        # The cached segment is valid only while playback moves forward.
        if time() < self.segment_cursor_time:
            self.segment_head_ref @= self.active_head_ref
        head_ref = +self.segment_head_ref
        next_ref = +head_ref.get().next_ref
        while next_ref.index > 0 and time() >= next_ref.get().target_time:
            head_ref.index = next_ref.index
            next_ref.index = head_ref.get().next_ref.index
        self.segment_head_ref @= head_ref
        self.segment_cursor_time = time()
        seg_head = head_ref.get()
        note_alpha = seg_head.visual_note_alpha
        if next_ref.index > 0:
            seg_tail = next_ref.get()
            frac, transform_frac = get_connector_fractions(
                seg_head.connector_ease,
                seg_head.target_time,
                seg_head.head_ease_frac,
                seg_tail.target_time,
                seg_tail.tail_ease_frac,
                time(),
            )
            result @= blend_stage_transform(
                seg_head.visual_stage_transform(),
                seg_tail.visual_stage_transform(),
                transform_frac,
            )
            note_alpha = lerp(seg_head.visual_note_alpha, seg_tail.visual_note_alpha, frac)
        else:
            result @= seg_head.visual_stage_transform()
        return result, note_alpha

    @property
    def active_head(self) -> note.BaseNote:
        return self.active_head_ref.get()

    @property
    def active_tail(self) -> note.BaseNote:
        return self.active_tail_ref.get()


CONNECTOR_ARCHETYPES = (
    Connector,
    SlideManager,
)
