import json
import os
import tempfile
import unittest

from triggers import load_triggers, match_trigger


class MatchTest(unittest.TestCase):
    def setUp(self):
        self.triggers = [
            {"patterns": ["моза говно"], "replies": ["ответ 1", "ответ 2"]},
            {"patterns": ["спам", "флуд"], "replies": ["тише"]},
        ]

    def test_case_and_whitespace(self):
        self.assertEqual(match_trigger(self.triggers, "МОЗА ГОВНО!!!"), 0)
        self.assertEqual(match_trigger(self.triggers, "моза   говно"), 0)

    def test_stem_covers_forms_and_yo(self):
        triggers = [{"patterns": ["моза говн"], "replies": ["а"]}]
        self.assertEqual(match_trigger(triggers, "моза говнё"), 0)
        self.assertEqual(match_trigger(triggers, "моза говна"), 0)
        yo = [{"patterns": ["ёлка"], "replies": ["а"]}]
        self.assertEqual(match_trigger(yo, "елка"), 0)

    def test_word_order_and_extra_words(self):
        self.assertEqual(match_trigger(self.triggers, "говно эта ваша моза"), 0)
        self.assertEqual(match_trigger(self.triggers, "моза — полное говно"), 0)

    def test_second_trigger(self):
        self.assertEqual(match_trigger(self.triggers, "хватит флудить"), 1)

    def test_no_match(self):
        self.assertIsNone(match_trigger(self.triggers, "моза топ"))
        self.assertIsNone(match_trigger(self.triggers, ""))
        self.assertIsNone(match_trigger([], "моза говно"))

    def test_first_match_wins(self):
        self.assertEqual(match_trigger(self.triggers, "моза говно и спам"), 0)


class LoadTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.tmp.name, "triggers.json")

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, content):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write(content)

    def test_missing_file(self):
        self.assertEqual(load_triggers(self.path), [])

    def test_broken_json(self):
        self.write("{не json")
        self.assertEqual(load_triggers(self.path), [])

    def test_valid(self):
        self.write(json.dumps([{"patterns": ["Моза говно"], "replies": ["а", "б"]}], ensure_ascii=False))
        triggers = load_triggers(self.path)
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["patterns"], ["моза говно"])
        self.assertEqual(triggers[0]["replies"], ["а", "б"])

    def test_invalid_entries_skipped(self):
        self.write(json.dumps([
            {"patterns": [], "replies": ["а"]},
            {"patterns": ["х"], "replies": []},
            {"patterns": ["ок"], "replies": ["да"]},
            "мусор",
        ]))
        triggers = load_triggers(self.path)
        self.assertEqual(len(triggers), 1)
        self.assertEqual(triggers[0]["patterns"], ["ок"])


if __name__ == "__main__":
    unittest.main()