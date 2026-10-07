import unittest

from fleet import settings as fleet_settings
from messenger import team
from settings_fixture import sample


def settings_with(**changes):
    raw = sample()
    for agent in raw["agents"]:
        agent.update(changes.get(agent["id"], {}))
    return fleet_settings.validate(raw)


GOOD = {"lead": "frontier", "builders": ["local"], "piece_reviewer": "local",
        "final_reviewer": "frontier", "max_parallel": 3}


class ParseTests(unittest.TestCase):
    def test_a_good_team_parses(self):
        self.assertEqual(team.parse(GOOD), GOOD)

    def test_bad_shapes_name_their_field(self):
        cases = [({**GOOD, "builders": []}, "team.builders"),
                 ({**GOOD, "builders": ["a", "a"]}, "team.builders"),
                 ({**GOOD, "lead": "Not An Id"}, "team.lead"),
                 ({**GOOD, "max_parallel": 0}, "team.max_parallel"),
                 ({**GOOD, "max_parallel": True}, "team.max_parallel"),
                 ({k: v for k, v in GOOD.items() if k != "lead"}, "team"),
                 ("nope", "team")]
        for raw, field in cases:
            with self.subTest(raw=raw), self.assertRaises(team.TeamError) as caught:
                team.parse(raw)
            self.assertEqual(caught.exception.field, field)


class CheckTests(unittest.TestCase):
    def test_a_team_of_active_direct_agents_passes(self):
        self.assertEqual(team.check(GOOD, settings_with()), [])

    def test_archived_missing_and_ticket_only_agents_are_named(self):
        settings = settings_with(local={"archived": True})
        problems = team.check({**GOOD, "final_reviewer": "ghost"}, settings)
        self.assertIn(("team.builders.0", "Forge is archived"), problems)
        self.assertIn(("team.piece_reviewer", "Forge is archived"), problems)
        self.assertIn(("team.final_reviewer", "no agent ghost"), problems)

    def test_effective_parallel_never_exceeds_the_fleet_limit(self):
        self.assertEqual(team.effective_parallel(GOOD, 2), 2)
        self.assertEqual(team.effective_parallel(GOOD, 10), 3)


class OrderTests(unittest.TestCase):
    def test_builders_are_ordered_cheapest_first_keeping_the_owner_order_within_a_tier(self):
        settings = settings_with()
        order = team.builder_order({**GOOD, "builders": ["frontier", "claude", "local", "codex"]}, settings)
        self.assertEqual([b["agent"] for b in order], ["local", "claude", "codex", "frontier"])
        self.assertEqual(order[0]["tier"], "local")
        self.assertEqual(order[0]["name"], "Forge")

    def test_builders_that_take_no_direct_tasks_are_left_out(self):
        settings = settings_with(codex={"modes": ["tickets"]}, claude={"archived": True})
        order = team.builder_order({**GOOD, "builders": ["local", "codex", "claude"]}, settings)
        self.assertEqual([b["agent"] for b in order], ["local"])


class ReviewerTests(unittest.TestCase):
    PAIRS = (("qwen", "gpt-oss"), ("gpt-oss", "qwen"))

    def test_different_models_keep_the_chosen_reviewer(self):
        self.assertIsNone(team.reviewer_engine("qwen", "gpt-oss", self.PAIRS, "http://l/v1"))

    def test_same_model_swaps_to_the_paired_model_on_the_local_endpoint(self):
        swapped = team.reviewer_engine("qwen", "qwen", self.PAIRS, "http://l/v1")
        self.assertEqual((swapped.runtime, swapped.provider, swapped.model, swapped.endpoint),
                         ("opencode", "local", "gpt-oss", "http://l/v1"))

    def test_unpaired_model_takes_the_first_different_model_in_the_map(self):
        swapped = team.reviewer_engine("mistral", "mistral", self.PAIRS, "http://l/v1")
        self.assertEqual(swapped.model, "qwen")

    def test_no_alternative_means_no_swap(self):
        self.assertIsNone(team.reviewer_engine("qwen", "qwen", (), "http://l/v1"))
