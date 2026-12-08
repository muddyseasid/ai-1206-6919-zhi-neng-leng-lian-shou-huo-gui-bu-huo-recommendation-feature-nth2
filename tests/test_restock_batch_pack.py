import unittest

from cold_vending_feats.restock_batch_pack import (
    CabinetShelfInput,
    RestockBatchPacker,
    masked_shifted_softmax,
)


class TestRestockBatchPack(unittest.TestCase):
    def setUp(self) -> None:
        self.packer = RestockBatchPacker(pad_sentinel_value=0.0)

    def test_batch_invariance_single_vs_padded_batch(self) -> None:
        cab_short = CabinetShelfInput(
            cabinet_id="00419",
            shelf_rows=((1.2, -0.5, 0.3),),
            slot_urgency_logits=(2.4,),
            probe_confidence=1.0,
            temp_deviation_c=0.4,
        )
        cab_long = CabinetShelfInput(
            cabinet_id="00715",
            shelf_rows=(
                (0.5, 0.2, -0.1),
                (-0.3, 1.1, 0.4),
                (1.9, -0.8, 0.7),
                (-1.1, 0.4, -0.2),
            ),
            slot_urgency_logits=(1.1, 0.4, 2.8, -0.2),
            probe_confidence=0.78,
            temp_deviation_c=1.2,
        )
        max_diff = self.packer.max_single_vs_batch_diff([cab_short, cab_long])
        self.assertLess(max_diff, 1e-6)

    def test_extreme_logits_masked_softmax_stable(self) -> None:
        weights = masked_shifted_softmax((500.0, 498.0, -9999.0, 9999.0), (1, 1, 0, 0))
        self.assertAlmostEqual(weights[0] + weights[1], 1.0, places=9)
        self.assertEqual(weights[2], 0.0)
        self.assertEqual(weights[3], 0.0)

    def test_explicit_pad_to_slots_does_not_alter_pooled_vectors(self) -> None:
        cab = CabinetShelfInput(
            cabinet_id="00082",
            shelf_rows=((0.7, 0.3), (-0.4, 0.9)),
            slot_urgency_logits=(1.5, 0.8),
            probe_confidence=0.52,
            temp_deviation_c=-0.3,
        )
        tight = self.packer.pack_batch([cab])
        wide = self.packer.pack_batch([cab], pad_to_slots=8)
        self.assertEqual(wide.max_slots, 8)
        self.assertEqual(tight.pooled_cabinet_vectors[0], wide.pooled_cabinet_vectors[0])
        self.assertEqual(tight.cabinet_urgency_scores[0], wide.cabinet_urgency_scores[0])
        self.assertEqual(sum(wide.shelf_mask[0]), 2)

    def test_empty_batch_returns_safe_diagnostics(self) -> None:
        empty = self.packer.pack_batch([])
        self.assertEqual(empty.batch_size, 0)
        self.assertEqual(empty.diagnostic_codes, ("EMPTY_BATCH",))

    def test_empty_shelves_cabinet_handled_safely(self) -> None:
        cab_empty = CabinetShelfInput("00100", (), (), 1.0, 0.0)
        cab_valid = CabinetShelfInput("00101", ((1.0, 2.0),), (1.0,), 1.0, 0.0)
        packed = self.packer.pack_batch([cab_empty, cab_valid])
        self.assertEqual(packed.cabinet_urgency_scores[0], 0.0)
        self.assertEqual(packed.pooled_cabinet_vectors[0], (0.0, 0.0))
        self.assertIn("EMPTY_SHELVES:00100", packed.diagnostic_codes)

    def test_inconsistent_feature_width_raises(self) -> None:
        c1 = CabinetShelfInput("00419", ((1.0, 2.0),), (0.5,), 1.0, 0.0)
        c2 = CabinetShelfInput("00420", ((1.0, 2.0, 3.0),), (0.5,), 1.0, 0.0)
        with self.assertRaises(ValueError):
            self.packer.pack_batch([c1, c2])
