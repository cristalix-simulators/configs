import tempfile
import unittest
from pathlib import Path

import format as fmt


class TestEmDashRule(unittest.TestCase):
    def test_replaces_em_dash_in_inline_value(self):
        self.assertEqual(fmt.format_text("text: привет — мир\n"), "text: привет - мир\n")

    def test_replaces_em_dash_in_block_scalar(self):
        src = "explanation: >-\n  один — два\n"
        self.assertEqual(fmt.format_text(src), "explanation: >-\n  один - два\n")

    def test_replaces_all_em_dashes_on_a_line(self):
        self.assertEqual(fmt.format_text("a: x—y—z\n"), "a: x-y-z\n")


class TestYoRule(unittest.TestCase):
    def test_replaces_yo_inline_value(self):
        self.assertEqual(fmt.format_text("text: ёлка\n"), "text: елка\n")

    def test_replaces_all_yo_on_a_line(self):
        self.assertEqual(fmt.format_text("text: начнёт ёжик\n"), "text: начнет ежик\n")

    def test_replaces_uppercase_yo(self):
        self.assertEqual(fmt.format_text("text: Ёлка\n"), "text: Елка\n")

    def test_replaces_yo_in_block_scalar(self):
        src = "explanation: >-\n  начнёт и всё.\n"
        self.assertEqual(fmt.format_text(src), "explanation: >-\n  начнет и все\n")

    def test_replaces_yo_in_quoted_value(self):
        self.assertEqual(fmt.format_text("title: 'Ёлка'\n"), "title: 'Елка'\n")

    def test_replaces_yo_in_comment(self):
        self.assertEqual(fmt.format_text("# Комментарий про ёж.\n"), "# Комментарий про еж.\n")

    def test_keeps_value_without_yo(self):
        src = "id: introduction\nkey: guide-0\n"
        self.assertEqual(fmt.format_text(src), src)


class TestTrailingPeriodRule(unittest.TestCase):
    def test_strips_trailing_period_inline(self):
        self.assertEqual(fmt.format_text("description: Текст.\n"), "description: Текст\n")

    def test_strips_run_of_trailing_periods(self):
        self.assertEqual(fmt.format_text("description: Текст...\n"), "description: Текст\n")

    def test_strips_trailing_period_before_trailing_color_code(self):
        self.assertEqual(fmt.format_text("- Купи §aяйцо§7.\n"), "- Купи §aяйцо§7\n")

    def test_strips_trailing_period_in_list_item(self):
        self.assertEqual(fmt.format_text("- Привет мир.\n"), "- Привет мир\n")

    def test_strips_trailing_period_in_list_item_mapping(self):
        self.assertEqual(fmt.format_text("- text: Далее.\n"), "- text: Далее\n")

    def test_keeps_value_without_trailing_period(self):
        src = "id: introduction\nkey: guide-0\n"
        self.assertEqual(fmt.format_text(src), src)

    def test_does_not_touch_comment_line(self):
        self.assertEqual(fmt.format_text("# Комментарий.\n"), "# Комментарий.\n")

    def test_does_not_touch_pure_numeric_value(self):
        self.assertEqual(fmt.format_text("value: 1.\n"), "value: 1.\n")

    def test_preserves_trailing_whitespace(self):
        self.assertEqual(fmt.format_text("description: Текст. \n"), "description: Текст \n")

    def test_single_quoted_value(self):
        self.assertEqual(fmt.format_text("title: 'Текст.'\n"), "title: 'Текст'\n")

    def test_double_quoted_value(self):
        self.assertEqual(fmt.format_text('title: "Текст."\n'), 'title: "Текст"\n')

    def test_quoted_value_without_period_untouched(self):
        src = 'worldName: \'2\'\n'
        self.assertEqual(fmt.format_text(src), src)


class TestBlockScalars(unittest.TestCase):
    def test_strips_period_on_last_content_line(self):
        src = "description: >-\n  Первое\n  Второе.\n"
        self.assertEqual(fmt.format_text(src), "description: >-\n  Первое\n  Второе\n")

    def test_preserves_internal_period_on_non_last_line(self):
        src = "description: >-\n  Первое предложение.\n  Второе предложение\n"
        self.assertEqual(fmt.format_text(src), src)

    def test_literal_block_last_line(self):
        src = "description: |-\n  Текст.\n"
        self.assertEqual(fmt.format_text(src), "description: |-\n  Текст\n")

    def test_block_with_blank_line_inside(self):
        src = "customName: >-\n  ВЕРДАН\n\n  Гид.\n"
        self.assertEqual(fmt.format_text(src), "customName: >-\n  ВЕРДАН\n\n  Гид\n")

    def test_block_ends_at_same_indent_key(self):
        src = (
            "resource:\n"
            "  description: >-\n"
            "    Текст.\n"
            "  name: money\n"
        )
        self.assertEqual(
            fmt.format_text(src),
            "resource:\n  description: >-\n    Текст\n  name: money\n",
        )


class TestStructurePreservation(unittest.TestCase):
    def test_preserves_anchors_and_merge_keys(self):
        src = (
            "- &npc-guide\n"
            "  location: guide-0-npc0\n"
            "  customName: Вердан.\n"
            "- <<: *npc-guide\n"
            "  key: guide-1\n"
        )
        expected = (
            "- &npc-guide\n"
            "  location: guide-0-npc0\n"
            "  customName: Вердан\n"
            "- <<: *npc-guide\n"
            "  key: guide-1\n"
        )
        self.assertEqual(fmt.format_text(src), expected)

    def test_comment_containing_colon_is_untouched(self):
        src = "  # test: a comment.\n"
        self.assertEqual(fmt.format_text(src), src)


class TestIdempotency(unittest.TestCase):
    def test_format_is_idempotent(self):
        src = (
            "a: привет — мир.\n"
            "b: >-\n"
            "  один.\n"
            "  два.\n"
            "- text: Далее.\n"
        )
        once = fmt.format_text(src)
        self.assertEqual(fmt.format_text(once), once)


class TestFileDiscovery(unittest.TestCase):
    def test_iter_target_files_filters_dirs_and_extensions(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "alien").mkdir()
            (root / "alien" / "a.yml").write_text("x: 1\n", encoding="utf-8")
            (root / "alien" / "b.yaml").write_text("x: 1\n", encoding="utf-8")
            (root / "alien" / "c.txt").write_text("x: 1\n", encoding="utf-8")
            for sub in ("docs", "schemas", ".idea", ".git"):
                (root / sub).mkdir()
                (root / sub / "x.yml").write_text("x: 1\n", encoding="utf-8")

            found = {p.relative_to(root).as_posix() for p in fmt.iter_target_files(root)}

        self.assertEqual(found, {"alien/a.yml", "alien/b.yaml"})

    def test_format_file_returns_true_then_false(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.yml"
            p.write_text("text: привет.\n", encoding="utf-8")

            self.assertTrue(fmt.format_file(p))
            self.assertEqual(p.read_text(encoding="utf-8"), "text: привет\n")
            self.assertFalse(fmt.format_file(p))

    def test_format_file_preserves_utf8_content(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.yml"
            p.write_text("displayName: Вердан\n", encoding="utf-8")
            self.assertFalse(fmt.format_file(p))
            self.assertEqual(p.read_text(encoding="utf-8"), "displayName: Вердан\n")


class TestMain(unittest.TestCase):
    def test_main_skips_non_yaml_explicit_file(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "code.py"
            p.write_text("key: value.\n", encoding="utf-8")
            self.assertEqual(fmt.main([str(p)]), 0)
            self.assertEqual(p.read_text(encoding="utf-8"), "key: value.\n")


if __name__ == "__main__":
    unittest.main()
