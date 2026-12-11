#!/usr/bin/env python3
#
# This file is part of Thunderdell/BusySponge
# <https://reagle.org/joseph/2009/01/thunderdell>
# (c) Copyright 2009-2023 by Joseph Reagle
# Licensed under the GPLv3, see <http://www.gnu.org/licenses/gpl-3.0.html>
#
"""Run tests against golden YAML results; useful for detecting inadvertent changes.

Run in parent folder as `pytest tests`.
"""

import pymupdf

from thunderdell.config import TESTS_FOLDER  # Pathlib object
from thunderdell.extract_goodreader import (
    pdf_to_goodreader_text,
    process_arguments,
    process_text,
)


def test_process_text():
    """Tests the processing of a GoodReader export."""
    test_args = ["--first", 0]
    args = process_arguments(test_args)

    given_fn = TESTS_FOLDER / "goodreader-given.txt"
    given = given_fn.read_text()

    result = process_text(args, given)
    # print(f"{result=}")

    (TESTS_FOLDER / "goodreader-result.txt").write_text(result)
    expected = (TESTS_FOLDER / "goodreader-expected.txt").read_text()
    # print(f"{expected=}")
    assert result == expected


def test_pdf_to_goodreader_text(tmp_path):
    """Tests reading highlights and notes straight from a PDF."""
    pdf_fn = tmp_path / "annotated.pdf"
    with pymupdf.open() as doc:
        doc.new_page()  # page 1 has no annotations, so gets no header
        page = doc.new_page()
        page.insert_text((72, 72), "Introduction")
        page.insert_text((72, 100), "Openness has two parts here and more after.")
        cyan = page.add_highlight_annot(page.search_for("Introduction"))
        cyan.set_colors(stroke=(0, 1, 1))
        cyan.update()
        page.add_highlight_annot(page.search_for("two parts here"))  # yellow
        page.insert_text((72, 130), "Exposed to surveil-")
        page.insert_text((72, 145), "lance and pre- and post-hoc harm.")
        page.add_highlight_annot(
            page.search_for("surveil-") + page.search_for("lance and pre- and")
        )
        note = page.add_text_annot((300, 200), "Say more?")
        note.set_info(title="reagle")
        note.update()
        doc.save(pdf_fn)

    text = pdf_to_goodreader_text(pdf_fn)
    assert "--- Page 1 ---" not in text
    assert text.startswith("--- Page 2 ---\n\nHighlight (cyan), ")
    assert "\nIntroduction\n" in text
    assert "Highlight (yellow), " in text
    assert "\ntwo parts here\n" in text  # neighbors "has", "and" left out
    assert "Note (yellow), reagle:\nSay more?\n" in text

    result = process_text(process_arguments([]), text)
    assert result.splitlines() == [
        "section. Introduction",
        "2 excerpt. two parts here",
        "2 excerpt. surveillance and pre- and",
        "-- Say more?",
    ]


if __name__ == "__main__":
    test_process_text()
