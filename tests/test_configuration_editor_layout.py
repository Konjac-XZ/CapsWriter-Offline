"""Regression checks for the native configuration page's responsive editor grid."""

from pathlib import Path
import xml.etree.ElementTree as ET

import pytest


PAGE = Path(__file__).resolve().parents[1] / (
    "winui/CapsWriter.WinUI/Pages/ConfigurationPage.xaml"
)
XAML_NAME = "{http://schemas.microsoft.com/winfx/2006/xaml}Name"
EDITORS = ("AsrPrompt", "Lexicon", "LlmPrompt", "TranslationPrompt")


@pytest.fixture
def nodes():
    return {
        node.attrib[XAML_NAME]: node
        for node in ET.parse(PAGE).iter()
        if XAML_NAME in node.attrib
    }


def setters(state):
    return {
        node.attrib["Target"]: node.attrib["Value"]
        for node in state.iter()
        if "Target" in node.attrib
    }


def test_wide_editors_have_content_independent_matching_heights(nodes):
    state = nodes["ExpandedEditorLayout"]
    values = setters(state)
    heights = {values[f"{editor}Box.Height"] for editor in EDITORS}
    assert heights == {"520"}
    for editor in EDITORS:
        assert values[f"{editor}Editor.IsExpanded"] == "True"
        assert float(nodes[f"{editor}Box"].attrib["MaxHeight"]) >= 520
    triggers = [node for node in state.iter() if "MinWindowWidth" in node.attrib]
    assert len(triggers) == 1
    assert triggers[0].attrib == {"MinWindowWidth": "1200"}


def test_wide_cards_form_two_equal_columns_and_two_aligned_rows(nodes):
    values = setters(nodes["ExpandedEditorLayout"])
    assert values["EditorColumn1.Width"] == values["EditorColumn2.Width"] == "*"
    assert values["EditorColumn3.Width"] == "0"
    assert values["EditorRow1.Height"] == values["EditorRow2.Height"] == "Auto"
    positions = {
        editor: (
            values[f"{editor}Card.(Grid.Row)"],
            values[f"{editor}Card.(Grid.Column)"],
        )
        for editor in EDITORS
    }
    assert positions == {
        "AsrPrompt": ("0", "0"),
        "Lexicon": ("0", "1"),
        "LlmPrompt": ("1", "0"),
        "TranslationPrompt": ("1", "1"),
    }


def test_narrow_layout_restores_auto_height_and_single_column(nodes):
    values = setters(nodes["CollapsedEditorLayout"])
    assert values["EditorColumn2.Width"] == "0"
    for index, editor in enumerate(EDITORS):
        assert values[f"{editor}Box.Height"] == "Auto"
        assert values[f"{editor}Editor.IsExpanded"] == "False"
        assert values[f"{editor}Card.(Grid.Row)"] == str(index)
        assert values[f"{editor}Card.(Grid.Column)"] == "0"


@pytest.mark.parametrize("editor", EDITORS)
def test_editor_overflow_scrolls_inside_text_box(nodes, editor):
    assert (
        nodes[f"{editor}Box"].attrib["ScrollViewer.VerticalScrollBarVisibility"]
        == "Auto"
    )
