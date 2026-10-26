import json
import tempfile
import unittest
from pathlib import Path

import translator


class FakeTranslator:
    def __init__(self, mapping=None, reorder=False):
        self.mapping = mapping or {}
        self.reorder = reorder
        self.calls = []

    def translate_lines(self, lines, target_code):
        self.calls.append((list(lines), target_code))
        out = []
        for line in lines:
            # Apply a simple deterministic "translation": prefix with target code.
            translated = self.mapping.get(line, f"[{target_code}]{line}")
            if self.reorder:
                # Simulate provider reordering markers: move first marker to end.
                import re

                markers = re.findall(r"I18NPH\d+X", translated)
                if len(markers) >= 2:
                    m = markers[0]
                    translated = translated.replace(m, "", 1) + m
            out.append(translated)
        return out


class TestMasking(unittest.TestCase):
    def test_mask_restore_roundtrip(self):
        src = "a %s b %d c %a d %% e @color@ f %bind:Гайд% g §a h ¨2a65bd i \ue000"
        masked, tokens = translator._mask(src)
        self.assertNotIn("%s", masked)
        restored = translator._unmask(masked, tokens)
        self.assertEqual(restored, src)

    def test_protected_tokens_list(self):
        src = "%s @color@ §a ¨ffffff \ue000"
        toks = translator.protected_tokens(src)
        self.assertIn("%s", toks)
        self.assertIn("@color@", toks)
        self.assertIn("§a", toks)
        self.assertIn("¨ffffff", toks)


class TestValidation(unittest.TestCase):
    def test_printf_sequence(self):
        self.assertEqual(translator.printf_sequence("a %s b %d%%"), ("%s", "%d", "%%"))
        self.assertEqual(translator.printf_sequence("no placeholders"), ())

    def test_is_valid_translation(self):
        self.assertTrue(translator.is_valid_translation("x %s y", "z %s w"))
        self.assertFalse(translator.is_valid_translation("x %s y", "z %d w"))
        self.assertFalse(translator.is_valid_translation("x %s y", ""))
        self.assertTrue(translator.is_valid_translation("", ""))


class TestTranslateUnit(unittest.TestCase):
    def test_placeholders_preserved(self):
        t = FakeTranslator()
        out = translator._translate_unit("Привет %s и %d", "en", t, {})
        self.assertEqual(translator.printf_sequence(out), ("%s", "%d"))

    def test_reorder_fallback_restores_order(self):
        t = FakeTranslator(reorder=True)
        out = translator._translate_unit("Привет %s и %d", "en", t, {})
        self.assertEqual(translator.printf_sequence(out), ("%s", "%d"))

    def test_multiline(self):
        t = FakeTranslator()
        out = translator._translate_unit("строка1 %s\nстрока2 %d", "en", t, {})
        self.assertEqual(out.count("\n"), 1)
        self.assertEqual(translator.printf_sequence(out), ("%s", "%d"))

    def test_empty(self):
        t = FakeTranslator()
        self.assertEqual(translator._translate_unit("", "en", t, {}), "")


class TestTranslateDocument(unittest.TestCase):
    def test_missing_filled_existing_preserved_obsolete_dropped(self):
        src = {"a": "Привет %s", "b": "Мир"}
        existing = {"a": "Hello %s", "obsolete": "old", "extra": "x"}
        t = FakeTranslator()
        doc = translator.translate_document(src, existing, "en", t, {})
        self.assertEqual(doc["a"], "Hello %s")
        self.assertIn("b", doc)
        self.assertNotIn("obsolete", doc)
        self.assertNotIn("extra", doc)

    def test_invalid_existing_retranslated(self):
        src = {"a": "Привет %s"}
        existing = {"a": "Hello %d"}  # wrong placeholder
        t = FakeTranslator()
        doc = translator.translate_document(src, existing, "en", t, {})
        self.assertEqual(translator.printf_sequence(doc["a"]), ("%s",))

    def test_nested_structure_preserved(self):
        src = {"x": {"y": "Привет %s", "z": "Мир"}}
        t = FakeTranslator()
        doc = translator.translate_document(src, None, "en", t, {})
        self.assertEqual(set(doc["x"].keys()), {"y", "z"})

    def test_plural_branches(self):
        src = {"point": {"one": "очко", "few": "очка", "many": "очков"}}
        t = FakeTranslator()
        doc = translator.translate_document(src, None, "en", t, {})
        self.assertEqual(set(doc["point"].keys()), {"one", "few", "many"})


class TestProcessRoot(unittest.TestCase):
    def test_writes_all_targets_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            mod = root / "alien"
            mod.mkdir()
            (mod / "ru_RU.json").write_text(
                json.dumps({"a": "Привет %s"}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            t = FakeTranslator()
            changed = translator.process_root(root, t, dry_run=False, verbose=False)
            self.assertEqual(changed, len(translator.TARGET_LOCALES))
            for loc in translator.TARGET_LOCALES:
                self.assertTrue((mod / f"{loc}.json").exists())
            # second run: no changes
            changed2 = translator.process_root(root, t, dry_run=False, verbose=False)
            self.assertEqual(changed2, 0)

    def test_dry_run_does_not_write(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            mod = root / "alien"
            mod.mkdir()
            (mod / "ru_RU.json").write_text(
                json.dumps({"a": "Привет %s"}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            t = FakeTranslator()
            changed = translator.process_root(root, t, dry_run=True, verbose=False)
            self.assertEqual(changed, len(translator.TARGET_LOCALES))
            self.assertEqual(list(mod.iterdir()), [mod / "ru_RU.json"])

    def test_deterministic_json(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            mod = root / "alien"
            mod.mkdir()
            (mod / "ru_RU.json").write_text(
                json.dumps({"a": "Привет %s"}, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
            t = FakeTranslator()
            translator.process_root(root, t, dry_run=False, verbose=False)
            text = (mod / "en_US.json").read_text(encoding="utf-8")
            self.assertTrue(text.endswith("\n"))
            parsed = json.loads(text)
            self.assertEqual(parsed, {"a": "[en]Привет %s"})


class TestCLI(unittest.TestCase):
    def test_unknown_target(self):
        import subprocess
        import sys

        r = subprocess.run(
            [sys.executable, str(Path(translator.__file__)), "--target", "xx"],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(r.returncode, 0)


if __name__ == "__main__":
    unittest.main()
