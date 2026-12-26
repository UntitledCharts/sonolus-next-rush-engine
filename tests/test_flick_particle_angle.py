import unittest

from sekai.lib.layout import FlickDirection
from sekai.lib.note import NoteKind, flick_particle_angle
from sekai.lib.options import Version


class FlickParticleAngleTests(unittest.TestCase):
    def test_all_flick_variants(self):
        signs = {
            FlickDirection.UP_OMNI: 0,
            FlickDirection.DOWN_OMNI: 0,
            FlickDirection.UP_LEFT: 1,
            FlickDirection.DOWN_RIGHT: 1,
            FlickDirection.UP_RIGHT: -1,
            FlickDirection.DOWN_LEFT: -1,
        }
        for kind in NoteKind:
            if not kind.name.endswith("_FLICK"):
                continue
            for direction, sign in signs.items():
                with self.subTest(kind=kind, direction=direction):
                    v1 = 40 if kind.name.startswith("CRIT_") else 15
                    assert flick_particle_angle(kind, direction, Version.v1) == sign * v1
                    assert flick_particle_angle(kind, direction, Version.v3) == sign * 22.5
