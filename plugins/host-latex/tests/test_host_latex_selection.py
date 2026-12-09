"""Document inputs selected for the host compiler's temporary project."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from test_host_latex import call, server, stdio
from test_host_latex_projects import fingerprint, write_files


class SelectionTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "project"
        self.staging = self.root.parent / "staging"
        self.staging.mkdir()

    def test_brackets_in_graphics_options_do_not_hide_the_filename(self):
        source = Path("main.tex")
        write_files(self.root, {"figure.png": b"figure", "after.tex": b"after"})
        options = (
            "[alt={a]b}]",
            "[alt={{a[b}}]",
            "[alt={a% } ] ignored in this comment\n]b}]",
            r"[alt={\{a\}b]c}]",
        )
        for option in options:
            with self.subTest(option=option):
                manuscript = r"\includegraphics" + option + r"{figure.png}\input{after}"
                (self.root / source).write_text(manuscript, encoding="utf-8")
                files, edits, incomplete = server.referenced_inputs(
                    self.root, source, Path("."), self.root / source)
                self.assertEqual(set(files), {Path("figure.png"), Path("after.tex")})
                self.assertEqual(edits, [])
                self.assertFalse(incomplete)

    def test_graphics_directory_from_separate_preamble_reaches_chapter(self):
        figures = (self.root / "figures").as_posix()
        write_files(self.root, {
            "paper/main.tex": br"\input{preamble}\input{text}",
            "paper/preamble.tex": (r"\graphicspath{{" + figures + "/}}").encode(),
            "paper/text.tex": br"\includegraphics{plot}",
            "figures/plot.pdf": b"used",
            "figures/other.pdf": b"unused",
        })
        server.snapshot_project(self.root, self.staging, [], Path("paper/main.tex"), Path("paper"))
        self.assertEqual((self.staging / "figures/plot.pdf").read_bytes(), b"used")
        self.assertFalse((self.staging / "figures/other.pdf").exists())
        self.assertEqual((self.staging / "paper/preamble.tex").read_bytes(), br"\graphicspath{{../figures/}}")

    def test_includeonly_selects_the_right_chapter_when_basenames_match(self):
        first = (self.root / "first/chapter").as_posix()
        second = (self.root / "second/chapter").as_posix()
        manuscript = (rf"\includeonly{{{second}.tex}}" + "\n" + r"\begin{document}" + "\n" +
                      rf"\include{{{first}}}" + "\n" + rf"\include{{{second}}}").encode()
        write_files(self.root, {
            "paper/main.tex": manuscript,
            "first/chapter.tex": br"\includegraphics{first-figure}\includegraphics{shared}",
            "first/chapter.aux": br"\newlabel{saved}{{7}{1}{}{}{}}",
            "second/chapter.tex": br"\includegraphics{second-figure}\includegraphics{shared}",
            "paper/first-figure.png": b"skipped", "paper/second-figure.png": b"selected",
            "paper/shared.png": b"shared",
        })
        server.snapshot_project(self.root, self.staging, [], Path("paper/main.tex"), Path("paper"))
        working = self.staging / "paper"
        staged = (working / "main.tex").read_text(encoding="utf-8")
        first_alias, second_alias = re.findall(r"\\include\{([^}]+)\}", staged)
        self.assertNotEqual(first_alias, second_alias)
        self.assertEqual(re.findall(r"\\includeonly\{([^}]+)\}", staged), [second_alias])
        for alias in (first_alias, second_alias):
            self.assertFalse(Path(alias).is_absolute())
            self.assertNotIn("..", Path(alias).parts)
        self.assertFalse((self.staging / "first/chapter.tex").exists())
        self.assertFalse((working / "first-figure.png").exists())
        self.assertFalse((working / (first_alias + ".tex")).exists())
        self.assertTrue((working / (first_alias + ".aux")).is_file())
        self.assertTrue((self.staging / "second/chapter.tex").is_file())
        self.assertIn("../second/chapter.tex", (working / (second_alias + ".tex")).read_text(encoding="utf-8"))
        self.assertTrue((working / "second-figure.png").is_file())
        self.assertTrue((working / "shared.png").is_file())
        self.assertEqual((self.root / "paper/main.tex").read_bytes(), manuscript)

    def test_literal_empty_and_dynamic_chapter_lists(self):
        cases = [
            (r"\includeonly{a.tex,c}", {"a", "c"}),
            (r"\input{selection}", {"a", "c"}),
            (r"\includeonly{}", set()),
            # A macro or conditional can choose a chapter at compile time.
            (r"\includeonly{\chapters}", {"a", "b", "c"}),
            (r"\ifdefined\DraftChapter\includeonly{a}\fi", {"a", "b", "c"}),
            (r"\includeonly{a}\input{\otherPreamble}", {"a", "b", "c"}),
        ]
        write_files(self.root, {name + ".tex": name.encode() for name in ("a", "b", "c")})
        write_files(self.root, {"selection.tex": br"\includeonly{a.tex,c}", "main.aux": br"\relax",
                                "b.aux": br"\newlabel{prior}{{3}{1}{}{}{}}"})
        for index, (selection, expected) in enumerate(cases):
            with self.subTest(selection=selection):
                document = selection + "\n" + r"\begin{document}\include{a}\include{b}\include{c}\end{document}"
                (self.root / "main.tex").write_text(document, encoding="utf-8")
                stage = self.staging / str(index)
                stage.mkdir()
                server.snapshot_project(self.root, stage, [], Path("main.tex"), Path("."))
                self.assertEqual({name for name in ("a", "b", "c") if (stage / (name + ".tex")).is_file()}, expected)
                if "b" not in expected:
                    self.assertEqual((stage / "b.aux").read_bytes(), (self.root / "b.aux").read_bytes())
                    self.assertEqual((stage / "main.aux").read_bytes(), br"\relax")

    def test_skipped_aux_and_explicit_inputs_are_kept_independently(self):
        aux = br"\newlabel{prior}{{3}{1}{}{}{}}"
        write_files(self.root, {
            "main.tex": (br"\includeonly{active}\begin{document}\include{active}\include{previous}"
                         br"\include{missing-aux}\include{extra}\end{document}"),
            "active.tex": b"Active", "previous.aux": aux, "missing-aux.tex": b"Not needed",
            "extra.tex": br"\input{extra-data}", "extra-data.tex": b"Explicit chapter input",
        })
        server.snapshot_project(self.root, self.staging, [Path("extra.tex")], Path("main.tex"), Path("."))
        self.assertTrue((self.staging / "previous.aux").is_file())
        self.assertEqual((self.staging / "previous.aux").read_bytes(), aux)
        self.assertFalse((self.staging / "missing-aux.tex").exists())
        self.assertTrue((self.staging / "active.tex").is_file())
        self.assertTrue((self.staging / "extra.tex").is_file())
        self.assertTrue((self.staging / "extra-data.tex").is_file())

    @unittest.skipUnless(os.environ.get("HOST_LATEX_TEST_TEX") == "1", "requires a real TeX runtime")
    def test_selected_pdf_reads_skipped_chapter_label_and_counter(self):
        first = (self.root / "chapters/first").as_posix()
        second = (self.root / "chapters/second").as_posix()
        manuscript = (r"\documentclass{article}" + "\n" + rf"\includeonly{{{second}}}" + "\n" +
                      rf"\begin{{document}}\include{{{first}}}\include{{{second}}}\end{{document}}")
        # These are the label and section checkpoint left by an earlier full build.
        aux = (r"\newlabel{saved}{{17}{1}{}{}{}}" + "\n" +
               rf"\@setckpt{{{first}}}{{\setcounter{{section}}{{4}}}}")
        write_files(self.root, {
            "paper/main.tex": manuscript.encode(), "chapters/first.aux": aux.encode(),
            "chapters/first.tex": b"ExcludedBody.",
            "chapters/second.tex": br"\section{SelectedBody}Saved number \ref{saved}. Section number \thesection.",
        })
        before = fingerprint(self.root)
        args = {"source": "paper/main.tex", "working_directory": "paper", "engine": "xelatex"}
        result = stdio(self.root, [call(1, "tools/call", {"name": "latex_compile", "arguments": args})])[0]["result"]
        self.assertFalse(result.get("isError"), result)
        result = result["structuredContent"]
        pdf_text = subprocess.check_output(["pdftotext", str(self.root / result["pdf"]), "-"])
        words = b" ".join(pdf_text.split())
        for marker in (b"SelectedBody", b"Saved number 17.", b"Section number 5."):
            self.assertIn(marker, words)
        self.assertNotIn(b"ExcludedBody", words)
        self.assertEqual(before, fingerprint(self.root))

    def test_invalid_working_directory_components_are_rejected_before_lookup(self):
        source = self.root / "paper.tex"
        # Simulate a filesystem that treats names with trailing spaces/dots as
        # existing directories, even when running the suite on a POSIX host.
        with patch.object(Path, "is_dir", return_value=True):
            for folder in ("part.", "part ", "part./sub", "part /sub", "sub/part.", "sub/part "):
                with self.subTest(folder=folder), self.assertRaises(server.BuildError):
                    server.compilation_directory(self.root, source, folder)
            for folder in (".", ".draft", "part.v2", "two words"):
                with self.subTest(folder=folder):
                    self.assertEqual(server.compilation_directory(self.root, source, folder),
                                     self.root / folder)
