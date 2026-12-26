import unittest
from itertools import product
from unittest.mock import patch

from sonolus.script.debug import simulation_context

from sekai.lib import particle, skin
from sekai.lib.options import Version


class ResourceVersionTests(unittest.TestCase):
    def test_short_markers_override_legacy_markers(self):
        with simulation_context():
            for base, resource, lookup in (
                (
                    skin.BaseSkin,
                    skin.UIChecker(v1=skin.BaseSkin.v1, v3=skin.BaseSkin.v3),
                    "sonolus.script.sprite._has_skin_sprite",
                ),
                (
                    particle.BaseParticles,
                    particle.UIChecker(v1=particle.BaseParticles.v1, v3=particle.BaseParticles.v3),
                    "sonolus.script.particle._has_particle_effect",
                ),
            ):
                markers = [base.short_v1, base.short_v3, base.v1, base.v3]
                for flags in product((False, True), repeat=4):
                    present = {marker.id for marker, enabled in zip(markers, flags, strict=True) if enabled}
                    short_v1, short_v3, legacy_v1, _ = flags
                    use_v1 = short_v1 if short_v1 or short_v3 else legacy_v1
                    with self.subTest(lookup=lookup, flags=flags), patch(lookup, side_effect=present.__contains__):
                        assert resource.check == (Version.v1 if use_v1 else Version.v3)
