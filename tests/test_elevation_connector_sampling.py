"""Same-beat connectors between stages sample projected edges only where the geometry bends."""

import unittest
from itertools import pairwise
from math import ceil

from sonolus.script.array import Dim
from sonolus.script.containers import VarArray
from sonolus.script.debug import simulation_context

from sekai.lib.connector import elevation_connector_fracs
from sekai.lib.ease import EaseType
from sekai.lib.layout import (
    DynamicLayout,
    ElevationTransformPreparation,
    Layout,
    StageTransformParams,
    blend_stage_transform,
    current_layout_transform,
    identity_stage_transform,
)


class ElevationConnectorSamplingTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(simulation_context())
        DynamicLayout.progress_start = 0
        DynamicLayout.progress_cutoff = 1.1
        DynamicLayout.t = 0.7
        DynamicLayout.w_scale = 0.12
        DynamicLayout.h_scale = -1.4
        DynamicLayout.stage_tilt = 1
        DynamicLayout.size_zoom = 1
        DynamicLayout.rotate = 0
        DynamicLayout.rotate_sin = 0
        DynamicLayout.rotate_cos = 1

    def test_shared_stage_samples_each_height_without_blending_equal_transforms(self):
        Layout.field_h = 2
        camera = current_layout_transform()
        for shifted, attached in ((False, False), (True, False), (False, True)):
            prep = +ElevationTransformPreparation
            prep.projection.prepare(camera)
            params = +StageTransformParams
            params.stage_rotate = 0.25
            prep.head.head.prepare(camera, params, prep.projection)
            params.x_lane_translate = 1 if shifted else 0
            prep.tail.head.prepare(camera, params, prep.projection)
            prep.head.effective_elevation = 5.5
            prep.tail.effective_elevation = 5.75
            prep.tail.attached = attached
            if attached:
                prep.tail.tail.prepare(camera, params, prep.projection)
                prep.tail.frac = 0.5
            for frac in (0.0, 0.5, 1.0, 0.5):
                height = 5.5 + frac * 0.25
                expected = blend_stage_transform(
                    prep.head.at(prep.projection, height), prep.tail.at(prep.projection, height), frac
                )
                assert prep.at(frac, frac) == expected
                assert prep.single_stage == (not shifted and not attached)

    def sample(self, minimum_detail: float) -> tuple[list[float], int]:
        head = identity_stage_transform()
        tail = identity_stage_transform()
        # A bar between a fixed stage and a translated stage is a straight line.
        tail.ty = -0.2
        calls = 0

        def elevation_transform(interp_frac, elevation_frac):
            nonlocal calls
            calls += 1
            return blend_stage_transform(head, tail, interp_frac)

        result = VarArray[float, Dim[128]].new()
        elevation_connector_fracs(
            result,
            EaseType.LINEAR,
            0.0,
            1.0,
            0.0,
            1.0,
            0.9,
            0.9,
            0.0,
            0.5,
            0.0,
            0.5,
            0.0,
            1.0,
            0.0,
            1.0,
            elevation_transform,
            1.0,
            -1.0,
            minimum_detail,
        )
        return [result[i] for i in range(len(result))], calls

    def test_straight_bar_is_one_span(self):
        fracs, calls = self.sample(0.0)
        assert fracs == [1.0]
        assert calls == 5

    def test_alpha_gradient_splits_without_extra_samples(self):
        detail = 29.5
        fracs, calls = self.sample(detail)
        assert len(fracs) == ceil(detail)
        assert fracs[-1] == 1.0
        assert all(b > a for a, b in pairwise(fracs))
        steps = [b - a for a, b in pairwise([0.0, *fracs])]
        assert max(steps) * detail <= 1 + 1e-9
        # Bisection to the alpha detail sampled the edges over a hundred times.
        assert calls == 5


if __name__ == "__main__":
    unittest.main()
