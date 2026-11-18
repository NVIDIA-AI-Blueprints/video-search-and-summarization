# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
import json
from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collect_fusion_plans import parse_plan


class FusionPlanParserTests(unittest.TestCase):
    def test_omitted_optional_evidence_is_empty(self):
        plan = parse_plan(json.dumps({"person_subject": True, "attributes": ["arms crossed"], "relations": ["beside a pole"], "appearance_weight": .5, "event_weight": .5}))
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["attributes"], ["arms crossed"])

    def test_nonperson_colours_cannot_become_clothing(self):
        plan = parse_plan(json.dumps({"person_subject": False, "attributes": ["orange fire"], "actions": [], "relations": [], "appearance_weight": 1, "event_weight": 0}))
        self.assertEqual(plan["attributes"], [])
        self.assertEqual((plan["appearance_weight"], plan["event_weight"]), (0, 1))

    def test_invalid_evidence_is_not_silently_invented(self):
        with self.assertRaises(ValueError):
            parse_plan(json.dumps({"person_subject": True, "attributes": {"blue": "shirt"}, "appearance_weight": .5, "event_weight": .5}))


if __name__ == "__main__":
    unittest.main()
