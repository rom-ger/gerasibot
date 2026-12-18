import re
import unicodedata
import unittest

from gerasibot.haiku import CHORES_NEGATIVE, CHORES_POSITIVE, SCHOOL_NEGATIVE, SCHOOL_POSITIVE


class HaikuTests(unittest.TestCase):
    def test_four_collections_of_unique_three_line_poems(self):
        seen = set()
        for poems in (CHORES_POSITIVE, CHORES_NEGATIVE, SCHOOL_POSITIVE, SCHOOL_NEGATIVE):
            self.assertEqual(len(poems), 125)
            for poem in poems:
                with self.subTest(poem=poem):
                    lines = poem.lower().splitlines()
                    for line in lines:
                        verse, _, emoji = line.rpartition(" ")
                        self.assertTrue(verse)
                        symbol = emoji.removesuffix("\ufe0f")
                        self.assertEqual(len(symbol), 1)
                        self.assertEqual(unicodedata.category(symbol), "So")
                        self.assertFalse(any(unicodedata.category(c) == "So" for c in verse))
                    syllables = [len(re.findall("[аеёиоуыэюя]", line)) for line in lines]
                    self.assertEqual(syllables, [5, 7, 5])
                    self.assertEqual(poem, "\n".join(line.strip() for line in poem.splitlines()))
                    self.assertNotRegex(poem, "[<>&]")
                    self.assertLessEqual(len(poem) + 2, 100)
                    key = " ".join(re.findall("[а-яё]+", poem.lower().replace("ё", "е")))
                    self.assertNotIn(key, seen)
                    seen.add(key)
        self.assertEqual(len(seen), 500)
