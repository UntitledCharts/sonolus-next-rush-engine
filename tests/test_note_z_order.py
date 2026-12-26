import unittest
from struct import pack, unpack
from unittest.mock import patch

from sekai.lib import layer, note
from sekai.lib.note import NoteKind


def f32(value):
    return unpack("<f", pack("<f", value))[0]


def key(kind, time, lane, *, held=False, icon=False, offset=0):
    z = layer.get_note_z(
        layer.layers.note_tick if icon else layer.layers.note_body,
        f32(time),
        lane,
        note.note_family_order(kind) + offset,
        held=held,
        icon=icon,
    )
    return tuple(map(f32, z.tuple))


class NoteZOrderTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(layer.runtime, "is_preview", return_value=False))

    def test_trace_order_on_extended_lanes_and_hold_endpoints(self):
        for prefix in ("NORM_", "CRIT_"):
            for position in ("", "HEAD_", "TAIL_"):
                kinds = [NoteKind[prefix + position + name] for name in ("TRACE", "TRACE_FLICK", "TAP")]
                for held in (False, True):
                    for lane in (-128, -32, 0, 6, 12, 17, 32, 64, 128, 134):
                        keys = [
                            key(kind, 180, lane, held=held, icon=icon, offset=offset)
                            for icon in (False, True)
                            for kind in kinds
                            for offset in range(12)
                        ]
                        assert keys == sorted(set(keys))
                        adjacent = key(kinds[0], 180, lane + (0.5 if held else -0.5), held=held)
                        assert keys[35] < adjacent

    def test_same_lane_icon_wins_at_100ms_and_loses_after(self):
        for t in (0, 62.4, 74.2, 74.5, 120.25, 180.25, 300, 600, 3600):
            for held in (False, True):
                body = key(NoteKind.NORM_TAP, t, 32, held=held)
                sign = -1 if held else 1
                for kind in (NoteKind.CRIT_TRACE, NoteKind.NORM_TRACE_FLICK, NoteKind.NORM_TAIL_TRACE):
                    before, at, after = [
                        key(kind, t + sign * delta, 32, held=held, icon=True) for delta in (0.099, 0.100, 0.101)
                    ]
                    assert before > at > body > after
                    assert at[:3] == body[:3]

    def test_preview_keeps_separate_body_layers(self):
        with (
            patch.object(note, "is_preview", return_value=True),
            patch.object(layer.runtime, "is_preview", return_value=True),
        ):
            for kind in (NoteKind.NORM_HEAD_TRACE, NoteKind.CRIT_TAIL_TRACE_FLICK, NoteKind.DAMAGE):
                assert note.get_note_body_layer(kind).sublayer == 0
            assert note.get_note_body_layer(NoteKind.NORM_TAP).sublayer == 1
