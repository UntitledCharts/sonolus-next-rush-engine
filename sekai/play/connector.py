from __future__ import annotations

from math import inf
from typing import assert_never, cast

from sonolus.script.archetype import EntityRef, PlayArchetype, callback, entity_data, entity_memory, imported
from sonolus.script.array import Array, Dim
from sonolus.script.effect import LoopedEffectHandle
from sonolus.script.interval import Interval, lerp
from sonolus.script.particle import ParticleHandle
from sonolus.script.quad import Quad
from sonolus.script.runtime import delta_time, input_offset, offset_adjusted_time, time
from sonolus.script.values import alloc

from sekai.debug import DISABLE_NOTES
from sekai.lib import archetype_names
from sekai.lib.connector import (
    CONNECTOR_SLOT_SPAWN_PERIOD,
    CONNECTOR_THROUGH_JUDGE_LINE_DESPAWN_DELAY,
    CONNECTOR_TRAIL_SPAWN_PERIOD,
    HOLD_RELEASE_GRACE_FRAMES,
    ActiveConnectorInfo,
    ActiveConnectorKind,
    ConnectorKind,
    ConnectorRenderInfo,
    ConnectorSfxTimes,
    ConnectorVisualState,
    DamageConnectorKind,
    SegmentPresentation,
    SlideConnectorKind,
    StaticSlideCurve,
    activate_connector_sfx,
    connector_animation_mix,
    connector_outside_view,
    connector_sfx_channel,
    current_connector_sfx_is_active,
    deactivate_connector_sfx,
    destroy_looped_particle,
    destroy_looped_sfx,
    draw_connector,
    draw_connector_slot_glow_effect,
    draw_stage_guide,
    draw_static_guide,
    draw_static_slide_span,
    get_connector_alpha_frac,
    get_connector_base_kind,
    get_connector_fractions,
    get_connector_input_leniency,
    get_connector_interp_frac,
    get_connector_render_info,
    get_connector_sfx_kind,
    inactive_connector_sfx_times,
    is_fake_active_connector,
    is_guide_connector,
    is_sfx_connector,
    is_stage_guide,
    should_show_connector_hitbox,
    spawn_connector_slot_particles,
    spawn_linear_connector_trail_particle,
    update_circular_connector_particle,
    update_connector_sfx,
    update_linear_connector_particle,
)
from sekai.lib.ease import EaseType, is_in_step_ease, safe_unlerp_clamped
from sekai.lib.initialization import schedule_connector_sfx_after_notes
from sekai.lib.layout import (
    DynamicLayout,
    ElevationTransformPreparation,
    Layout,
    StageScreenTransform,
    StageTransform,
    blend_stage_transform,
    current_layout_transform,
)
from sekai.lib.note import NoteKind, draw_connector_hitbox_overlay, draw_slide_note_head, get_note_window
from sekai.lib.options import Options
from sekai.lib.particle_manager import release_hold_particles, reserve_hold_particles
from sekai.lib.stage import VisualMask, masked_note_extents_by_limits
from sekai.lib.streams import Streams
from sekai.lib.timescale import (
    MIN_START_TIME,
    TrajectoryCache,
    group_hide_notes,
    shared_connector_progress,
)
from sekai.lib.timescale_consumer import (
    connector_visibility_end,
    connector_visibility_start,
    extend_note_chain_stage_windows,
    legacy_connector_spawn_time,
    note_progress,
    note_visual_progress,
    register_connector_group_window,
    register_progress_consumer,
    static_note_progress,
)
from sekai.play import input_manager, note


class Connector(PlayArchetype):
    name = archetype_names.CONNECTOR

    head_ref: EntityRef[note.BaseNote] = imported(name="head")
    tail_ref: EntityRef[note.BaseNote] = imported(name="tail")
    segment_head_ref: EntityRef[note.BaseNote] = imported(name="segmentHead")
    segment_tail_ref: EntityRef[note.BaseNote] = imported(name="segmentTail")
    active_head_ref: EntityRef[note.BaseNote] = imported(name="activeHead")
    active_tail_ref: EntityRef[note.BaseNote] = imported(name="activeTail")
    legacy_hidden_pop: bool = imported(name="legacyHiddenPop")

    kind: ConnectorKind = entity_data()
    ease_type: EaseType = entity_data()
    shared_stage_transform: bool = entity_data()
    stage_guide: bool = entity_data()
    static_slide: bool = entity_data()
    simple_guide: bool = entity_data()
    curve: StaticSlideCurve = entity_data()
    publish_anchor: bool = entity_data()
    simple_tail: bool = entity_data()
    timed_slide: bool = entity_data()
    head_alpha_frac: float = entity_data()
    tail_alpha_frac: float = entity_data()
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
    # Temporary linked-list pointers used only during preprocess to sort connectors by their
    # activation / deactivation times for the auto-SFX sweep (see schedule_auto_connector_sfx_events).
    # entity_data (not entity_memory) so they can be written cross-entity during the global auto-SFX sweep.
    sfx_act_next: EntityRef[Connector] = entity_data()
    sfx_deact_next: EntityRef[Connector] = entity_data()

    @callback(order=1)
    def preprocess(self):
        schedule_connector_sfx_after_notes()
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
        # Same-beat alpha uses authored attachment/elevation data, independent of the camera.
        self.head_alpha_frac = -1.0
        self.tail_alpha_frac = -1.0
        if self.segment_head.beat == self.segment_tail.beat:
            self.head_alpha_frac = get_connector_alpha_frac(head, self.segment_head, self.segment_tail)
            self.tail_alpha_frac = get_connector_alpha_frac(tail, self.segment_head, self.segment_tail)
        self.kind = self.segment_head.segment_kind
        self.render_info = get_connector_render_info(
            self.kind, self.segment_head.segment_layer, self.segment_head.target_time, self.segment_head.lane
        )
        self.ease_type = head.connector_ease
        self.stage_guide = is_stage_guide(self, head, tail)
        self.static_slide = (
            self.active_head_ref.index > 0
            and self.shared_stage_transform
            and head.stage_ref.index <= 0
            and head.elevation == 0
            and head.target_time < tail.target_time
            and not self.ease_over_elevation
            and self.ease_type in (EaseType.LINEAR, EaseType.IN_QUAD, EaseType.OUT_QUAD)
            and head.size > 0
            and tail.size > 0
            and not self.segment_head.segment_through_judge_line
            and self.segment_head.segment_presentation == SegmentPresentation.DEFAULT
            and self.render_info.base_kind in (ConnectorKind.ACTIVE_NORMAL, ConnectorKind.ACTIVE_CRITICAL)
        )
        self.simple_guide = (
            self.active_head_ref.index <= 0
            and self.active_tail_ref.index <= 0
            and self.shared_stage_transform
            and self.head_ref.index == self.segment_head_ref.index
            and self.tail_ref.index == self.segment_tail_ref.index
            and head.stage_ref.index <= 0
            and head.elevation == 0
            and head.target_time < tail.target_time
            and not self.ease_over_elevation
            and self.ease_type == EaseType.LINEAR
            and head.size == tail.size
            and head.size > 0
            and not head.segment_through_judge_line
            and head.segment_presentation == SegmentPresentation.DEFAULT
            and is_guide_connector(self.render_info.base_kind)
            and 0 <= head.segment_alpha <= 1
            and 0 <= tail.segment_alpha <= 1
        )
        if self.simple_guide:
            self.curve.prepare(self.ease_type, head, tail)
        if self.static_slide:
            self.curve.prepare(self.ease_type, head, tail)
            self.simple_tail = self.active_tail_ref.index <= 0 or (
                not self.active_tail.is_scored and self.active_tail.kind == NoteKind.ANCHOR
            )
            self.timed_slide = head.timescale_group.index <= 0 and tail.timescale_group.index <= 0
        self.publish_anchor = (
            self.static_slide
            and head.kind == NoteKind.ANCHOR
            and head.timescale_group.index > 0
            and not Options.disable_timescale
        )
        self.visual_active_interval.start = min(head.target_time, tail.target_time)
        self.visual_active_interval.end = max(head.target_time, tail.target_time)
        if self.legacy_hidden_pop:
            self.visual_active_interval.start = legacy_connector_spawn_time(self.segment_head)
            self.visual_active_interval.end = tail.target_time
        self.input_active_interval = self.visual_active_interval + input_offset()
        self.end_time = max(self.visual_active_interval.end, self.input_active_interval.end)
        if self.segment_head.segment_through_judge_line:
            self.end_time += CONNECTOR_THROUGH_JUDGE_LINE_DESPAWN_DELAY
        self.last_visual_state = ConnectorVisualState.WAITING
        if self.active_head_ref.index > 0:
            head.tick_head_ref = self.active_head_ref
        if self.active_tail_ref.index > 0:
            head.tick_tail_ref = self.active_tail_ref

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
            if not self.legacy_hidden_pop:
                start_time = connector_visibility_start(
                    head, tail, self.segment_head.timescale_group, start_time, self.end_time
                )
            if start_time >= self.end_time or self.end_time <= MIN_START_TIME:
                return
        if self.legacy_hidden_pop:
            start_time = self.visual_active_interval.start
            if start_time >= self.end_time:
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

        register_progress_consumer(head)
        register_progress_consumer(tail)
        register_connector_group_window(head, tail, self.segment_head.timescale_group, spawn_time, self.end_time)
        self.start_time = start_time
        self.scheduled_spawn_time = spawn_time

    def initialize(self):
        if self.head_ref.index == self.active_head_ref.index:
            SlideManager.spawn(active_head_ref=self.active_head_ref, active_tail_ref=self.active_tail_ref)
        if self.active_head_ref.index > 0:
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
        current_time = time()
        if time() < self.start_time:
            return
        if time() >= self.end_time:
            self.despawn = True
            return

        # An anchor never spawns. Its outgoing segment can publish progress
        # for both neighbours after the timescale update, before parallel drawing.
        if self.publish_anchor and current_time < self.visual_active_interval.start:
            head = self.head
            if head.frame_progress.time != current_time:
                head.frame_progress.value = note_progress(
                    head, self.head_trajectory_first, self.head_trajectory_second, current_time
                )
                head.frame_progress.time = current_time

        # A future span can publish motion, but cannot yet own the hitbox or the visible head.
        if current_time < self.visual_active_interval.start and current_time < self.input_active_interval.start:
            return
        if self.active_head_ref.index > 0:
            info = self.active_connector_info
            damage = self.render_info.base_kind == ConnectorKind.DAMAGE
            tail_processed = self.active_tail_ref.index > 0 and self.active_tail.is_despawned
            if not tail_processed and (
                self.input_active_interval.start <= current_time < self.input_active_interval.end
                or (damage and current_time == self.input_active_interval.end)
            ):
                info.input_bounds @= note.compute_slide_input_bounds(
                    self.ease_type,
                    self.head,
                    self.tail,
                    offset_adjusted_time(),
                    get_connector_input_leniency(self.kind, base_kind=self.render_info.base_kind),
                )
                info.input_frame = input_manager.InputState.frame
                info.input_kind = self.kind
                if damage:
                    self.update_damage_input(info, current_time)
            if time() in self.visual_active_interval:
                info.visual_connector_index = self.index + 1
                info.visual_update_time = time()
                info.connector_kind = self.kind
            if info.visual_connector_index == self.index + 1 and group_hide_notes(self.segment_head.timescale_group):
                info.connector_kind = ConnectorKind.NONE

    def update_damage_input(self, info: ActiveConnectorInfo, current_time: float):
        touching = any(
            not touch.ended and info.input_bounds.contains_point(touch.position)
            for touch in input_manager.processed_touches()
        )
        if touching:
            if not info.is_damage_active(current_time):
                info.active_start_time = current_time
            info.last_damage_input_time = current_time
        info.is_active = info.is_damage_active(current_time)

    def update_parallel(self):
        if time() < self.start_time and self.active_head_ref.index <= 0:
            return
        if self.despawn:
            return
        current_time = time()
        adj_time = offset_adjusted_time()
        if current_time >= self.start_time:
            self.draw_hitbox()
        if (
            self.static_slide
            and current_time < self.visual_active_interval.start
            and current_time < self.tail.target_time
        ):
            info = self.active_connector_info
            state = ConnectorVisualState.WAITING
            if info.is_active:
                state = ConnectorVisualState.ACTIVE
            elif info.head_judgment_frame != 0 or (
                not self.active_head.is_scored and adj_time >= self.active_head.target_time
            ):
                state = ConnectorVisualState.INACTIVE
            if state != self.last_visual_state:
                self.last_visual_state = state
                Streams.connector_visual_states[self.index][adj_time] = state
            if current_time < self.start_time or self.render_info.alpha <= 0:
                return
            head = self.head
            tail = self.tail
            if self.timed_slide:
                start = 1.0 - (head.target_time - current_time) / Layout.default_preempt
                end = 1.0 - (tail.target_time - current_time) / Layout.default_preempt
            else:
                start = static_note_progress(head, self.head_trajectory_first, current_time)
                end = static_note_progress(tail, self.tail_trajectory_first, current_time)
            if start <= DynamicLayout.progress_start and end <= DynamicLayout.progress_start:
                return
            if group_hide_notes(self.segment_head.timescale_group):
                return
            if not self.simple_tail:
                active_tail = self.active_tail
                if (active_tail.is_scored and active_tail.is_despawned) or (
                    not active_tail.is_scored and current_time >= active_tail.target_time
                ):
                    return
            if draw_static_slide_span(
                self.curve, self.ease_type, self.render_info, state, head, tail, start, end, info.animation_mix
            ):
                return
        if current_time < self.visual_active_interval.end or self.segment_head.segment_through_judge_line:
            head = self.head
            tail = self.tail
            segment_head = self.segment_head
            segment_tail = self.segment_tail
            visual_state = ConnectorVisualState.WAITING
            if self.active_head_ref.index > 0:
                active_head = self.active_head
                info = self.active_connector_info
                damage = self.render_info.base_kind == ConnectorKind.DAMAGE
                active = info.is_damage_active(current_time) if damage else info.is_active
                if active:
                    visual_state = ConnectorVisualState.ACTIVE
                elif not damage and (
                    info.head_judgment_frame != 0 or (not active_head.is_scored and adj_time >= active_head.target_time)
                ):
                    visual_state = ConnectorVisualState.INACTIVE
            if visual_state != self.last_visual_state:
                self.last_visual_state = visual_state
                Streams.connector_visual_states[self.index][adj_time] = visual_state
            if current_time < self.start_time:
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
            if self.render_info.alpha <= 0:
                return
            if current_time >= tail.target_time and not segment_head.segment_through_judge_line:
                return
            if self.simple_guide and current_time < head.target_time:
                g0 = static_note_progress(head, self.head_trajectory_first, current_time)
                g1 = static_note_progress(tail, self.tail_trajectory_first, current_time)
                if draw_static_guide(self.curve, self.render_info, head, tail, g0, g1):
                    return
            shared_stage_transform = self.shared_stage_transform
            # Shared, unattached endpoints have one stage alpha. Defer that lookup
            # until their progress test passes, without skipping input or replay updates.
            if not shared_stage_transform:
                head_note_alpha = head.visual_note_alpha
                tail_note_alpha = tail.visual_note_alpha
                if head_note_alpha <= 0 and tail_note_alpha <= 0:
                    return
            else:
                head_note_alpha = tail_note_alpha = 0.0
            paired = False
            head_visual_progress = 0.0
            tail_visual_progress = 0.0
            if (
                shared_stage_transform
                and segment_head.segment_through_judge_line
                and head.timescale_group.index == tail.timescale_group.index
            ):
                paired, head_visual_progress, tail_visual_progress = shared_connector_progress(
                    head.timescale_group,
                    head.target_position,
                    tail.target_position,
                    head.target_time,
                    tail.target_time,
                    current_time,
                )
            if paired:
                head_visual_progress -= head.visual_y_offset
                tail_visual_progress -= tail.visual_y_offset
            else:
                tail_visual_progress = note_visual_progress(
                    tail, self.tail_trajectory_first, self.tail_trajectory_second, current_time
                )
            head_passed = current_time >= head.target_time and not segment_head.segment_through_judge_line
            head_frac = 0.0
            if head_passed:
                head_frac = safe_unlerp_clamped(head.target_time, tail.target_time, current_time)
                head_visual_progress = 1.0 - lerp(head.visual_y_offset, tail.visual_y_offset, head_frac)
            elif not paired:
                head_visual_progress = note_visual_progress(
                    head, self.head_trajectory_first, self.head_trajectory_second, current_time
                )
            # In a dense section most connectors are outside the visible span. draw_connector skips them on these
            # same conditions, so they are tested here, before the transforms and masks it would not use.
            if connector_outside_view(
                segment_head.segment_presentation,
                head_visual_progress,
                tail_visual_progress,
                current_time if head_passed else head.target_time,
                tail.target_time,
                shared_stage_transform,
            ):
                return
            if shared_stage_transform:
                tail_note_alpha = tail.visual_note_alpha
                if tail_note_alpha <= 0:
                    return
                head_note_alpha = tail_note_alpha
            if self.stage_guide and not head.stage_ref.get().props.mask_notes:
                draw_stage_guide(self.render_info, head, head_visual_progress, tail_visual_progress)
                return
            head_transform = +StageTransform
            tail_transform = +StageTransform
            tail_transform @= tail.visual_stage_transform()
            if shared_stage_transform:
                head_transform @= tail_transform
            else:
                head_transform @= head.visual_stage_transform()
            head_mask = +VisualMask
            tail_mask = tail.visual_mask
            if shared_stage_transform:
                head_mask @= tail_mask
            else:
                head_mask @= head.visual_mask
            head_alpha_frac = self.head_alpha_frac
            tail_alpha_frac = self.tail_alpha_frac
            if head_passed:
                head_target_time = time()
                head_note_alpha = lerp(head_note_alpha, tail_note_alpha, head_frac)
                if head_alpha_frac >= 0:
                    head_alpha_frac = lerp(head_alpha_frac, tail_alpha_frac, head_frac)
                if is_in_step_ease(self.ease_type) or head_frac <= 0:
                    head_lane = head.visual_lane
                    head_size = head.size
                    head_ease_frac = head.head_ease_frac
                else:
                    head_ease_frac = lerp(head.head_ease_frac, tail.tail_ease_frac, head_frac)
                    head_interp_frac = get_connector_interp_frac(
                        self.ease_type,
                        head.head_ease_frac,
                        tail.tail_ease_frac,
                        head_ease_frac,
                        head_frac,
                    )
                    head_lane = lerp(head.visual_lane, tail.visual_lane, head_interp_frac)
                    head_size = lerp(head.size, tail.size, head_interp_frac)
                    if head_mask.enabled and tail_mask.enabled:
                        head_mask.left = lerp(head_mask.left, tail_mask.left, head_interp_frac)
                        head_mask.right = lerp(head_mask.right, tail_mask.right, head_interp_frac)
                    # The head has passed the judge line. Blend distinct endpoint transforms at its current position.
                    if not shared_stage_transform:
                        head_transform @= blend_stage_transform(head_transform, tail_transform, head_interp_frac)
            else:
                head_lane = head.visual_lane
                head_size = head.size
                head_target_time = head.target_time
                head_ease_frac = head.head_ease_frac

            tail_ease_frac = tail.tail_ease_frac
            if self.time_attachment_slice:
                # Same-beat slices of time attachments use their own elevation span.
                head_ease_frac = 0.0
                tail_ease_frac = 1.0

            elevation_preparation = alloc(ElevationTransformPreparation)
            elevation_preparation.ready = False
            elevation_preparation.cache_valid = False

            def elevation_transform(interp_frac: float, elevation_frac: float) -> StageTransform:
                if not elevation_preparation.ready:
                    camera = current_layout_transform()
                    elevation_preparation.projection.prepare(camera)
                    head.prepare_elevation_transform(
                        camera, elevation_preparation.projection, elevation_preparation.head
                    )
                    tail.prepare_elevation_transform(
                        camera, elevation_preparation.projection, elevation_preparation.tail
                    )
                    elevation_preparation.ready = True
                return elevation_preparation.at(interp_frac, elevation_frac)

            def screen_transform(transform: StageTransform) -> StageScreenTransform:
                result = +StageScreenTransform
                use_stage_transform = False
                if shared_stage_transform and tail.stage_ref.index > 0 and tail.elevation == 0.0:
                    stage = tail.stage_ref.get()
                    if stage.props.has_transform():
                        result @= stage.visual_screen_transform
                        use_stage_transform = True
                if not use_stage_transform:
                    result @= transform.to_screen_transform()
                return result

            draw_connector(
                kind=self.kind,
                render_info=self.render_info,
                visibility_checked=True,
                animation_start_time=(
                    self.active_head.target_time
                    if self.active_head_ref.index > 0
                    else segment_head.active_head_ref.get().target_time
                    if segment_head.active_head_ref.index > 0
                    else segment_head.target_time
                ),
                visual_state=visual_state,
                ease_type=self.ease_type,
                head_lane=head_lane,
                head_size=head_size,
                head_visual_progress=head_visual_progress,
                head_target_time=head_target_time,
                head_ease_frac=head_ease_frac,
                tail_lane=tail.visual_lane,
                tail_size=tail.size,
                tail_visual_progress=tail_visual_progress,
                tail_target_time=tail.target_time,
                tail_ease_frac=tail_ease_frac,
                segment_head_target_time=segment_head.target_time,
                segment_head_lane=segment_head.lane,
                segment_head_alpha=segment_head.segment_alpha,
                segment_tail_target_time=segment_tail.target_time,
                segment_tail_alpha=segment_tail.segment_alpha,
                layer=segment_head.segment_layer,
                presentation=segment_head.segment_presentation,
                bypass_tail_target_time_check=segment_head.segment_through_judge_line,
                head_transform=head_transform,
                tail_transform=tail_transform,
                shared_transform=shared_stage_transform,
                screen_transform=screen_transform,
                head_note_alpha=head_note_alpha,
                tail_note_alpha=tail_note_alpha,
                head_mask=head_mask,
                tail_mask=tail_mask,
                ease_over_elevation=self.ease_over_elevation,
                same_stage=head.stage_ref.index == tail.stage_ref.index,
                unattached_endpoints=self.ease_over_elevation
                and not head_passed
                and not head.is_attached
                and not tail.is_attached,
                elevation_transform=elevation_transform,
                head_alpha_frac=head_alpha_frac,
                tail_alpha_frac=tail_alpha_frac,
            )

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
    next_trail_spawn_time: float = entity_memory()
    next_slot_spawn_time: float = entity_memory()
    last_effect_kind: ConnectorKind = entity_memory()
    sfx_active: bool = entity_memory()

    effect_pool_slot: int = entity_memory()
    cleanup_time: float = entity_memory()

    def initialize(self):
        self.effect_pool_slot = -1
        self.cleanup_time = self.active_tail.target_time
        self.segment_head_ref @= self.active_head_ref
        self.segment_cursor_time = -1e8
        self.next_trail_spawn_time = -1e8
        self.next_slot_spawn_time = -1e8
        Streams.connector_effect_kinds[self.active_head.index][-2] = ConnectorKind.NONE
        self.last_effect_kind = ConnectorKind.NONE
        self.sfx_active = False

    @property
    def tail_finished(self) -> bool:
        tail = self.active_tail
        return (
            tail.is_despawned
            or tail.pending_despawn
            or (not tail.is_scored and offset_adjusted_time() >= tail.target_time)
            or (tail.is_scored and offset_adjusted_time() - delta_time() > tail.target_time + note.JUDGMENT_LAST_TIME)
        )

    @callback(order=2)
    def update_sequential(self):
        if self.tail_finished or (Options.auto_sfx and time() >= self.cleanup_time):
            release_hold_particles(self.effect_pool_slot, self.active_head.index)
            self.effect_pool_slot = 0
        # Managers spawn during approach. Reserve only at the head and retry a full pool.
        elif self.effect_pool_slot <= 0 and self.active_head.target_time <= time() < self.cleanup_time:
            self.effect_pool_slot = reserve_hold_particles(
                self.active_head.index,
                get_connector_sfx_kind(self.active_head.segment_kind) == ConnectorKind.ACTIVE_CRITICAL,
                self.cleanup_time + note.JUDGMENT_LAST_TIME + delta_time(),
            )
        if len(input_manager.processed_touches()) == 0:
            self.update_hold_state()

    @callback(order=2)
    def touch(self):
        self.update_hold_state()

    def update_hold_state(self):
        tail_finished = self.tail_finished
        if tail_finished and self.effect_pool_slot > 0:
            release_hold_particles(self.effect_pool_slot, self.active_head.index)
            self.effect_pool_slot = 0
        head = self.active_head
        info = head.active_connector_info
        tail = self.active_tail
        t = offset_adjusted_time()
        kind = head.segment_kind
        frame = input_manager.InputState.frame
        has_input_bounds = info.input_frame == frame
        input_kind = info.input_kind if has_input_bounds else kind
        base_kind = get_connector_base_kind(input_kind)
        if base_kind == ConnectorKind.DAMAGE:
            info.in_release_grace = False
            if has_input_bounds and not tail_finished:
                self.accept_hold_input(input_kind, info.input_bounds, frame)
            if not has_input_bounds:
                info.is_active = info.is_damage_active(time())
            if not Options.auto_sfx:
                self.deactivate_sfx_if_needed(t)
            return
        # Expire before accepting another touch. Only actual input (including
        # a lift in bounds) may advance the frame used by connector ticks.
        continuing = info.is_active and frame - info.hold_input_frame <= HOLD_RELEASE_GRACE_FRAMES
        held = False
        if not tail_finished and tail.target_time > head.target_time:
            if has_input_bounds:
                held = self.accept_hold_input(input_kind, info.input_bounds, frame)
            elif info.head_judgment_frame > 0 and t < head.target_time:
                held = self.accept_hold_input(kind, head.hitbox.bounds, frame)
            elif (
                t >= tail.target_time
                and len(input_manager.processed_touches()) > 0
                and not is_fake_active_connector(kind)
                and t - tail.target_time < (get_note_window(head.kind, False).bad.end if head.is_scored else 5 / 60)
            ):
                bounds = note.compute_slide_input_bounds(
                    tail.connector_ease, tail, tail, t, get_connector_input_leniency(kind)
                )
                held = self.accept_hold_input(kind, bounds, frame)
        if held:
            info.hold_input_frame = frame
        info.in_release_grace = (
            not held
            and not tail_finished
            and base_kind in (ConnectorKind.ACTIVE_NORMAL, ConnectorKind.ACTIVE_CRITICAL)
            and info.hold_input_frame > 0
            and (continuing or info.hold_input_frame == frame)
        )
        info.is_active = held or info.in_release_grace
        if info.is_active and Options.connector_animation:
            info.animation_mix = connector_animation_mix(head.target_time)
        if info.is_active and not continuing:
            info.active_start_time = time()
        if not Options.auto_sfx:
            if info.is_active and is_sfx_connector(kind) and not group_hide_notes(head.timescale_group):
                self.activate_sfx_if_needed(kind, t)
            else:
                self.deactivate_sfx_if_needed(t)

    def accept_hold_input(self, kind: ConnectorKind, bounds: Quad, frame: int) -> bool:
        if is_fake_active_connector(kind):
            return True
        head = self.active_head
        start_frame = head.active_connector_info.head_judgment_frame
        if head.is_scored and start_frame == 0 and get_connector_base_kind(kind) != ConnectorKind.DAMAGE:
            return False
        touches = input_manager.processed_touches()
        ended = -1
        for index in range(len(touches) - 1, -1, -1):
            touch = touches[index]
            if bounds.contains_point(touch.position):
                if not touch.ended:
                    if ended >= 0:
                        input_manager.disallow_empty(touches[ended])
                    input_manager.disallow_empty(touch)
                    return True
                if ended < 0:
                    ended = index
        if ended >= 0:
            input_manager.disallow_empty(touches[ended])
            if get_connector_base_kind(kind) != ConnectorKind.DAMAGE:
                head.active_connector_info.hold_input_frame = frame
        return start_frame == frame

    def update_parallel(self):
        current_time = time()
        adj_time = offset_adjusted_time()

        connector_effect_kind_stream = Streams.connector_effect_kinds[self.active_head.index]
        if time() >= self.cleanup_time or (self.active_tail.is_scored and self.active_tail.is_despawned):
            destroy_looped_particle(self.circular_particle)
            destroy_looped_particle(self.linear_particle)
            connector_effect_kind_stream[adj_time] = ConnectorKind.NONE
            self.last_effect_kind = ConnectorKind.NONE
            if Options.auto_sfx or self.tail_finished:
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
            ) if info.is_active and self.effect_pool_slot > 0:
                replace = info.connector_kind != self.last_kind
                self.last_kind = info.connector_kind
                if self.visual_size <= 0:
                    destroy_looped_particle(self.circular_particle)
                    destroy_looped_particle(self.linear_particle)
                else:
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
                if self.last_effect_kind != info.connector_kind:
                    connector_effect_kind_stream[adj_time] = info.connector_kind
                    self.last_effect_kind = info.connector_kind
                trail_period = CONNECTOR_TRAIL_SPAWN_PERIOD / Options.effect_animation_speed
                if self.visual_size > 0 and current_time >= self.next_trail_spawn_time:
                    self.next_trail_spawn_time = max(
                        self.next_trail_spawn_time + trail_period,
                        current_time + trail_period / 2,
                    )
                    spawn_linear_connector_trail_particle(
                        cast(ActiveConnectorKind, info.connector_kind),
                        self.visual_lane,
                        self.visual_y_offset,
                        transform=head_transform,
                    )
                if self.visual_size > 0:
                    slot_period = CONNECTOR_SLOT_SPAWN_PERIOD / Options.effect_animation_speed
                    if current_time >= self.next_slot_spawn_time:
                        self.next_slot_spawn_time = max(
                            self.next_slot_spawn_time + slot_period,
                            current_time + slot_period / 2,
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
                destroy_looped_particle(self.circular_particle)
                destroy_looped_particle(self.linear_particle)
                if self.last_effect_kind != ConnectorKind.NONE:
                    connector_effect_kind_stream[adj_time] = ConnectorKind.NONE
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
                    held=True,
                    order_lane=self.active_head.lane - self.active_head.size,
                )
            case _:
                pass

    def activate_sfx_if_needed(self, kind: ConnectorKind, event_time: float):
        if self.sfx_active:
            return
        match get_connector_base_kind(kind):
            case (
                ConnectorKind.ACTIVE_NORMAL
                | ConnectorKind.ACTIVE_CRITICAL
                | ConnectorKind.FAKE_ACTIVE_NORMAL
                | ConnectorKind.FAKE_ACTIVE_CRITICAL
            ):
                times = activate_connector_sfx(
                    cast(ActiveConnectorKind, kind),
                    event_time,
                    self.active_head.target_time,
                    self.active_tail.target_time,
                    self.active_head.index,
                )
                self.write_sfx_times(times.active_time, times)
                self.sfx_active = True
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
                assert_never(kind)

    def deactivate_sfx_if_needed(self, event_time: float):
        if not self.sfx_active:
            return
        kind = get_connector_sfx_kind(self.active_head.segment_kind)
        owns_sound = connector_sfx_channel(kind).active_head_index == self.active_head.index
        times = deactivate_connector_sfx(
            event_time, self.active_head.target_time, self.active_tail.target_time, kind, self.active_head.index
        )
        if owns_sound:
            self.write_sfx_times(event_time, times)
        self.sfx_active = False

    def write_sfx_times(self, event_time: float, times: ConnectorSfxTimes):
        if get_connector_sfx_kind(self.active_head.segment_kind) == ConnectorKind.ACTIVE_CRITICAL:
            Streams.connector_critical_sfx_times[0][event_time] = times
        else:
            Streams.connector_normal_sfx_times[0][event_time] = times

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


class ConnectorSfxManager(PlayArchetype):
    name = archetype_names.CONNECTOR_SFX_MANAGER

    sfx: Array[LoopedEffectHandle, Dim[2]] = entity_memory()
    last_head: Array[int, Dim[2]] = entity_memory()

    def initialize(self):
        Streams.unified_connector_sfx = False
        Streams.connector_normal_sfx_times[0][-2] = inactive_connector_sfx_times()
        Streams.connector_critical_sfx_times[0][-2] = inactive_connector_sfx_times()

    def update_parallel(self):
        for i in range(2):
            kind = ConnectorKind.ACTIVE_NORMAL if i == 0 else ConnectorKind.ACTIVE_CRITICAL
            channel = connector_sfx_channel(kind)
            if current_connector_sfx_is_active(kind):
                update_connector_sfx(
                    self.sfx[i], cast(ActiveConnectorKind, kind), channel.active_head_index != self.last_head[i]
                )
                self.last_head[i] = channel.active_head_index
            else:
                destroy_looped_sfx(self.sfx[i])
                self.last_head[i] = 0


CONNECTOR_ARCHETYPES = (
    Connector,
    SlideManager,
    ConnectorSfxManager,
)
